"""The chat endpoint.

``POST /chat`` answers with an SSE stream, because the interesting part is
watching it work: the queries it ran, the pages it opened, the reflection round
if the first pass came up short. A silent ninety seconds is the one thing this
product cannot afford.

The work runs in a worker thread (the loop is synchronous HTTP and SQLite);
events are pushed to a queue and drained into the response.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import sqlite3
import threading
from contextlib import closing
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.auth import get_current_user
from app.config import Settings
from app.db import get_conn
from app.equipment import notes_for
from app.llm import LLM, LLMError
from app.loop import plan_turn, research
from app.recipes import library_as_recipes, search_library

router = APIRouter(tags=["chat"])
log = logging.getLogger("app.chat")

_RECENT_TURNS = 6

_CHAT_SYSTEM = """You are Rummage, the cooking assistant for one household.

Answer like a friend who cooks, standing in their kitchen: plain speech, one
to four short sentences, no headers and no bullet lists. Be specific about
quantities and times when the cook is asking about them. If a substitution is
risky - leavening, dairy, fat ratios, anything where the chemistry matters -
say so plainly instead of guessing. If you genuinely do not know, say that.

You are not searching the web on this turn. If the cook wants recipes found
for them, say so in your reply ("say the word and I'll go looking") rather than
inventing a recipe.

If the message reveals a durable fact about their kitchen, add it to
"remember" as {"kind": "appliance"|"diet"|"dislike", "text": str}: a machine
they own, a rule they eat by, a food or method they avoid. Only facts they
actually stated, and most turns carry none.

A preference about the dish in front of you is not a durable fact. "Bake it
instead of frying" and "I don't want all that oil" are things about this
dinner, not about their kitchen. Ask whether it would still be true next
month about a different dish before recording it.

Answer with strict JSON only: {"reply": str, "remember": [{"kind": str, "text": str}]}"""


class ChatBody(BaseModel):
    message: str
    conversation_id: int | None = None


# --------------------------------------------------------------------------
# Small DB helpers
# --------------------------------------------------------------------------


def _profile(conn: sqlite3.Connection, household_id: int) -> dict[str, str]:
    row = conn.execute(
        "SELECT appliances, diet, dislikes FROM profile WHERE household_id = ?",
        (household_id,),
    ).fetchone()
    return {
        "appliances": (row["appliances"] if row else "") or "",
        "diet": (row["diet"] if row else "") or "",
        "dislikes": (row["dislikes"] if row else "") or "",
    }


def _ensure_conversation(
    conn: sqlite3.Connection, household_id: int, conversation_id: int | None, title: str
) -> sqlite3.Row:
    if conversation_id is not None:
        row = conn.execute(
            "SELECT * FROM conversations WHERE id = ? AND household_id = ?",
            (conversation_id, household_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="conversation not found")
        return row
    cursor = conn.execute(
        "INSERT INTO conversations(household_id, title) VALUES (?, ?)",
        (household_id, title[:80]),
    )
    conn.commit()
    return conn.execute("SELECT * FROM conversations WHERE id = ?", (cursor.lastrowid,)).fetchone()


def _recent(conn: sqlite3.Connection, conversation_id: int) -> list[dict[str, str]]:
    rows = conn.execute(
        "SELECT role, content FROM messages WHERE conversation_id = ?"
        " ORDER BY id DESC LIMIT ?",
        (conversation_id, _RECENT_TURNS),
    ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def remember_facts(
    conn: sqlite3.Connection, household_id: int, items: list[dict[str, str]]
) -> list[dict[str, str]]:
    """Append new facts to the profile, skipping ones already there.

    Returns only the items that were actually new, so the UI can show a chip
    for a change and stay quiet otherwise.
    """
    if not items:
        return []
    profile = _profile(conn, household_id)
    fields = {"appliance": "appliances", "diet": "diet", "dislike": "dislikes"}
    added: list[dict[str, str]] = []
    for item in items:
        text = str(item.get("text") or "").strip()
        kind = item.get("kind") if item.get("kind") in fields else "appliance"
        if not text:
            continue
        column = fields[kind]
        existing = [part.strip().lower() for part in profile[column].split(",") if part.strip()]
        if text.lower() in existing:
            continue
        profile[column] = ", ".join(p for p in (profile[column], text) if p)
        added.append({"kind": kind, "text": text})
    if added:
        conn.execute(
            """INSERT INTO profile(household_id, appliances, diet, dislikes)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(household_id) DO UPDATE SET
                 appliances = excluded.appliances, diet = excluded.diet,
                 dislikes = excluded.dislikes, updated_at = datetime('now')""",
            (household_id, profile["appliances"], profile["diet"], profile["dislikes"]),
        )
        conn.commit()
    return added


def _chat_reply(
    llm: LLM, profile: dict[str, str], summary: str, recent: list[dict[str, str]], message: str
) -> tuple[str, list[dict[str, str]]]:
    context = [f"PROFILE:\n{json.dumps(profile, ensure_ascii=False)}"]
    if summary:
        context.append(f"CONVERSATION SUMMARY:\n{summary}")
    if recent:
        context.append(
            "RECENT TURNS:\n" + "\n".join(f"{m['role']}: {m['content']}" for m in recent[-_RECENT_TURNS:])
        )
    context.append(f"COOK SAYS:\n{message}")
    try:
        payload, raw = llm.chat_loose(_CHAT_SYSTEM, "\n\n".join(context), temperature=0.6)
    except LLMError as exc:
        # Never swallow the reason: "couldn't reach the model" with no cause is
        # the least useful sentence this app can produce.
        log.warning("chat reply failed: %s", exc)
        return (f"The model endpoint failed: {exc}", [])

    reply = payload.get("reply") if payload else None
    if not isinstance(reply, str) or not reply.strip():
        # The model ignored the JSON wrapper and answered in prose. The prose
        # is the answer; only the optional memory extraction is lost.
        reply = raw
    if not reply.strip():
        return ("The model returned an empty answer. Try again.", [])

    remember = [
        {"kind": item.get("kind", "appliance"), "text": str(item.get("text", "")).strip()}
        for item in ((payload or {}).get("remember") or [])
        if isinstance(item, dict) and str(item.get("text", "")).strip()
    ]
    return reply.strip(), remember


# --------------------------------------------------------------------------
# One turn
# --------------------------------------------------------------------------


def _run_turn(
    *,
    settings: Settings,
    user_id: int,
    household_id: int,
    body: ChatBody,
    emit,
) -> None:
    llm = LLM.from_settings(settings)
    with closing(get_conn(settings.data_dir)) as conn:
        conversation = _ensure_conversation(
            conn, household_id, body.conversation_id, body.message
        )
        conversation_id = conversation["id"]
        summary = conversation["summary"]
        recent = _recent(conn, conversation_id)
        conn.execute(
            "INSERT INTO messages(conversation_id, role, content) VALUES (?, 'user', ?)",
            (conversation_id, body.message),
        )
        conn.execute(
            "UPDATE conversations SET updated_at = datetime('now') WHERE id = ?",
            (conversation_id,),
        )
        conn.commit()
        profile = _profile(conn, household_id)

    emit({"type": "conversation", "id": conversation_id})

    plan = plan_turn(llm, body.message, summary, recent, settings.loop_max_queries)
    emit(
        {
            "type": "plan",
            "intent": plan["intent"],
            "queries": plan["queries"],
            "constraints": plan["constraints"],
        }
    )

    if plan["intent"] == "chat":
        reply, remembered = _chat_reply(llm, profile, summary, recent, body.message)
        with closing(get_conn(settings.data_dir)) as conn:
            added = remember_facts(conn, household_id, plan["remember"] + remembered)
            if added:
                emit({"type": "remember", "items": added})
            conn.execute(
                "INSERT INTO messages(conversation_id, role, content, meta) VALUES (?, 'assistant', ?, ?)",
                (conversation_id, reply, json.dumps({"remember": added}, ensure_ascii=False)),
            )
            conn.execute(
                "UPDATE conversations SET updated_at = datetime('now') WHERE id = ?",
                (conversation_id,),
            )
            conn.commit()
        emit({"type": "text", "text": reply})
        emit({"type": "done"})
        return

    # Research: the household's own recipes get first refusal.
    with closing(get_conn(settings.data_dir)) as conn:
        library_rows = search_library(
            conn, household_id, " ".join(plan["constraints"]) or body.message, limit=5
        )
        library = library_as_recipes(library_rows)

    # Hardware facts the model must not invent, added to the profile it sees.
    hardware = notes_for(
        profile.get("appliances", ""), " ".join(plan["constraints"]), body.message
    )
    if hardware:
        profile = {**profile, "hardware": hardware}

    try:
        result = research(
            llm=llm,
            settings=settings,
            queries=plan["queries"],
            constraints=plan["constraints"] or [body.message],
            request=body.message,
            profile=profile,
            library=library,
            emit=emit,
        )
    except Exception as exc:  # noqa: BLE001 - a turn must never hang the stream
        emit({"type": "error", "message": f"the search failed: {type(exc).__name__}"})
        emit({"type": "done"})
        return

    if result.reply:
        emit({"type": "text", "text": result.reply})
    if result.recipe is not None:
        card = result.recipe.model_dump()
        emit(
            {
                "type": "card",
                "recipe": card,
                "sources": [
                    {"title": s.title, "url": s.url} for s in result.sources[:6]
                ],
            }
        )
    else:
        emit(
            {
                "type": "error",
                "message": "no recipe this time - try naming a dish or an appliance",
            }
        )

    remember_items = [
        {"kind": item.get("kind", "appliance"), "text": str(item.get("text", "")).strip()}
        for item in plan["remember"]
        if isinstance(item, dict) and str(item.get("text", "")).strip()
    ]
    with closing(get_conn(settings.data_dir)) as conn:
        added = remember_facts(conn, household_id, remember_items)
        if added:
            emit({"type": "remember", "items": added})
        meta = {
            # The card rides with the message: a resumed thread that showed
            # prose but lost the recipe would be a worse thread than none.
            "card": result.recipe.model_dump() if result.recipe else None,
            "queries": plan["queries"],
            "constraints": plan["constraints"],
            "sources": [{"title": s.title, "url": s.url} for s in result.sources[:6]],
            "mode": result.recipe.mode if result.recipe else None,
            "elapsed": result.meta.get("elapsed"),
        }
        conn.execute(
            "INSERT INTO messages(conversation_id, role, content, meta) VALUES (?, 'assistant', ?, ?)",
            (conversation_id, result.reply, json.dumps(meta, ensure_ascii=False)),
        )
        conn.execute(
            "UPDATE conversations SET updated_at = datetime('now') WHERE id = ?",
            (conversation_id,),
        )
        conn.commit()
    emit({"type": "done"})


# --------------------------------------------------------------------------
# Route
# --------------------------------------------------------------------------


@router.post("/chat")
def chat(
    request: Request,
    body: ChatBody,
    user: sqlite3.Row = Depends(get_current_user),
) -> StreamingResponse:
    if not body.message.strip():
        raise HTTPException(status_code=422, detail="message is empty")
    settings: Settings = request.app.state.settings
    events: queue.Queue[dict[str, Any]] = queue.Queue()

    def emit(event: dict[str, Any]) -> None:
        events.put(event)

    def work() -> None:
        try:
            _run_turn(
                settings=settings,
                user_id=user["id"],
                household_id=user["household_id"],
                body=body,
                emit=emit,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("turn failed")
            emit({"type": "error", "message": f"the turn failed: {type(exc).__name__}: {exc}"})
            emit({"type": "done"})

    threading.Thread(target=work, daemon=True).start()

    async def stream():
        while True:
            event = await asyncio.to_thread(events.get)
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            if event.get("type") == "done":
                break

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
