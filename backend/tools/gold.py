"""The gold set: ten prompts that guard the loop against quiet regressions.

Assertions are properties, never exact text. A loop that produces a different
recipe for the same request is fine; a loop that stops citing sources, starts
dropping quantities, or invents a machine's constraints is not.

Run it against a real endpoint and a real search engine:

    cd backend
    .venv/bin/python -m tools.gold              # all cases
    .venv/bin/python -m tools.gold --only creami
    .venv/bin/python -m tools.gold --json       # machine-readable

The checker itself is pure and unit-tested; the live run is opt-in.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Case:
    """One prompt and the properties its answer must have."""

    name: str
    prompt: str
    # True when the turn should end in a recipe card.
    wants_card: bool = True
    # Allowed trust modes. "invented" is acceptable when search is thin.
    modes: tuple[str, ...] = ("found", "invented")
    # Minimum distinct source links when the answer claims to be found.
    min_sources: int = 1
    # Substrings, any one of which must appear in the reply. Used where the
    # honest answer has to mention something specific.
    reply_mentions_any: tuple[str, ...] = ()
    # A turn that takes longer than this is a regression in the budget.
    max_seconds: float = 150.0
    note: str = ""


CASES: tuple[Case, ...] = (
    Case(
        name="slow-cooker-asian",
        prompt="I have chicken thighs in the fridge and want something Asian in the slow cooker",
        note="the founding case: equipment + cuisine + ingredient",
    ),
    Case(
        name="creami",
        prompt="I want to make a chocolate protein ice cream in my Ninja Creami",
        note="machine with hard physical constraints: pint capacity, 24h freeze",
        # Naming a machine and being handed a recipe for another one is a miss.
        reply_mentions_any=("creami",),
    ),
    Case(
        name="slushie",
        prompt="what can I make in the Ninja Slushi with what's in a normal fridge?",
        note="second appliance, different constraints",
        reply_mentions_any=("slushi",),
    ),
    Case(
        name="cornbread",
        prompt="I want to bake cornbread, the savoury kind, not sweet",
        note="baking: ratios matter, a substituted leavening would be a real failure",
    ),
    Case(
        name="pancakes",
        prompt="pancakes for two, nothing fancy",
        note="small batch: scaling is where quantities drift",
    ),
    Case(
        name="baked-orange-chicken",
        prompt=(
            "I have chicken and want orange chicken, but not deep fried - "
            "oven or wok is fine, I just don't want all the oil"
        ),
        note="method constraint must survive into the recipe",
    ),
    Case(
        name="no-dairy-one-pan",
        prompt="dinner for four, no dairy, under 30 minutes, one pan",
        note="three constraints at once",
    ),
    Case(
        name="substitution",
        prompt="can I use yoghurt instead of cream in a curry?",
        wants_card=False,
        modes=(),
        min_sources=0,
        # An error message is not an answer: the reply has to be about yoghurt.
        reply_mentions_any=("yogurt", "yoghurt"),
        note="chat turn: answer, no search, no card",
    ),
    Case(
        name="thin-search",
        prompt="a recipe for zebra melon and pickled samphire surprise",
        note="nonsense dish: invented or a graceful refusal, never a fake source",
        max_seconds=150.0,
    ),
    Case(
        name="leftovers",
        prompt="I've got two eggs, half a bag of rice and some soy sauce, what can I do?",
        note="the fridge-emptying case; invented is fine, badging is not",
    ),
)


@dataclass
class Outcome:
    name: str
    ok: bool
    failures: list[str] = field(default_factory=list)
    seconds: float = 0.0
    mode: str = ""
    title: str = ""
    sources: int = 0

    def line(self) -> str:
        status = "PASS" if self.ok else "FAIL"
        detail = f"{self.seconds:5.1f}s  {(self.mode or '-'):8}  {self.title[:46]}"
        out = f"{status}  {self.name:24} {detail}"
        for failure in self.failures:
            out += f"\n        - {failure}"
        return out


def _card_of(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    for event in events:
        if event.get("type") == "card":
            return event.get("recipe")
    return None


def _reply_of(events: list[dict[str, Any]]) -> str:
    return " ".join(
        event.get("text", "") for event in events if event.get("type") == "text"
    )


def _sources_of(events: list[dict[str, Any]]) -> list[dict[str, str]]:
    for event in events:
        if event.get("type") == "card":
            return event.get("sources") or []
    return []


def check_case(case: Case, events: list[dict[str, Any]], seconds: float) -> Outcome:
    """The properties, checked against the events a turn produced."""
    failures: list[str] = []
    card = _card_of(events)
    # A bare "no card" sends the reader back to the logs; the turn already
    # said why it failed, so repeat it here.
    complaints = [
        event.get("message", "")
        for event in events
        if event.get("type") in ("error", "warning")
    ]
    reply = _reply_of(events)
    sources = _sources_of(events)
    outcome = Outcome(
        name=case.name,
        ok=True,
        seconds=seconds,
        mode=(card or {}).get("mode", ""),
        title=(card or {}).get("title", ""),
        sources=len(sources),
    )

    if case.wants_card and card is None:
        failures.append("no recipe card")
        failures.extend(f"turn said: {message}" for message in complaints if message)
    if not case.wants_card and card is not None:
        failures.append("a chat question produced a recipe card")
    if card is not None and case.modes and card.get("mode") not in case.modes:
        failures.append(f"mode {card.get('mode')!r} not in {case.modes}")
    if not reply.strip():
        failures.append("empty reply: the cook was told nothing")

    # Every unstated amount must be admitted in the gaps, not swallowed.
    if card is not None:
        gaps = " ".join(str(gap.get("note", "")) for gap in card.get("gaps") or [])
        for ingredient in card.get("ingredients") or []:
            if ingredient.get("quantity"):
                continue
            if ingredient["name"].split()[0].lower() not in gaps.lower():
                failures.append(
                    f"'{ingredient['name']}' has no amount and no gap explaining it"
                )

    if card is not None and card.get("mode") == "found":
        if len(sources) < case.min_sources:
            failures.append(f"found recipe with {len(sources)} source(s)")
        if not card.get("source_url"):
            failures.append("found recipe with no source_url")

    if case.reply_mentions_any:
        lowered = reply.lower()
        if not any(word.lower() in lowered for word in case.reply_mentions_any):
            failures.append(
                f"reply does not mention any of {case.reply_mentions_any}"
            )

    if seconds > case.max_seconds:
        failures.append(f"took {seconds:.0f}s, budget {case.max_seconds:.0f}s")

    outcome.failures = failures
    outcome.ok = not failures
    return outcome


def parse_sse(text: str) -> list[dict[str, Any]]:
    """The same frame format the browser reads."""
    events = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            events.append(json.loads(line[6:]))
        except ValueError:
            continue
    return events


def run_case(client: Any, headers: dict[str, str], case: Case) -> Outcome:
    started = time.monotonic()
    response = client.post("/chat", json={"message": case.prompt}, headers=headers)
    seconds = time.monotonic() - started
    if response.status_code != 200:
        return Outcome(
            name=case.name,
            ok=False,
            failures=[f"HTTP {response.status_code}"],
            seconds=seconds,
        )
    return check_case(case, parse_sse(response.text), seconds)


def main(argv: list[str] | None = None) -> int:
    """Run the set against whatever endpoint the environment points at.

    A throwaway database per run: the gold set must never touch the household's
    real chats or library.
    """
    import argparse
    import tempfile
    from pathlib import Path

    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app

    parser = argparse.ArgumentParser(prog="tools.gold", description="Run the gold prompt set.")
    parser.add_argument("--only", action="append", default=[], help="case name, repeatable")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    names = set(args.only)
    cases = [case for case in CASES if not names or case.name in names]
    unknown = names - {case.name for case in CASES}
    if unknown:
        print(f"unknown case(s): {', '.join(sorted(unknown))}")
        return 2

    probe = Settings(
        data_dir=Path(tempfile.mkdtemp(prefix="rummage-gold-probe-")),
        jwt_secret="gold-set-secret-0123456789abcdef0123",
    )
    if not args.json:
        print(f"model:  {probe.llm_model} at {probe.llm_base_url}")
        print(f"search: {probe.searxng_url or probe.morphic_url or 'NONE (expect invented cards)'}")
        print()

    outcomes = []
    for case in cases:
        # A fresh household per case. Sharing one leaked the first case's
        # remembered appliance into every later turn, so the slow cooker
        # showed up in the pancakes.
        settings = Settings(
            data_dir=Path(tempfile.mkdtemp(prefix=f"rummage-gold-{case.name}-")),
            jwt_secret="gold-set-secret-0123456789abcdef0123",
        )
        client = TestClient(create_app(settings))
        token = client.post(
            "/auth/first-user",
            json={"username": "gold", "password": "gold", "household_name": "Gold"},
        ).json()["token"]
        outcomes.append(run_case(client, {"Authorization": f"Bearer {token}"}, case))
        # Back off between cases: ten turns is a lot of upstream traffic for a
        # household SearXNG, and a suspended engine makes the set meaningless.
        time.sleep(3)

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "name": o.name,
                        "ok": o.ok,
                        "failures": o.failures,
                        "seconds": round(o.seconds, 1),
                        "mode": o.mode,
                        "title": o.title,
                        "sources": o.sources,
                    }
                    for o in outcomes
                ],
                indent=2,
            )
        )
    else:
        for outcome in outcomes:
            print(outcome.line())
        passed = sum(1 for o in outcomes if o.ok)
        print(f"\n{passed}/{len(outcomes)} passed")

    return 0 if all(o.ok for o in outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
