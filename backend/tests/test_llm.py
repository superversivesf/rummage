"""The client's tolerance rules: JSON when it comes, prose when it does not.

A local model answering in sentences used to destroy an otherwise good reply,
so this is the seam worth pinning down.
"""

import pytest

import app.llm as llm_mod
from app.llm import LLM, LLMError


class _Response:
    def __init__(self, status: int, content: str):
        self.status_code = status
        self._content = content
        self.text = content

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


def stub(monkeypatch, content, status=200):
    monkeypatch.setattr(llm_mod.httpx, "post", lambda *a, **k: _Response(status, content))


def test_a_fenced_json_object_is_parsed(monkeypatch):
    stub(monkeypatch, '```json\n{"reply": "hello", "remember": []}\n```')
    parsed, raw = LLM("http://x/v1", "m").chat_loose("s", "u")
    assert parsed["reply"] == "hello"
    assert "hello" in raw


def test_prose_is_returned_rather_than_lost(monkeypatch):
    stub(monkeypatch, "Yes, that glaze is meant to be sharp.")
    parsed, raw = LLM("http://x/v1", "m").chat_loose("s", "u")
    assert parsed is None
    assert raw == "Yes, that glaze is meant to be sharp."


def test_json_with_preamble_is_found(monkeypatch):
    stub(monkeypatch, 'Sure! {"queries": ["a", "b"]} Hope that helps.')
    parsed, _ = LLM("http://x/v1", "m").chat_loose("s", "u")
    assert parsed == {"queries": ["a", "b"]}


def test_where_json_is_required_prose_still_raises(monkeypatch):
    stub(monkeypatch, "I would rather answer in sentences.")
    with pytest.raises(LLMError):
        LLM("http://x/v1", "m").chat_json("s", "u")


def test_http_failure_says_what_happened(monkeypatch):
    stub(monkeypatch, "rate limited", status=429)
    with pytest.raises(LLMError) as caught:
        LLM("http://x/v1", "m").chat("s", "u")
    assert "429" in str(caught.value)
