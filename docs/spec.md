# Rummage — household cooking assistant

Status: agreed through a grilling session, pre-implementation.
Date: 2027-01-01.
Repo: `~/Repos/rummage`.

## What it is

A self-hosted cooking and baking chat assistant for one household. You talk
about what you want to make; it goes and finds real recipes on the web,
reads them, and comes back with a structured recipe card you can save, cook
from, and reopen later.

**The recipe is the durable artifact. The chat is resumable scratch.**

The core moment: *"I have chicken in the fridge and I want something Asian in
the slow cooker"* — a back-and-forth that ends in a recipe plus a list of what
to pick up. The same shape covers the Ninja Creami, the slushie maker,
cornbread and pancakes. It is a general "help me cook something" assistant,
not a search box.

## Non-goals for v1

- **No recipe import.** No video, no photo, no paste-a-URL. cook-clone stays
  the video grabber, with its own separate library, untouched.
- No pantry inventory.
- No meal planning calendar, no shopping-list app, no timers.
- No multi-tenancy, no billing, no public signup. Household only.
- No Flutter client. Web PWA only.
- No vector search. FTS5 only.

## Shape

- **New repo and new stack**, seeded by copying what is reusable out of
  cook-clone. Separate database, separate library, separate deployment.
- **Backend**: Python, FastAPI, SQLite in WAL mode on a mounted volume.
- **LLM**: any OpenAI-compatible endpoint. Config is `base_url`, `model`,
  optional `api_key`. Default `http://host.docker.internal:11434/v1` so an
  Ollama household works with no configuration. Everything goes through a
  single `llm.py` client with tolerant JSON parsing (small local models will
  not always honour a schema).
- **Search**: SearXNG JSON API. If it is not configured or returns nothing,
  the app degrades to library-only and says so loudly instead of pretending
  it searched.
- **Web search fallback**: the existing Morphic driver from cook-clone may be
  kept behind the same interface as an optional fallback.
- **Deployment**: one `docker-compose.yml`, `.env` driven, public repo,
  household-only auth (first user creates the household, second joins with an
  invite code).

### Copied from cook-clone

Reuse wholesale: auth + household/invite, `db`, `config`, the JSON-LD
(schema.org/Recipe) page extraction, the recipe synthesis prompt and its
gap-marking rules, the structured recipe schema, and the SearXNG/Morphic
search driver.

Not copied: imports API, job worker, transcribe, vision, media, video_fetch.

## The loop

Morphic's research loop is the reference structure. Retuned so that it is not
trying to answer every turn in ninety seconds.

1. **Intent decides speed.** A quick question ("what goes with chicken?",
   "can I use yogurt instead?") is a single LLM call with no web access.
   Research intent ("what can I make", "find me something for the Creami",
   "give me a recipe") enters the loop.
2. **Query plan.** One structured call emits 3–5 queries along three fixed
   axes: the literal dish, the technique or constraint, and the equipment.
   Dedupe them. No agentic query-by-query wandering - it is where these loops
   burn their budget for nothing.
3. **Retrieve.** All queries fire in parallel against SearXNG. Collect
   candidate URLs.
4. **Extract.** Fetch candidate pages in parallel. JSON-LD first; LLM over page
   text only when there is no structured recipe data.
5. **Gate.** A recipe counts only if it passes the completeness check, which
   lives in code, not in a prompt:
   - a title
   - at least 3 ingredients, each with a name and either a quantity or an
     explicit "unknown"
   - at least 2 steps
   - a source URL
6. **Stop.** Stop at the first 3 complete recipes that satisfy the stated
   constraints, or at a hard 90-second cap. Allow **one** reflection round
   which re-searches with refined queries, and only if fewer than 2 usable
   recipes came back. Never a third.
7. **Synthesise.** The synthesiser sees structured extractions (name,
   ingredients as fields, steps, time, servings, source URL), the user's
   constraints, the kitchen profile, and the top library hits. **It never sees
   raw page text.** That is what stops it inventing quantities.
8. **Report.** Thin results are stated plainly. A single blog post is not
   dressed up as three options.

Being slow is acceptable. The first turn and the final recipe turn may take a
minute. The middle turns should feel quicker.

## Two trust modes

Every recipe carries a `mode`, and the UI shows it.

- **Found** — retrieval-grounded. Never invents a quantity. Gaps are marked as
  gaps. The card carries "adapted from" links to the real sources.
- **Invented** — may make educated guesses. Badged as invented. Guessed
  quantities are flagged line by line rather than blended into the rest.

Nothing is saved without an explicit tap.

## Memory

- **Kitchen profile**, one editable record per household: appliances, dietary
  rules, dislikes. Free text, injected into every research and synthesis call.
  A few hardcoded notes for machines with real physical constraints (Creami
  pint capacity and the 24-hour freeze, slow cooker one-pot behaviour).
- **Auto-extraction with confirmation.** The model may emit a side-channel
  `remember: [...]` list. The UI surfaces each as an undoable chip: "Noted,
  you have a Ninja Creami". Never silent, never a database, editable directly
  in settings.
- **Long chats** keep a rolling summary plus the last ~6 turns verbatim. The
  research loop receives the summary and current constraints only, never the
  whole thread, so an 8B model's context stays comfortable.

## Pantry and the shopping list

No inventory. What you have lives in the conversation. The shopping list is
the diff between the recipe and what you said you have, rendered as an
editable checklist and not stored. If you have cooked with an ingredient
before, assume it is obtainable from the pantry or the shop.

## Data model (SQLite)

- `households`, `users` — copied from cook-clone (invite code, JWT).
- `conversations` — id, household_id, title, rolling summary, timestamps.
- `messages` — id, conversation_id, role, content, json meta (queries run,
  sources, remember list), created_at.
- `recipes` — id, household_id, title, `mode`, source_url, source_title,
  ingredients (json), steps (json), equipment, times, servings, completeness
  flags (json), rating, `cooked_at`, `what_id_change`, source_conversation_id,
  created_at.
- `profile` — one row per household: appliances, diet, dislikes.
- `recipes_fts` — FTS5 virtual table over title, ingredient text and step text.

Ingredients stay structured fields (name / quantity / unit / prep), following
cook-clone.

## API and streaming

- `POST /chat` — `{conversation_id?, message}` → SSE stream. Events:
  `queries` (the plan that was run), `search` (pages found), `extract`
  (page passed or failed the gate), `reflect` (when triggered), `card`
  (structured recipe), `remember` (profile suggestion), `done`, `error`.
- `GET /conversations`, `GET /conversations/:id`.
- `POST /recipes` (save a card), `PATCH /recipes/:id` (edit in place),
  `GET /recipes?q=` (FTS5), `GET /recipes/:id`.
- `GET/PUT /profile`.
- Auth endpoints as in cook-clone.

## Client

PWA, served by the same container. Screens: a chat thread with inline recipe
cards and a live phase readout, the recipe card / cook view, library search,
and the profile settings page. Dark theme.

Progress must be visible. Queries run, pages found, pages extracted, and
reflection are streamed as they happen. A sixty-second wait with narration is
fine; sixty seconds of spinner is not.

## Configuration

`RUMMAGE_LLM_BASE_URL`, `RUMMAGE_LLM_MODEL`, `RUMMAGE_LLM_API_KEY`,
`RUMMAGE_SEARXNG_URL` (optional, with a documented degradation),
`RUMMAGE_JWT_SECRET` (required, the app refuses to start without it),
`RUMMAGE_DB_PATH`.

## Quality

- **Completeness** is the gate above, evaluated in code and shown as a quiet
  badge on the card ("2 ingredients missing quantities").
- **Gold set**: about ten prompts covering Creami, slow cooker Asian, cornbread,
  a substitution, a pure-invention request, and a thin-search case. Assertions
  are properties, never exact text: at least 2 sources, every ingredient has a
  quantity or an explicit gap, sources cited, no invented equipment
  constraints, invented mode badged. Run it after any change to the loop or a
  prompt.

## Build order

1. **Thin path.** One turn → one query → one page → one extracted recipe →
   one saved card. No streaming, no memory, no library search, ugly UI. If
   that produces something worth cooking, everything else is polish. If it
   does not, streaming and memory chips will not save it.
2. Streaming progress over SSE.
3. Kitchen profile and the remember chips.
4. Library-first search with FTS5, ratings, `cooked_at`, `what_id_change`.
5. The gold set.

## Risks

- **The loop finds nothing worth cooking.** Recipe sites are SEO sludge. This
  is the one failure the rest of the design cannot fix, which is why the thin
  path comes first.
- **Small local models.** qwen3:8b may not reliably produce the query plan,
  the extractions or the strict JSON. Tolerant parsing plus a fallback path,
  and the endpoint is configurable if it needs a bigger model.
- **SearXNG quality.** Without it there is no web at all, so the degradation
  path must be honest and obvious.
- **Scope creep back toward cook-clone.** Import, pantry and meal planning are
  deliberately out; cook-clone stays the importer.
