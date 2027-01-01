# Rummage

A self-hosted cooking assistant for one household. You say what you've got and
what you feel like eating; Rummage goes and finds real recipes on the web, reads
them, and comes back with a recipe card you can save, cook from, and reopen
later.

Made for the moment where you're standing in front of the fridge with chicken
and no plan, and for the specific machines in your kitchen — the slow cooker,
the Ninja Creami, the air fryer, the oven you always forget to preheat.

**The recipe is the durable artifact. The chat is scratch that you can resume.**

## What it does

- **Chat.** Ask a cooking question and get an answer. No web search, no fanfare.
- **Research.** Ask for recipes and it plans a handful of searches, reads the
  pages in parallel, and synthesises from the structured recipes it found — it
  never paraphrases a blog post into a recipe, and never invents a quantity.
- **Recipe cards.** Structured ingredients (name, amount, unit, prep), steps,
  equipment, times, and the source links. Nothing is saved until you tap Save.
- **Library.** Your saved recipes are searched *before* the web next time. Each
  carries a rating, when you last cooked it, and what you'd change.
- **Kitchen profile.** Appliances and dislikes, noted from what you say (with an
  undoable chip), editable at any time.

### Two trust modes

Every card says which it is.

- **Found** — grounded in real pages. Gaps are marked as gaps and every card
  links back to its sources.
- **Invented** — when nothing usable turned up and you still want something to
  cook. Guessed amounts are flagged line by line, and the card is badged.

## Quickstart

You need Docker and an OpenAI-compatible model endpoint. A SearXNG comes
bundled, because an assistant that cannot search can only invent.

```sh
git clone https://github.com/superversivesf/rummage
cd rummage

printf 'RUMMAGE_JWT_SECRET=%s\n' "$(openssl rand -hex 32)" > .env
$EDITOR .env                # set the model endpoint; see below

docker compose up -d --build
curl -s http://localhost:8010/health     # -> {"status": "ok"}
```

Open <http://localhost:8010/>. The first visit offers **First run**, which
creates the household; later members join with the invite code from the
Kitchen tab.

The port is published on `127.0.0.1` only. Put nginx in front for anything
beyond this machine.

## The model

Anything that speaks `POST /chat/completions` works:

```sh
RUMMAGE_LLM_BASE_URL=http://host.docker.internal:11434/v1   # Ollama on the host
RUMMAGE_LLM_MODEL=qwen3:8b
# RUMMAGE_LLM_API_KEY=sk-...                                # if your endpoint wants one
```

With Ollama on the host, it must listen on a non-loopback interface for the
container to reach it:

```sh
OLLAMA_HOST=0.0.0.0 ollama serve
```

Long prompts can exceed Ollama's default context. Raise it server-side rather
than in the client:

```sh
OLLAMA_CONTEXT_LENGTH=12288 ollama serve
```

The default model is an 8B local model. A larger model produces better query
plans and cleaner JSON, and nothing else in the app needs to change.

## Search

`docker compose up` starts a SearXNG alongside the app and points Rummage at
it. Two things in `searxng/settings.yml` matter: the `json` format must stay
enabled, and the `secret_key` should be replaced with your own
(`openssl rand -hex 32`).

Already running SearXNG, or running without Docker? Point at it directly:

```sh
RUMMAGE_SEARXNG_URL=http://127.0.0.1:8888
```

Upstream engines do suspend a busy instance ("duckduckgo: access denied",
"brave: too many requests"). Rummage reports which engine answered and why one
produced nothing, so a suspended engine looks like a suspended engine rather
than a silent fallback to invention.

Without a search engine the app still chats and still searches your saved
library, but it cannot look anything up. It says so: a banner at the top of
the chat, a warning in the turn itself, and invented recipes are badged. If
you run Morphic, its research chat can serve as a second search path:

```sh
RUMMAGE_MORPHIC_URL=http://host.docker.internal:3000
```

### SearXNG without Docker (macOS)

```sh
mkdir -p ~/.local/share/searxng && cd ~/.local/share/searxng
git clone --depth 1 https://github.com/searxng/searxng src
python3.12 -m venv venv
venv/bin/pip install -r src/requirements.txt -r src/requirements-server.txt
venv/bin/pip install --no-build-isolation -e src
```

Then copy this repo's `searxng/settings.yml` next to it, and run:

```sh
SEARXNG_SETTINGS_PATH=~/.local/share/searxng/settings.yml \
  ~/.local/share/searxng/venv/bin/python -m searx.webapp
```

## How the research loop works

1. One model call decides whether this is a question or a request for recipes,
   and if recipes, plans three to five queries along three axes — the dish, the
   technique, the equipment.
2. All queries go out in parallel. Pages are fetched in parallel.
3. **Structured data first.** Recipe pages publish `schema.org/Recipe` JSON-LD;
   reading it is exact and free. Only pages without it get a model pass.
4. **A completeness gate in code** decides what counts: a title, at least three
   ingredients, two steps, a source. Pages that fail do not count toward the
   target.
5. Stop at three complete recipes, or at ninety seconds. One reflection round
   re-searches if fewer than two turned up. Never a third. The budget binds on
   the expensive paths too: pages get a model extraction only if they look like
   recipes, and only a few per turn, so a nonsense query cannot burn four
   minutes on listicles.
6. Synthesis sees the parsed recipes, your constraints, your profile and your
   library — **never page prose**. That is what keeps amounts honest.
7. Every phase streams to the browser, so a slow turn looks like work happening
   instead of a spinner.

## The gold set

Ten prompts covering the cases that matter: the Creami's physics, the slow
cooker, baking ratios, a substitution, three constraints at once, a nonsense
dish, and the fridge-emptying leftovers case. Each one asserts **properties,
never text** — a different recipe for the same request is fine, a dropped
source, an unmarked missing amount or an invented machine constraint is not.

```sh
cd backend
RUMMAGE_LLM_BASE_URL=http://localhost:11434/v1 \
RUMMAGE_LLM_MODEL=deepseek-v4.1-flash:cloud \
RUMMAGE_SEARXNG_URL=http://127.0.0.1:8888 \
  .venv/bin/python -m tools.gold

# one case, or machine-readable
.venv/bin/python -m tools.gold --only creami
.venv/bin/python -m tools.gold --json
```

It runs against a throwaway database, so it never touches your chats or
library. Run it after any change to a prompt or to the loop.

The properties themselves are covered by the normal test suite (fabricated
events, no model needed). The live run is opt-in:

```sh
RUMMAGE_GOLD=1 .venv/bin/python -m pytest tests/test_gold.py
```

## Development

```sh
cd backend
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
RUMMAGE_JWT_SECRET=dev-secret-dev-secret-dev-secret \
RUMMAGE_DATA_DIR=./data \
  .venv/bin/uvicorn app.main:create_app --factory --reload --port 8010
```

The client is plain HTML, CSS and JavaScript in `backend/web/`; there is no
build step, and the API serves it.

## Status

Built and tested: chat, the research loop, streaming progress, recipe cards,
saving, FTS5 library search, the kitchen profile with undoable memory chips,
conversation history.

Not built yet: recipe import of any kind (that is
[cook-clone](https://github.com/superversivesf/cook-clone)'s job), pantry
tracking, meal planning.

## License

MIT.
