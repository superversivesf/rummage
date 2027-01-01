"""Web search: SearXNG first, one Morphic research chat as an optional fallback.

Carried over from cook-clone, where the same pair already drives recipe
lookup. Both paths are tolerant: a dead engine yields no hits, never an
exception that kills a turn.
"""

from __future__ import annotations

import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import Settings


@dataclass
class Hit:
    title: str
    url: str
    snippet: str = ""


@dataclass
class SearchOutcome:
    hits: list[Hit] = field(default_factory=list)
    # Which engine actually answered: "searxng", "morphic" or "" (nothing).
    engine: str = ""
    # Why an engine produced nothing, when it says (a suspended upstream is
    # the common one on a household instance).
    notes: list[str] = field(default_factory=list)


# Words that appear in almost every recipe query and therefore prove nothing
# about relevance.
_FILLER = {
    "recipe", "recipes", "easy", "quick", "simple", "best", "good", "great",
    "the", "and", "for", "with", "how", "what", "that", "this", "from",
}


def _significant(text: str) -> set[str]:
    return {
        token
        for token in re.split(r"[^\w]+", text.lower())
        if len(token) > 3 and token not in _FILLER
    }


def relevant(hit: Hit, query: str) -> bool:
    """Does this result have anything to do with the question?

    A half-suspended SearXNG will happily hand back a QuickBooks login page
    for "dairy free dinner for four" - one broken upstream's error page parsed
    as links. Fetching those wastes the whole page budget, so results that
    share no word with the query are dropped before they cost a fetch.
    """
    tokens = _significant(query)
    if not tokens:
        return True
    haystack = f"{hit.title} {hit.snippet} {hit.url}".lower()
    return any(token in haystack for token in tokens)


def _clean(value: object) -> str | None:
    return value if isinstance(value, str) else None


def searxng_search(
    query: str, base_url: str, limit: int = 6, timeout: float = 20.0
) -> tuple[list[Hit], list[str]]:
    url = base_url.rstrip("/") + "/search"
    response = httpx.get(
        url, params={"q": query, "format": "json"}, timeout=timeout
    )
    response.raise_for_status()
    data = response.json()
    notes = [
        f"{name}: {reason}"
        for name, reason in (data.get("unresponsive_engines") or [])
        if isinstance(name, str) and isinstance(reason, str)
    ]
    hits: list[Hit] = []
    for result in data.get("results", []):
        title = _clean(result.get("title"))
        target = result.get("url")
        if not title or not isinstance(target, str) or not target.startswith("http"):
            continue
        hits.append(Hit(title=title, url=target, snippet=_clean(result.get("content")) or ""))
        if len(hits) >= limit:
            break
    return hits, notes


def morphic_search(query: str, base_url: str, timeout: float = 120.0) -> list[Hit]:
    """Drive one Morphic research chat and harvest its streamed tool results.

    Same shape as cook-clone's driver: line-delimited JSON, tool chunks carry
    ``output.results``. Anything unparseable is skipped.
    """
    body = {
        "chatId": f"rummage-{uuid.uuid4().hex[:12]}",
        "mode": "research",
        "messages": [
            {
                "id": "m1",
                "role": "user",
                "parts": [{"type": "text", "text": f"Search the web for: {query}"}],
            }
        ],
    }
    response = httpx.post(base_url.rstrip("/") + "/api/chat", json=body, timeout=timeout)
    if response.status_code != 200:
        return []
    hits: list[Hit] = []
    seen: set[str] = set()
    for line in response.text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            chunk: Any = json.loads(line)
        except ValueError:
            continue
        for result in _iter_results(chunk):
            url = result.get("url") or ""
            if not isinstance(url, str) or not url.startswith("http") or url in seen:
                continue
            seen.add(url)
            hits.append(
                Hit(
                    title=result.get("title") or "",
                    url=url,
                    snippet=result.get("content") or result.get("snippet") or "",
                )
            )
    return hits


def _iter_results(node: Any):
    if isinstance(node, dict):
        url = node.get("url")
        if isinstance(url, str) and url.startswith("http") and node.get("title"):
            yield node
        for value in node.values():
            yield from _iter_results(value)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_results(value)


def _search_one(query: str, settings: Settings, per_query: int) -> SearchOutcome:
    if settings.searxng_url:
        try:
            hits, notes = searxng_search(query, settings.searxng_url, limit=per_query)
            if hits:
                kept = [hit for hit in hits if relevant(hit, query)]
                # If the filter would leave us with nothing, trust the engine:
                # a bad filter that hides good results is worse than junk.
                chosen = kept if len(kept) >= 2 else hits
                return SearchOutcome(hits=chosen, engine="searxng", notes=notes)
            if notes:
                return SearchOutcome(hits=[], engine="searxng", notes=notes)
        except Exception:
            pass
    if settings.morphic_url:
        try:
            hits = morphic_search(query, settings.morphic_url)
            if hits:
                return SearchOutcome(hits=hits[:per_query], engine="morphic")
        except Exception:
            pass
    return SearchOutcome()


def search_many(queries: list[str], settings: Settings, per_query: int = 6) -> SearchOutcome:
    """All queries in parallel, deduped by URL, order preserved by query."""
    if not queries:
        return SearchOutcome()
    results: list[SearchOutcome] = []
    with ThreadPoolExecutor(max_workers=min(5, len(queries))) as pool:
        for outcome in pool.map(lambda q: _search_one(q, settings, per_query), queries):
            results.append(outcome)

    seen: set[str] = set()
    merged: list[Hit] = []
    notes: list[str] = []
    engine = ""
    for outcome in results:
        engine = engine or outcome.engine
        for note in outcome.notes:
            if note not in notes:
                notes.append(note)
        for hit in outcome.hits:
            if hit.url in seen:
                continue
            seen.add(hit.url)
            merged.append(hit)
    return SearchOutcome(hits=merged, engine=engine, notes=notes)
