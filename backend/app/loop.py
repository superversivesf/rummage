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
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings
from app.equipment import find_appliance, mentions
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


def _tokens(text: str) -> set[str]:
    return {token for token in re.split(r"[^\w]+", text.lower()) if len(token) > 2}


def dedupe_queries(queries: list[str], threshold: float = 0.7) -> list[str]:
    """Drop queries that are the same question in different words.

    Five near-identical queries do not find five different recipes; they ask
    five engines the same thing five times, which is how a household instance
    gets its upstreams suspended.
    """
    kept: list[str] = []
    kept_tokens: list[set[str]] = []
    for query in queries:
        tokens = _tokens(query)
        if not tokens:
            continue
        if any(
            len(tokens & seen) / len(tokens | seen) > threshold for seen in kept_tokens
        ):
            continue
        kept.append(query)
        kept_tokens.append(tokens)
    return kept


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
    queries = dedupe_queries(
        [
            q.strip()
            for q in (payload.get("queries") or [])
            if isinstance(q, str) and q.strip()
        ]
    )[:max_queries]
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

A seasoning added to taste - salt, pepper, oil for the pan, a pinch of spice -
has quantity "to taste", not null. Reserve null for an amount that genuinely
should be known and is missing.

Every gap is {"field": str, "note": str} with field in
{ingredient_quantity, step_detail, servings, other}.

PROFILE is what the cook HAS, not what this dish must use. Reach for one of
their appliances when it genuinely suits the dish; never force a slow cooker
into a pancake recipe, and never mention an appliance the recipe does not use.

If the cook named a specific appliance, the recipe must actually be for that
appliance. If none of FOUND uses it, say so in "reply" and pick the closest
thing that does, rather than presenting a recipe for a different machine as
the answer.

If a stated amount is far outside what this dish normally takes - ten
tablespoons of sugar in a sauce for four, a cup of soy sauce - keep the
source's number, but say so in "reply" so the cook can judge it. Do not quietly
halve it, and do not present an unusual amount as if it were ordinary.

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
  - keep amounts within the normal range for the dish; an invented recipe with
    ten tablespoons of sugar in a sauce for four is a bad recipe, not a
    faithful one
  - PROFILE lists what the cook has. Use an appliance only when it suits the
    dish; do not put everything in a slow cooker because one is mentioned
  - the recipe must be the dish the cook asked for. Pancakes are not chicken,
    and a cornbread is not a bowl of oats
  - a seasoning added to taste has quantity "to taste", not null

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
    return _ensure_gaps(recipe), reply.strip()


def synthesize(
    *,
    llm: LLM,
    constraints: list[str],
    profile: dict[str, str],
    library: list[Recipe],
    found: list[Recipe],
    invented: bool,
    request: str = "",
    timeout: float | None = None,
) -> tuple[Recipe, str]:
    """One synthesis call, plus exactly one retry on unusable JSON."""
    if invented or not found:
        system = _INVENT_SYSTEM
        body = [
            # Without the cook's own words, an invented turn drifts: asked for
            # pancakes, it produced chicken thighs.
            f"WHAT THE COOK ASKED FOR:\n{request}",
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

    # Three attempts, not two: a cloud endpoint returning 502 mid-sentence is
    # transient, and the work behind this call (search, eight pages read) is
    # too expensive to throw away on one reset. Attempts share the budget.
    attempts = 3
    per_attempt = max(10.0, timeout / attempts) if timeout else None
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            payload = llm.chat_json(system, "\n\n".join(body), timeout=per_attempt)
            return _parse_synthesis(payload, mode)
        except (LLMError, ValueError) as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(1.5)
    raise LLMError(f"synthesis failed {attempts} times: {last!r}")


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------


@dataclass
class LoopResult:
    reply: str
    recipe: Recipe | None = None
    sources: list[Hit] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


def _mentions(recipe: Recipe, appliance: str) -> bool:
    haystack = " ".join(
        [recipe.title]
        + [step.text for step in recipe.steps]
        + [item.name for item in recipe.ingredients]
        + list(recipe.equipment)
    )
    return mentions(haystack, appliance)


def _ensure_gaps(recipe: Recipe) -> Recipe:
    """Every unstated amount gets a gap, whether or not the model added any.

    This used to run only when the model returned *no* gaps, so a model that
    flagged one ingredient and missed "salt" left the rest silently unmarked.
    The card then looked complete while quietly missing amounts - the exact
    failure this app exists to avoid.
    """
    mentioned = " ".join(gap.note.lower() for gap in recipe.gaps)
    for ingredient in recipe.ingredients:
        if ingredient.quantity or not ingredient.name.strip():
            continue
        if ingredient.name.lower() in mentioned:
            continue
        recipe.gaps.append(
            Gap(
                field="ingredient_quantity",
                note=f"no amount stated for {ingredient.name}",
            )
        )
        mentioned += " " + ingredient.name.lower()
    return recipe


def _gaps_for(recipe: Recipe) -> Recipe:
    """Fill in the gap markers for a found recipe's unstated amounts."""
    return _ensure_gaps(recipe)


def _fetch_and_extract(
    hit: Hit,
    llm: LLM,
    settings: Settings,
    claim_model_page: Callable[[], bool],
) -> tuple[Hit, Recipe | None, str]:
    try:
        page: Page = fetch_page(
            hit.url,
            timeout=settings.fetch_timeout_seconds,
            text_cap=settings.page_text_cap,
        )
    except Exception as exc:  # HTTP, DNS, SSRF refusal, bad HTML
        return hit, None, f"could not read page ({type(exc).__name__})"
    recipe = extract_recipe(
        page,
        llm,
        allow_model=claim_model_page(),
        model_timeout=min(settings.fetch_timeout_seconds + 5, 25.0),
    )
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
    request: str = "",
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

    # Model extraction is the expensive path. Cap how many pages a single turn
    # may spend it on, and share the count across the fetcher threads.
    model_budget = {"left": settings.loop_max_model_pages}
    budget_lock = threading.Lock()

    def claim_model_page() -> bool:
        with budget_lock:
            if model_budget["left"] <= 0:
                return False
            model_budget["left"] -= 1
            return True

    def gather(hits: list[Hit]) -> list[Recipe]:
        """Fetch and extract in parallel, emitting one event per page."""
        budget_pages = max(0, settings.loop_max_pages - len(tried))
        batch = [h for h in hits if h.url not in {t.url for t in tried}][:budget_pages]
        if not batch:
            return []
        out: list[Recipe] = []
        with ThreadPoolExecutor(max_workers=min(6, len(batch))) as pool:
            for hit, recipe, note in pool.map(
                lambda h: _fetch_and_extract(h, llm, settings, claim_model_page), batch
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
            why = f" ({'; '.join(outcome.notes[:2])})" if outcome.notes else ""
            emit(
                {
                    "type": "warning",
                    "message": (
                        f"{outcome.engine} returned no results for these queries{why}. "
                        "A suspended upstream engine is the usual cause - check the "
                        "SearXNG instance."
                    ),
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
            request=request,
            # The budget binds here too: whatever is left, with a floor so a
            # slow page does not leave synthesis with no time at all.
            timeout=max(20.0, remaining()),
        )
    except LLMError as exc:
        # If the pages we already read produced a complete recipe, hand that
        # over rather than an apology. Failing to *adapt* a recipe is not a
        # reason to withhold a recipe that exists.
        if found:
            fallback = found[0]
            return LoopResult(
                reply=(
                    f"My notes say this is {fallback.title}"
                    f" ({fallback.source_title or fallback.source_url}), but I "
                    "could not get the model to adapt it - here it is as the "
                    "page wrote it."
                ),
                recipe=fallback,
                sources=searched,
                meta={
                    "error": str(exc),
                    "fallback": True,
                    "elapsed": round(time.monotonic() - started, 1),
                },
            )
        return LoopResult(
            reply=(
                "I could not reach the model to write this up. The search ran, "
                "but the recipe never came back. Try again in a moment."
            ),
            sources=searched,
            meta={"error": str(exc), "elapsed": round(time.monotonic() - started, 1)},
        )

    # If the cook named a machine, the answer has to either be for that
    # machine or say that it is not. This is a fact about the pages we read,
    # so it is checked here rather than trusted to the model.
    appliance = find_appliance(" ".join(constraints))
    if appliance and recipe.mode == "found" and found and not any(
        _mentions(candidate, appliance) for candidate in found
    ):
        reply = (
            f"None of the pages I found was written for a {appliance.title()}, "
            f"so this is one to adapt. {reply}"
        ).strip()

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
