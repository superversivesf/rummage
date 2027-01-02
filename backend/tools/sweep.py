"""Model bake-off: run the gold set against every model and price the result.

Two things make this a fair comparison rather than a noisy one:

* **Search is cached.** Every model sees the same pages for the same query, so
  a difference in results is a difference in the model, not in whichever
  upstream happened to be suspended that minute.
* **Tokens are measured, not estimated.** The client reports what the endpoint
  billed, and the price table is applied to that.

    cd backend
    .venv/bin/python -m tools.sweep                 # all cloud models
    .venv/bin/python -m tools.sweep --models glm-5.3-flash:cloud
    .venv/bin/python -m tools.sweep --report        # re-print the last run

Prices are Ollama Cloud's published rates (USD per million tokens, standard
rate, fetched 2027-01-02 from ollama.com/pricing). Off-peak halves
deepseek-v4.1-flash and deepseek-v4-pro; the standard rate is used here so
models compare fairly.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

import app.loop as loop_mod
from app.config import Settings
from app.extract import Page
from app.llm import reset_usage, usage
from app.main import create_app
from app.search import Hit, SearchOutcome
from tools.gold import CASES, Case, run_case

# USD per million tokens: (input, output).
PRICES: dict[str, tuple[float, float]] = {
    "beam:cloud": (0.125, 0.40),
    "deepseek-v4.1-flash:cloud": (0.30, 1.20),
    "deepseek-v4-pro:cloud": (1.32, 3.96),
    "ergo:cloud": (1.10, 3.30),
    "gemma4:31b-cloud": (0.14, 0.40),
    "glm-5.3-flash:cloud": (0.15, 0.50),
    "glm-5.4:cloud": (1.40, 4.40),
    "gpt-oss:120b-cloud": (0.15, 0.60),
    "gpt-oss:20b-cloud": (0.07, 0.30),
    "inkling-2-small:cloud": (0.30, 1.00),
    "kimi-k3.1-pro:cloud": (2.00, 10.00),
    "mimo-v2.6-flash:cloud": (0.14, 0.28),
    "mimo-v2.6-pro:cloud": (0.435, 0.87),
    "minimax-m3.1-flash:cloud": (0.15, 0.60),
    "mistral-large-4:cloud": (0.70, 2.10),
    "muse-spark-open:cloud": (1.25, 4.25),
    "nemotron-3-super:cloud": (0.015, 0.60),
    "nemotron-3-ultra:cloud": (0.10, 3.00),
}


def installed_models() -> list[str]:
    """Chat models the endpoint actually has, minus the price table's gaps."""
    try:
        out = subprocess.run(
            ["curl", "-s", "http://localhost:11434/api/tags"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        names = [m["name"] for m in json.loads(out)["models"]]
    except Exception:
        return sorted(PRICES)
    return [name for name in names if "embed" not in name.lower() and ":" in name]


class SearchCache:
    """Search results and pages, shared across models and persisted to disk."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"queries": {}, "pages": {}}
        if path.exists():
            self.data = json.loads(path.read_text())
        self.hits = 0
        self.misses = 0

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False))

    def search(self, queries: list[str], settings: Settings, per_query: int = 6):
        key = "\u0001".join(queries)
        if key in self.data["queries"]:
            self.hits += 1
            stored = self.data["queries"][key]
            return SearchOutcome(
                hits=[Hit(**hit) for hit in stored["hits"]],
                engine=stored["engine"],
                notes=stored.get("notes") or [],
            )
        self.misses += 1
        real = loop_mod.__dict__["_real_search_many"](queries, settings, per_query)
        self.data["queries"][key] = {
            "hits": [hit.__dict__ for hit in real.hits],
            "engine": real.engine,
            "notes": real.notes,
        }
        self._save()
        return real

    def page(self, url: str, timeout: float = 20.0, text_cap: int = 12000) -> Page:
        if url in self.data["pages"]:
            self.hits += 1
            stored = self.data["pages"][url]
            return Page(url=url, title=stored["title"], text=stored["text"], ld=stored["ld"])
        self.misses += 1
        page = loop_mod.__dict__["_real_fetch_page"](url, timeout=timeout, text_cap=text_cap)
        self.data["pages"][url] = {"title": page.title, "text": page.text, "ld": page.ld}
        self._save()
        return page


def install_cache(cache: SearchCache) -> None:
    loop_mod.__dict__.setdefault("_real_search_many", loop_mod.search_many)
    loop_mod.__dict__.setdefault("_real_fetch_page", loop_mod.fetch_page)
    loop_mod.search_many = cache.search
    loop_mod.fetch_page = cache.page


def run_case_on(model: str, case: Case, cache: SearchCache) -> dict[str, Any]:
    settings = Settings(
        data_dir=Path(tempfile.mkdtemp(prefix="rummage-sweep-")),
        jwt_secret="sweep-secret-0123456789abcdef0123456789",
        llm_model=model,
    )
    client = TestClient(create_app(settings))
    token = client.post(
        "/auth/first-user",
        json={"username": "sweep", "password": "sweep", "household_name": "Sweep"},
    ).json()["token"]

    reset_usage()
    started = time.monotonic()
    outcome = run_case(client, {"Authorization": f"Bearer {token}"}, case)
    tokens = usage()
    seconds = time.monotonic() - started

    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    cost = (
        tokens["prompt_tokens"] * price_in + tokens["completion_tokens"] * price_out
    ) / 1_000_000

    return {
        "model": model,
        "case": case.name,
        "ok": outcome.ok,
        "failures": outcome.failures,
        "seconds": round(seconds, 1),
        "mode": outcome.mode,
        "title": outcome.title,
        "tokens_in": tokens["prompt_tokens"],
        "tokens_out": tokens["completion_tokens"],
        "calls": tokens["calls"],
        "cost": cost,
    }


def unreachable(row: dict[str, Any]) -> bool:
    """Did the request never reach the model?

    A turn that fails on DNS or a socket has zero tokens: no prompt was ever
    billed. That is the network, not the model, and it must not be scored as a
    model failure - otherwise a dropped connection reads as a stupid model.
    """
    return not row["ok"] and row["tokens_in"] == 0


def summarise(rows: list[dict[str, Any]]) -> str:
    clean = [row for row in rows if not unreachable(row)]
    dropped = len(rows) - len(clean)

    by_model: dict[str, list[dict[str, Any]]] = {}
    for row in clean:
        by_model.setdefault(row["model"], []).append(row)

    lines = [
        "| model | pass | avg s | in tok | out tok | $/turn | $/success | recipes per $300 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    table = []
    for model, results in by_model.items():
        passed = sum(1 for r in results if r["ok"])
        n = len(results)
        avg_s = sum(r["seconds"] for r in results) / n
        avg_in = sum(r["tokens_in"] for r in results) / n
        avg_out = sum(r["tokens_out"] for r in results) / n
        per_turn = sum(r["cost"] for r in results) / n
        per_success = (sum(r["cost"] for r in results) / passed) if passed else float("inf")
        table.append(
            {
                "model": model, "passed": passed, "n": n, "avg_s": avg_s,
                "avg_in": avg_in, "avg_out": avg_out,
                "per_turn": per_turn, "per_success": per_success,
            }
        )

    # A model whose run lost cases to the network is only partly measured; say
    # so in the table rather than quietly ranking it on a short sample.
    partial = {
        model
        for model in {row["model"] for row in rows}
        if len(by_model.get(model, [])) < len({row["case"] for row in rows})
    }

    # Quality first: a cheap model that fails is not a bargain, it is a second
    # question and another two minutes of the cook's evening.
    table.sort(key=lambda row: (-row["passed"] / row["n"], row["per_success"], row["avg_s"]))
    for row in table:
        per_success = row["per_success"]
        if per_success == float("inf"):
            cost_per_success, affordable = "n/a", "n/a"
        else:
            cost_per_success = f"${per_success:.5f}"
            # A month's usage credits, spent on nothing but recipes.
            affordable = f"{300 / per_success:,.0f}" if per_success else "n/a"
        flag = " *(partial: network)*" if row["model"] in partial else ""
        lines.append(
            f"| {row['model']}{flag} | {row['passed']}/{row['n']} | {row['avg_s']:.0f} "
            f"| {row['avg_in']:.0f} | {row['avg_out']:.0f} | ${row['per_turn']:.5f} "
            f"| {cost_per_success} | {affordable} |"
        )
    if dropped:
        lines.append("")
        lines.append(
            f"{dropped} turn(s) never reached the model (DNS/socket) and are excluded."
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.sweep")
    parser.add_argument("--models", help="comma-separated; default all installed")
    parser.add_argument("--cases", help="comma-separated case names; default all")
    parser.add_argument("--out", default="results", help="directory for results")
    parser.add_argument("--cache", default=".gold-cache/search.json")
    parser.add_argument("--report", action="store_true", help="print the last run only")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    results_path = out_dir / "sweep.json"

    if args.report:
        if not results_path.exists():
            print("no results yet")
            return 1
        print(summarise(json.loads(results_path.read_text())["rows"]))
        return 0

    models = (
        [m.strip() for m in args.models.split(",") if m.strip()]
        if args.models
        else installed_models()
    )
    cases = [case for case in CASES if not args.cases or case.name in set(args.cases.split(","))]

    cache = SearchCache(Path(args.cache))
    install_cache(cache)
    os.environ.setdefault("RUMMAGE_LLM_TIMEOUT_SECONDS", "90")

    rows: list[dict[str, Any]] = []
    out_dir.mkdir(parents=True, exist_ok=True)

    for model in models:
        print(f"\n=== {model} ===", flush=True)
        for case in cases:
            row = run_case_on(model, case, cache)
            rows.append(row)
            status = "PASS" if row["ok"] else "FAIL"
            print(
                f"{status}  {case.name:22} {row['seconds']:5.1f}s  "
                f"{row['tokens_in']:5d}/{row['tokens_out']:4d} tok  "
                f"${row['cost']:.5f}  {row['title'][:40]}",
                flush=True,
            )
            if row["failures"]:
                for failure in row["failures"]:
                    print(f"        - {failure}", flush=True)
            # Written every case so a long run that dies still leaves data.
            results_path.write_text(
                json.dumps({"rows": rows, "cache": {"hits": cache.hits, "misses": cache.misses}}, indent=2)
            )

    results_path.write_text(
        json.dumps({"rows": rows, "cache": {"hits": cache.hits, "misses": cache.misses}}, indent=2)
    )
    print("\n" + summarise(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
