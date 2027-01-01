"""One OpenAI-compatible chat client.

Nothing here knows about Ollama, OpenAI, or anyone else: it speaks
``POST {base_url}/chat/completions``. The JSON handling is deliberately
forgiving, because the household's default model is an 8B local model that
wraps JSON in fences and occasionally adds a sentence of preamble. Tolerance
is normalisation, not invention: a response that cannot be coerced into a
JSON object still raises.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from app.config import Settings


class LLMError(RuntimeError):
    """The endpoint failed, or answered with something unusable."""


# Process-wide token accounting. The app itself never reads this; the model
# bake-off does, because pricing a run honestly needs the tokens it actually
# spent rather than a guess from character counts.
USAGE: dict[str, int] = {
    "prompt_tokens": 0,
    "cached_tokens": 0,
    "completion_tokens": 0,
    "calls": 0,
}


def reset_usage() -> None:
    for key in USAGE:
        USAGE[key] = 0


def usage() -> dict[str, int]:
    return dict(USAGE)


def _record_usage(payload: dict, prompt: str, completion: str) -> None:
    reported = payload.get("usage") or {}
    prompt_tokens = reported.get("prompt_tokens")
    completion_tokens = reported.get("completion_tokens")
    cached = (reported.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    USAGE["prompt_tokens"] += (
        int(prompt_tokens) if isinstance(prompt_tokens, int) else len(prompt) // 4
    )
    USAGE["completion_tokens"] += (
        int(completion_tokens) if isinstance(completion_tokens, int) else len(completion) // 4
    )
    USAGE["cached_tokens"] += int(cached) if isinstance(cached, int) else 0
    USAGE["calls"] += 1


def _strip_fences(content: str) -> str:
    stripped = content.strip()
    if stripped.startswith("```"):
        first_newline = stripped.find("\n")
        stripped = stripped[first_newline + 1 :] if first_newline != -1 else stripped
        if stripped.rstrip().endswith("```"):
            stripped = stripped.rstrip()[:-3].rstrip()
    return stripped


def _first_object(content: str) -> str | None:
    """The outermost ``{...}`` slice of a string, or None.

    Handles the "Sure! Here is the JSON: {...} Hope that helps" shape as well
    as a fenced block. Brace counting ignores braces inside strings, which is
    enough for prompts that never ask for prose.
    """
    start = content.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(content)):
        ch = content[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return content[start : i + 1]
    return None


class LLM:
    """A chat client bound to one OpenAI-compatible base URL."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 180.0,
        max_tokens: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.max_tokens = max_tokens

    @classmethod
    def from_settings(cls, settings: Settings) -> LLM:
        return cls(
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            api_key=settings.llm_api_key,
            timeout=settings.llm_timeout_seconds,
            max_tokens=settings.llm_max_tokens,
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def chat(
        self,
        system: str,
        user: str,
        temperature: float = 0.3,
        json_mode: bool = False,
        timeout: float | None = None,
    ) -> str:
        """One non-streaming completion, returned as raw text."""
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if self.max_tokens:
            body["max_tokens"] = self.max_tokens
        if json_mode:
            # Honoured by OpenAI, vLLM and llama.cpp; Ollama accepts and
            # ignores it, which is why chat_json also parses tolerantly.
            body["response_format"] = {"type": "json_object"}
        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers=self._headers(),
                timeout=timeout or self.timeout,
            )
        except httpx.HTTPError as exc:
            raise LLMError(f"llm request failed: {exc!r}") from exc
        if response.status_code != 200:
            raise LLMError(f"llm returned HTTP {response.status_code}: {response.text[:300]}")
        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMError(f"llm returned an unexpected body: {exc!r}") from exc
        _record_usage(data, user, content)
        return content

    def chat_loose(
        self, system: str, user: str, temperature: float = 0.1, timeout: float | None = None
    ) -> tuple[dict | None, str]:
        """One call that asks for JSON but accepts prose.

        Local models routinely ignore ``response_format`` and answer in
        sentences. The sentences are usually a perfectly good answer to the
        cook; only the optional extras around them (a "remember" list) are
        lost. Returns ``(parsed_or_None, raw_text)``.
        """
        content = self.chat(system, user, temperature=temperature, json_mode=True, timeout=timeout)
        for candidate in (content, _strip_fences(content), _first_object(content)):
            if not candidate:
                continue
            try:
                parsed = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed, content
        return None, content

    def chat_json(
        self, system: str, user: str, temperature: float = 0.1, timeout: float | None = None
    ) -> dict:
        """Where the shape is truly required: raises instead of accepting prose."""
        parsed, content = self.chat_loose(system, user, temperature=temperature, timeout=timeout)
        if parsed is None:
            raise LLMError(f"llm returned unusable JSON: {content[:300]!r}")
        return parsed
