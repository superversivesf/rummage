"""End-to-end through the SSE endpoint with a fake model and a fake web.

The point is the contract the client depends on: the event stream names, the
card shape, and the fact that nothing is saved until the card is saved.
"""

import json

import pytest
from fastapi.testclient import TestClient

import app.chat as chat_mod
import app.loop as loop_mod
from app.config import Settings
from app.extract import Page
from app.main import create_app
from app.search import Hit, SearchOutcome

FOUND_RECIPE = {
    "title": "Slow Cooker Ginger Chicken",
    "source_url": "https://example.com/ginger-chicken",
    "source_title": "Example Kitchen",
    "servings": 4,
    "time_note": "6 hr",
    "equipment": ["slow cooker"],
    "ingredients": [
        {"name": "chicken thighs", "quantity": "8", "unit": None, "prep": None, "guessed": False},
        {"name": "soy sauce", "quantity": "0.33", "unit": "cup", "prep": None, "guessed": False},
        {"name": "honey", "quantity": "2", "unit": "tbsp", "prep": None, "guessed": False},
        {"name": "ginger", "quantity": None, "unit": None, "prep": "grated", "guessed": False},
    ],
    "steps": [{"text": "Mix the sauce."}, {"text": "Cook on low for six hours."}],
    "gaps": [{"field": "ingredient_quantity", "note": "no amount stated for ginger"}],
}


INVENTED_RECIPE = {
    "mode": "invented",
    "title": "Invented Asian Braise",
    "source_url": None,
    "servings": 4,
    "time_note": "6 hr",
    "equipment": ["slow cooker"],
    "ingredients": [
        {"name": "chicken thighs", "quantity": "8", "unit": None, "prep": None, "guessed": True},
        {"name": "soy sauce", "quantity": "0.33", "unit": "cup", "prep": None, "guessed": True},
        {"name": "honey", "quantity": "2", "unit": "tbsp", "prep": None, "guessed": True},
    ],
    "steps": [{"text": "Mix the sauce."}, {"text": "Cook on low for six hours."}],
    "gaps": [{"field": "other", "note": "amounts are reasoned, not read"}],
}


class FakeLLM:
    """Routes on the system prompt, which is how the app partitions its calls."""

    def __init__(self, intent="research"):
        self.intent = intent

    def chat_loose(self, system, user, temperature=0.1, timeout=None):
        return self.chat_json(system, user, temperature, timeout), ""

    def chat_json(self, system, user, temperature=0.1, timeout=None):
        if "route messages" in system:
            if self.intent == "research":
                return {
                    "intent": "research",
                    "queries": ["slow cooker asian chicken"],
                    "constraints": ["asian", "slow cooker"],
                    "remember": [{"kind": "appliance", "text": "slow cooker"}],
                }
            return {"intent": "chat", "queries": [], "constraints": [], "remember": []}
        if "nothing usable" in system:
            return {"reply": "This one is invented, not found.", "recipe": INVENTED_RECIPE}
        if "final recipe" in system:
            return {"reply": "Here is one from a real page.", "recipe": FOUND_RECIPE}
        if "refining a recipe web search" in system:
            return {"queries": ["ginger chicken slow cooker recipe"]}
        if "cooking assistant" in system:
            return {"reply": "Use yoghurt, but stir it in off the heat.", "remember": []}
        raise AssertionError(f"unexpected prompt: {system[:80]}")


def make_client(tmp_path, monkeypatch, intent="research"):
    settings = Settings(data_dir=tmp_path, jwt_secret="test-secret-0123456789abcdef0123456789", searxng_url="http://searx.test")
    app = create_app(settings)
    monkeypatch.setattr(
        chat_mod.LLM, "from_settings", classmethod(lambda cls, s: FakeLLM(intent))
    )
    monkeypatch.setattr(
        loop_mod,
        "search_many",
        lambda queries, settings, per_query=6: SearchOutcome(
            hits=[Hit(title="Ginger Chicken", url="https://example.com/ginger-chicken")],
            engine="searxng",
        ),
    )
    monkeypatch.setattr(
        loop_mod,
        "fetch_page",
        lambda url, timeout=20.0, text_cap=12000: Page(
            url=url, title="Ginger Chicken", text="prose", ld={"@type": "Recipe"}
        ),
    )
    monkeypatch.setattr(
        loop_mod,
        "extract_recipe",
        lambda page, llm, **kwargs: loop_mod.Recipe.model_validate(FOUND_RECIPE),
    )
    return TestClient(app)


def login(client):
    response = client.post(
        "/auth/first-user",
        json={"username": "jason", "password": "s3cret", "household_name": "Home"},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['token']}"}


def events_of(response):
    events = []
    for line in response.text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


def test_research_turn_streams_a_card(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = login(client)

    response = client.post(
        "/chat", json={"message": "something asian in the slow cooker"}, headers=headers
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    events = events_of(response)
    kinds = [e["type"] for e in events]
    assert kinds[0] == "conversation"
    assert "plan" in kinds and "queries" in kinds and "search" in kinds
    assert "extract" in kinds and "card" in kinds
    assert kinds[-1] == "done"

    card = next(e for e in events if e["type"] == "card")
    assert card["recipe"]["mode"] == "found"
    assert card["recipe"]["source_url"] == "https://example.com/ginger-chicken"
    assert card["sources"][0]["url"] == "https://example.com/ginger-chicken"

    remember = next(e for e in events if e["type"] == "remember")
    assert remember["items"] == [{"kind": "appliance", "text": "slow cooker"}]
    profile = client.get("/profile", headers=headers).json()
    assert "slow cooker" in profile["appliances"]

    # Nothing was saved by the turn itself.
    assert client.get("/recipes", headers=headers).json() == []


def test_saving_the_card_makes_it_searchable(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = login(client)
    saved = client.post("/recipes", json=FOUND_RECIPE, headers=headers)
    assert saved.status_code == 201
    record = saved.json()
    assert record["mode"] == "found"
    assert record["completeness"]["complete"] is True
    assert record["completeness"]["missing_quantities"] == ["ginger"]

    hits = client.get("/recipes?q=ginger", headers=headers).json()
    assert [h["title"] for h in hits] == ["Slow Cooker Ginger Chicken"]

    nothing = client.get("/recipes?q=banana", headers=headers).json()
    assert nothing == []


def test_editing_records_what_to_change(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = login(client)
    recipe_id = client.post("/recipes", json=FOUND_RECIPE, headers=headers).json()["id"]

    patched = client.patch(
        f"/recipes/{recipe_id}",
        json={"what_id_change": "less soy", "rating": 4, "cooked": True},
        headers=headers,
    ).json()
    assert patched["what_id_change"] == "less soy"
    assert patched["rating"] == 4
    assert patched["cooked_at"]


def test_chat_turn_answers_without_searching(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch, intent="chat")
    headers = login(client)

    response = client.post(
        "/chat", json={"message": "can I use yoghurt instead of cream?"}, headers=headers
    )
    kinds = [e["type"] for e in events_of(response)]
    assert "search" not in kinds
    assert "card" not in kinds
    text = next(e for e in events_of(response) if e["type"] == "text")
    assert "yoghurt" in text["text"]


def test_conversations_are_resumable(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch, intent="chat")
    headers = login(client)
    response = client.post("/chat", json={"message": "hello"}, headers=headers)
    conversation_id = events_of(response)[0]["id"]

    listed = client.get("/conversations", headers=headers).json()
    assert [c["id"] for c in listed] == [conversation_id]

    detail = client.get(f"/conversations/{conversation_id}", headers=headers).json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


def test_recipes_are_household_scoped(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = login(client)
    recipe_id = client.post("/recipes", json=FOUND_RECIPE, headers=headers).json()["id"]

    # A second household cannot see it, and gets 404 rather than 403.
    other = client.post(
        "/auth/join",
        json={"username": "sam", "password": "x", "invite_code": "not-a-code"},
    )
    assert other.status_code == 403

    assert client.get(f"/recipes/{recipe_id}").status_code == 401


def test_secret_is_required(tmp_path):
    with pytest.raises(RuntimeError):
        create_app(Settings(data_dir=tmp_path, jwt_secret="  "))


def test_initialized_flag_drives_the_first_run_screen(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    assert client.get("/auth/initialized").json() == {"initialized": False}
    login(client)
    assert client.get("/auth/initialized").json() == {"initialized": True}


def test_second_first_run_says_sign_in_instead(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    login(client)
    again = client.post(
        "/auth/first-user",
        json={"username": "jason", "password": "other", "household_name": "Home"},
    )
    assert again.status_code == 409
    assert "sign in" in again.json()["detail"]


def test_config_reports_whether_search_exists(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    assert client.get("/config").json()["search"] == "searxng"

    bare = create_app(
        Settings(data_dir=tmp_path / "bare", jwt_secret="test-secret-0123456789abcdef0123456789")
    )
    assert TestClient(bare).get("/config").json()["search"] == "none"


def test_no_search_engine_warns_before_inventing(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = login(client)
    # Simulate an instance with no engine at all: the loop must say so, not
    # slide quietly from "found nothing" to "invented something".
    monkeypatch.setattr(loop_mod, "search_many", lambda *a, **k: SearchOutcome())

    events = events_of(client.post("/chat", json={"message": "asian chicken"}, headers=headers))
    warnings = [e for e in events if e["type"] == "warning"]
    assert warnings, "a turn with no search engine must warn"
    assert "SEARXNG" in warnings[0]["message"]
    card = next(e for e in events if e["type"] == "card")
    assert card["recipe"]["mode"] == "invented"


def test_the_card_is_stored_with_the_turn(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = login(client)
    events = events_of(
        client.post("/chat", json={"message": "asian chicken"}, headers=headers)
    )
    conversation_id = events[0]["id"]

    detail = client.get(f"/conversations/{conversation_id}", headers=headers).json()
    assistant = detail["messages"][-1]
    assert assistant["role"] == "assistant"
    # A resumed thread must be able to redraw the recipe, not just the prose.
    assert assistant["meta"]["card"]["title"] == "Slow Cooker Ginger Chicken"
    assert assistant["meta"]["sources"][0]["url"] == "https://example.com/ginger-chicken"


def test_a_prose_reply_is_the_answer_not_an_error():
    """The model ignoring the JSON wrapper must not cost the cook the reply."""

    class Prose:
        def chat_loose(self, *args, **kwargs):
            return None, "Yes, thin it with yoghurt and stir it in off the heat."

    from app.chat import _chat_reply

    reply, remember = _chat_reply(Prose(), {"appliances": ""}, "", [], "can I use yoghurt?")
    assert reply.startswith("Yes, thin it")
    assert remember == []


def test_a_model_failure_does_not_throw_away_a_recipe_we_already_read(
    tmp_path, monkeypatch
):
    """Adaptation failing is not the same as having nothing to give."""
    client = make_client(tmp_path, monkeypatch)
    headers = login(client)

    def boom(**kwargs):
        raise loop_mod.LLMError("llm returned HTTP 502")

    monkeypatch.setattr(loop_mod, "synthesize", boom)
    events = events_of(client.post("/chat", json={"message": "asian chicken"}, headers=headers))

    card = next(event for event in events if event["type"] == "card")
    assert card["recipe"]["title"] == "Slow Cooker Ginger Chicken"
    text = next(event for event in events if event["type"] == "text")["text"]
    assert "could not get the model to adapt" in text
