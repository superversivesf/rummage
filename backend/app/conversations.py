"""Conversations: resumable scratch around the durable artifact.

Chats are kept so a thread can be picked up again, and so a saved recipe can
point back at the conversation it came from. They are not the library.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import get_current_user
from app.db import get_conn

router = APIRouter(tags=["conversations"])


@router.get("/conversations")
def list_conversations(
    request: Request, user: sqlite3.Row = Depends(get_current_user)
) -> list[dict[str, Any]]:
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        rows = conn.execute(
            """SELECT c.id, c.title, c.updated_at,
                      (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS messages
                 FROM conversations c WHERE c.household_id = ?
                ORDER BY c.updated_at DESC, c.id DESC""",
            (user["household_id"],),
        ).fetchall()
    return [dict(row) for row in rows]


@router.get("/conversations/{conversation_id}")
def get_conversation(
    request: Request, conversation_id: int, user: sqlite3.Row = Depends(get_current_user)
) -> dict[str, Any]:
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        conversation = conn.execute(
            "SELECT * FROM conversations WHERE id = ? AND household_id = ?",
            (conversation_id, user["household_id"]),
        ).fetchone()
        if conversation is None:
            raise HTTPException(status_code=404, detail="conversation not found")
        messages = conn.execute(
            "SELECT id, role, content, meta, created_at FROM messages"
            " WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        ).fetchall()
    return {
        **dict(conversation),
        "messages": [
            {**dict(row), "meta": json.loads(row["meta"] or "{}")} for row in messages
        ],
    }


@router.delete("/conversations/{conversation_id}", status_code=204)
def delete_conversation(
    request: Request, conversation_id: int, user: sqlite3.Row = Depends(get_current_user)
) -> None:
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        row = conn.execute(
            "SELECT id FROM conversations WHERE id = ? AND household_id = ?",
            (conversation_id, user["household_id"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="conversation not found")
        conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        conn.commit()
