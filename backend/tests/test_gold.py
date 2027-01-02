"""The gold set's checker, tested without a model.

The properties are the part that can silently rot, so they are tested against
fabricated events. The live run is opt-in:

    RUMMAGE_GOLD=1 .venv/bin/python -m pytest tests/test_gold.py
    .venv/bin/python -m tools.gold
"""

import json
import os

import pytest

from tools.gold import CASES, Case, check_case, parse_sse

CASE = Case(name="x", prompt="p")


def events(card=None, text="Here you go.", sources=None):
    out = []
    if card is not None:
        out.append({"type": "card", "recipe": card, "sources": sources or []})
    if text:
        out.append({"type": "text", "text": text})
    out.append({"type": "done"})
    return out


def found_card(**overrides):
    card = {
        "title": "Ginger Chicken",
        "mode": "found",
        "source_url": "https://example.com/r",
        "ingredients": [
            {"name": "chicken", "quantity": "8"},
            {"name": "soy", "quantity": "0.33"},
            {"name": "honey", "quantity": "2"},
        ],
        "steps": [{"text": "Mix."}, {"text": "Cook."}],
        "gaps": [],
    }
    card.update(overrides)
    return card


def failures_of(case, evts, seconds=10.0):
    return check_case(case, evts, seconds).failures


def test_a_clean_found_recipe_passes():
    assert failures_of(CASE, events(found_card(), sources=[{"url": "https://example.com/r"}])) == []


def test_missing_card_is_a_failure():
    assert "no recipe card" in failures_of(CASE, events(card=None))


def test_a_chat_question_must_not_produce_a_card():
    chat = Case(name="q", prompt="p", wants_card=False, modes=(), min_sources=0)
    assert "a chat question produced a recipe card" in failures_of(
        chat, events(found_card(), sources=[{"url": "https://example.com/r"}])
    )


def test_found_without_sources_is_a_failure():
    card = found_card(source_url=None)
    failures = failures_of(CASE, events(card, sources=[]))
    assert any("source" in f for f in failures)


def test_unstated_amount_must_be_admitted_in_the_gaps():
    card = found_card(
        ingredients=[
            {"name": "chicken", "quantity": "8"},
            {"name": "soy", "quantity": None},
            {"name": "honey", "quantity": "2"},
        ],
        gaps=[],
    )
    failures = failures_of(CASE, events(card, sources=[{"url": "https://example.com/r"}]))
    assert any("soy" in f and "gap" in f for f in failures)


def test_admitting_the_gap_passes():
    card = found_card(
        ingredients=[
            {"name": "chicken", "quantity": "8"},
            {"name": "soy", "quantity": None},
            {"name": "honey", "quantity": "2"},
        ],
        gaps=[{"field": "ingredient_quantity", "note": "no amount stated for soy"}],
    )
    assert failures_of(CASE, events(card, sources=[{"url": "https://example.com/r"}])) == []


def test_wrong_mode_is_a_failure_when_it_matters():
    strict = Case(name="x", prompt="p", modes=("found",))
    failures = failures_of(strict, events(found_card(mode="invented"), sources=[{"url": "https://example.com/r"}]))
    assert any("mode" in f for f in failures)


def test_over_budget_is_a_failure():
    card = found_card()
    assert any("budget" in f for f in failures_of(CASE, events(card, sources=[{"url": "https://example.com/r"}]), seconds=999))


def test_empty_reply_is_a_failure():
    card = found_card()
    failures = failures_of(CASE, events(card, sources=[{"url": "https://example.com/r"}], text=""))
    assert any("empty reply" in f for f in failures)


def test_sse_parser_matches_the_browser():
    frames = "data: " + json.dumps({"type": "done"}) + "\n\n" + "garbage\n"
    assert parse_sse(frames) == [{"type": "done"}]


def test_the_set_covers_the_cases_we_care_about():
    names = {case.name for case in CASES}
    assert {"creami", "slow-cooker-asian", "cornbread", "substitution"} <= names
    assert len(CASES) >= 10
    # Every case must earn its place with a reason someone can read later.
    assert all(case.note for case in CASES)
    assert all(case.max_seconds > 0 for case in CASES)


@pytest.mark.skipif(
    os.environ.get("RUMMAGE_GOLD") != "1",
    reason="live run: set RUMMAGE_GOLD=1 with a model endpoint and a search engine",
)
def test_gold_set_live():
    from tools.gold import main

    assert main([]) == 0


def test_gaps_are_filled_even_when_the_model_already_added_some():
    """The bug that made half the models look worse than they were."""
    from app.loop import _ensure_gaps
    from app.recipe_schema import Ingredient, Recipe

    recipe = Recipe(
        title="Ginger Chicken",
        ingredients=[
            Ingredient(name="chicken", quantity="8"),
            Ingredient(name="ginger", quantity=None),
            Ingredient(name="salt", quantity=None),
        ],
        steps=[],
        gaps=[{"field": "ingredient_quantity", "note": "no amount stated for ginger"}],
    )
    marked = _ensure_gaps(recipe)
    notes = " ".join(gap.note for gap in marked.gaps)
    assert "ginger" in notes
    assert "salt" in notes
    assert len(marked.gaps) == 2  # ginger was already there, not duplicated
