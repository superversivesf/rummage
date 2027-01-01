"""The research loop.

Morphic's structure, retuned for cooking: plan a handful of parallel queries,
read what comes back, stop once enough *complete* recipes exist, reflect once
if they do not, then synthesise from structured data only.

The two rules that keep this honest:

* The completeness gate is code, not a prompt. A page that cannot be turned
  into title + ingredients + steps + source does not count.
* Synthesis never sees page prose. It sees parsed ingredient fields, so there
  is nothing to paraphrase into a plausible-looking quantity.

Being slow is fine. The budget is ninety seconds and the whole point is to
spend it reading rather than guessing.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings
from app.extract import Page, extract_recipe, fetch_page
from app.llm import LLM, LLMError
from app.recipe_schema import Gap, Recipe, completeness
from app.search import Hit, SearchOutcome, search_many

Emit = Callable[[dict[str, Any]], None]


# --------------------------------------------------------------------------
# Turn planning: is this a question or a request for recipes?
# --------------------------------------------------------------------------

_PLAN_SYSTEM = """You route messages for a home cooking assistant.
Decide whether the cook is asking for a quick answer ("chat") or asking you to
go and find recipes ("research").

chat:   "what goes with chicken?", "can I use yoghurt instead of cream?",
        "how long does cornbread keep?", "is 180C fan the same as 200C?"
research: "what can I make with chicken and rice?", "something Asian for the
        slow cooker", "give me a Creami recipe", "I want to bake bread".

When research, write 3 to 5 web search queries along three axes: the literal
dish, the technique or constraint, and the equipment. Queries are what a cook
would type into a search engine, with no quotes or operators.

Also return durable facts about the cook's kitchen, but only ones that will
still be true next month. Most messages carry none.
  appliance - a machine they say they own or are cooking with.
  diet      - a rule they eat by.
  dislike   - a food or a cooking method they avoid.

A request about THIS dish is not a memory. "Bake it, don't deep-fry it",
"without a fryer" and "no mushrooms in this one" are constraints, never
appliances or dislikes. The test: would it still be true next month, about a
different dish? "I have an air fryer" passes. "I don't want all that oil
tonight" does not.

Answer with strict JSON only:
{"intent": "chat"|"research",
 "queries": [str],
 "constraints": [str],
 "remember": [{"kind": "appliance"|"diet"|"dislike", "text": str}]}"""


def plan_turn(
    llm: LLM, message: str, summary: str, recent: list[dict[str, str]], max_queries: int
) -> dict[str, Any]:
    """Classify the turn and, if it needs the web, plan the queries."""
    context = []
    if summary:
        context.append(f"CONVERSATION SUMMARY:\n{summary}")
    if recent:
        context.append(
            "RECENT TURNS:\n"
            + "\n".join(f"{m['role']}: {m['content']}" for m in recent[-6:])
        )
    context.append(f"NEW MESSAGE:\n{message}")
    try:
        payload = llm.chat_json(_PLAN_SYSTEM, "\n\n".join(context))
    except LLMError:
        # A router failure should not lose the turn: treat it as a plain
        # question and let the chat path answer.
        return {"intent": "chat", "queries": [], "constraints": [], "remember": []}

    intent = payload.get("intent") if payload.get("intent") in ("chat", "research") else "chat"
    queries = [
        q.strip()
        for q in (payload.get("queries") or [])
        if isinstance(q, str) and q.strip()
    ][:max_queries]
    if intent == "research" and not queries:
        queries = [message.strip()[:120]]
    constraints = [
        c.strip() for c in (payload.get("constraints") or []) if isinstance(c, str) and c.strip()
    ]
    # Tolerate a bare string ("Ninja Creami") from a small model; it is an
    # appliance often enough that dropping it would lose the useful case.
    remember: list[dict[str, str]] = []
    for item in payload.get("remember") or []:
        if isinstance(item, str) and item.strip():
            remember.append({"kind": "appliance", "text": item.strip()})
        elif isinstance(item, dict) and str(item.get("text", "")).strip():
            kind = item.get("kind") if item.get("kind") in ("appliance", "diet", "dislike") else "appliance"
            remember.append({"kind": kind, "text": str(item["text"]).strip()})
    return {
        "intent": intent,
        "queries": queries,
        "constraints": constraints,
        "remember": remember,
    }


# --------------------------------------------------------------------------
# Synthesis
# --------------------------------------------------------------------------

_SYNTH_SYSTEM = """You write the final recipe for a home cook.

You are given:
  CONSTRAINTS - what the cook asked for.
  PROFILE     - what is known about their kitchen.
  LIBRARY     - recipes they already saved and liked. Prefer these when one fits.
  FOUND       - structured recipes found on the web, each with a source_url.

Pick the ONE found (or library) recipe that best fits the constraints and
present it as a cook would want it. You may scale quantities, drop a step that
is clearly for a different method, or note a substitution. You may not invent
an ingredient that is not in the chosen source, and you may not state a
quantity the source did not give: leave quantity null and record it in gaps.

Every gap is {"field": str, "note": str} with field in
{ingredient_quantity, step_detail, servings, other}.

Answer with strict JSON:
{"reply": str,
 "recipe": {"title": str, "source_url": str|null, "source_title": str|null,
  "servings": number|null, "time_note": str|null, "equipment": [str],
  "ingredients": [{"name": str, "quantity": str|null, "unit": str|null,
                   "prep": str|null, "guessed": false}],
  "steps": [{"text": str}], "gaps": [{"field": str, "note": str}]}}

"reply" is one or two sentences to the cook, in plain speech, mentioning where
the recipe came from. No headers, no bullet points."""

_INVENT_SYSTEM = """You are a home cooking assistant with nothing usable from
the web. Compose a recipe from the cook's constraints and their kitchen.

This is an invented recipe and you must be honest about it:
  - set "mode": "invented"
  - set "source_url": null
  - mark every quantity you reasoned out rather than read with "guessed": true
  - list the guesses in gaps with field "other" and a short note

Answer with strict JSON:
{"reply": str,
 "recipe": {"mode": "invented", "title": str, "source_url": null,
  "servings": number|null, "time_note": str|null, "equipment": [str],
  "ingredients": [{"name": str, "quantity": str|null, "unit": str|null,
                   "prep": str|null, "guessed": bool}],
  "steps": [{"text": str}], "gaps": [{"field": str, "note": str}]}}"""


def _dump_recipes(recipes: list[Recipe]) -> str:
    """Structured recipes as compact JSON, capped so an 8B model keeps up."""
    payload = [
        {
            "title": r.title,
            "source_url": r.source_url,
            "source_title": r.source_title,
            "servings": r.servings,
            "time_note": r.time_note,
            "equipment": r.equipment,
            "ingredients": [i.model_dump() for i in r.ingredients],
            "steps": [s.text for s in r.steps][:30],
        }
        for r in recipes
    ]
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return text[:16000]


def _parse_synthesis(payload: dict, mode: str) -> tuple[Recipe, str]:
    reply = payload.get("reply") if isinstance(payload.get("reply"), str) else ""
    node = payload.get("recipe")
    if not isinstance(node, dict):
        raise ValueError("no recipe object in synthesis output")
    node.setdefault("mode", mode)
    recipe = Recipe.model_validate(node)
    if mode == "found" and not recipe.gaps:
        recipe.gaps = [
            Gap(field="ingredient_quantity", note=f"no amount stated for {i.name}")
            for i in recipe.ingredients
            if i.quantity is None
        ]
    return recipe, reply.strip()


def synthesize(
    *,
    llm: LLM,
    constraints: list[str],
    profile: dict[str, str],
    library: list[Recipe],
    found: list[Recipe],
    invented: bool,
) -> tuple[Recipe, str]:
    """One synthesis call, plus exactly one retry on unusable JSON."""
    if invented or not found:
        system = _INVENT_SYSTEM
        body = [
            f"CONSTRAINTS:\n{json.dumps(constraints, ensure_ascii=False)}",
            f"PROFILE:\n{json.dumps(profile, ensure_ascii=False)}",
            f"LIBRARY:\n{_dump_recipes(library)}",
        ]
        mode = "invented"
    else:
        system = _SYNTH_SYSTEM
        body = [
            f"CONSTRAINTS:\n{json.dumps(constraints, ensure_ascii=False)}",
            f"PROFILE:\n{json.dumps(profile, ensure_ascii=False)}",
            f"LIBRARY:\n{_dump_recipes(library)}",
            f"FOUND:\n{_dump_recipes(found)}",
        ]
        mode = "found"

    last: Exception | None = None
    for _ in range(2):
        try:
            payload = llm.chat_json(system, "\n\n".join(body))
            return _parse_synthesis(payload, mode)
        except (LLMError, ValueError) as exc:
            last = exc
    raise LLMError(f"synthesis failed twice: {last!r}")


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------


@dataclass
class LoopResult:
    reply: str
    recipe: Recipe | None = None
    sources: list[Hit] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


def _gaps_for(recipe: Recipe) -> Recipe:
    """Fill in the gap markers for a found recipe's unstated amounts."""
    if not recipe.gaps:
        recipe.gaps = [
            Gap(field="ingredient_quantity", note=f"no amount stated for {i.name}")
            for i in recipe.ingredients
            if i.quantity is None
        ]
    return recipe


def _fetch_and_extract(
    hit: Hit, llm: LLM, settings: Settings
) -> tuple[Hit, Recipe | None, str]:
    try:
        page: Page = fetch_page(
            hit.url,
            timeout=settings.fetch_timeout_seconds,
            text_cap=settings.page_text_cap,
        )
    except Exception as exc:  # HTTP, DNS, SSRF refusal, bad HTML
        return hit, None, f"could not read page ({type(exc).__name__})"
    recipe = extract_recipe(page, llm)
    if recipe is None:
        return hit, None, "no recipe found on page"
    recipe = _gaps_for(recipe)
    if not completeness(recipe)["complete"]:
        return hit, None, "page did not give a complete recipe"
    return hit, recipe, "ok"


def _refine_queries(
    llm: LLM, constraints: list[str], hits: list[Hit], max_queries: int
) -> list[str]:
    """One reflection round: what did we miss?"""
    system = (
        "You are refining a recipe web search. The first round did not return "
        "enough complete recipes. Given the cook's constraints and the pages "
        "already tried, write 2 different queries that are more likely to find "
        'a real recipe. Answer strict JSON: {"queries": [str]}'
    )
    body = (
        f"CONSTRAINTS:\n{json.dumps(constraints, ensure_ascii=False)}\n\n"
        f"ALREADY TRIED:\n"
        + "\n".join(f"- {h.title} ({h.url})" for h in hits[:12])
    )
    try:
        payload = llm.chat_json(system, body)
    except Exception:  # noqa: BLE001 - a failed reflection is not a failed turn
        return []
    return [
        q.strip() for q in (payload.get("queries") or []) if isinstance(q, str) and q.strip()
    ][:max_queries]


def research(
    *,
    llm: LLM,
    settings: Settings,
    queries: list[str],
    constraints: list[str],
    profile: dict[str, str],
    library: list[Recipe],
    emit: Emit,
) -> LoopResult:
    """Plan in hand, go looking. Emits progress events as it goes."""
    started = time.monotonic()

    def remaining() -> float:
        return settings.loop_deadline_seconds - (time.monotonic() - started)

    searched: list[Hit] = []
    tried: list[Hit] = []
    found: list[Recipe] = []

    def gather(hits: list[Hit]) -> list[Recipe]:
        """Fetch and extract in parallel, emitting one event per page."""
        budget_pages = max(0, settings.loop_max_pages - len(tried))
        batch = [h for h in hits if h.url not in {t.url for t in tried}][:budget_pages]
        if not batch:
            return []
        out: list[Recipe] = []
        with ThreadPoolExecutor(max_workers=min(6, len(batch))) as pool:
            for hit, recipe, note in pool.map(
                lambda h: _fetch_and_extract(h, llm, settings), batch
            ):
                tried.append(hit)
                emit(
                    {
                        "type": "extract",
                        "url": hit.url,
                        "title": hit.title,
                        "ok": recipe is not None,
                        "note": note,
                    }
                )
                if recipe is not None:
                    out.append(recipe)
        return out

    # Library first: if the household's own recipes already answer the ask,
    # there is nothing to gain from the web.
    if library:
        emit(
            {
                "type": "library",
                "count": len(library),
                "results": [{"title": r.title, "url": r.source_url} for r in library],
            }
        )

    if queries and (not library or len(library) < settings.loop_target_recipes):
        emit({"type": "queries", "queries": queries})
        outcome: SearchOutcome = search_many(queries, settings)
        searched.extend(outcome.hits)
        emit(
            {
                "type": "search",
                "engine": outcome.engine,
                "count": len(outcome.hits),
                "results": [
                    {"title": h.title, "url": h.url} for h in outcome.hits[:10]
                ],
            }
        )
        if not outcome.engine:
            emit(
                {
                    "type": "warning",
                    "message": (
                        "No search engine answered, so I could not look anything "
                        "up. Set RUMMAGE_SEARXNG_URL and restart to search the web; "
                        "without it this recipe is invented, not found."
                    ),
                }
            )
        elif not outcome.hits:
            emit(
                {
                    "type": "warning",
                    "message": f"{outcome.engine} returned no results for these queries.",
                }
            )
        if outcome.hits:
            found.extend(gather(outcome.hits))

        if len(found) < settings.loop_min_recipes and remaining() > 15:
            emit({"type": "reflect"})
            more = _refine_queries(llm, constraints, tried, settings.loop_max_queries)
            if more:
                emit({"type": "queries", "queries": more, "refined": True})
                extra = search_many(more, settings)
                searched.extend(extra.hits)
                emit(
                    {
                        "type": "search",
                        "engine": extra.engine,
                        "count": len(extra.hits),
                        "refined": True,
                        "results": [
                            {"title": h.title, "url": h.url} for h in extra.hits[:10]
                        ],
                    }
                )
                found.extend(gather(extra.hits))

    emit(
        {
            "type": "found",
            "count": len(found),
            "recipes": [
                {"title": r.title, "source_url": r.source_url} for r in found
            ],
        }
    )

    try:
        recipe, reply = synthesize(
            llm=llm,
            constraints=constraints,
            profile=profile,
            library=library,
            found=found,
            invented=not found,
        )
    except LLMError as exc:
        return LoopResult(
            reply=(
                "I found some pages but could not turn them into a recipe I "
                "would trust. Try asking again with a narrower dish, or check "
                "that the model endpoint is reachable."
            ),
            sources=searched,
            meta={"error": str(exc), "elapsed": round(time.monotonic() - started, 1)},
        )

    sources = [
        h
        for h in searched
        if recipe.source_url and h.url == recipe.source_url
    ] or searched[:5]

    return LoopResult(
        reply=reply or "",
        recipe=recipe,
        sources=sources,
        meta={
            "found": len(found),
            "pages_tried": [h.url for h in tried],
            "elapsed": round(time.monotonic() - started, 1),
        },
    )
