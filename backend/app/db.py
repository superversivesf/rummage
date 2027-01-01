"""SQLite access and schema.

One database in the data dir, WAL journaling, ``sqlite3.Row`` rows, foreign
keys enforced. Tables are created idempotently at startup, so an empty volume
and an upgraded volume take the same path.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS households(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  invite_code TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));""",
    """CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, household_id INTEGER NOT NULL REFERENCES households(id),
  username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));""",
    """CREATE TABLE IF NOT EXISTS conversations(
  id INTEGER PRIMARY KEY, household_id INTEGER NOT NULL REFERENCES households(id),
  title TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')));""",
    """CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK(role IN ('user','assistant')),
  content TEXT NOT NULL DEFAULT '',
  meta TEXT NOT NULL DEFAULT '{}',   -- JSON: queries, sources, remember, phase
  created_at TEXT NOT NULL DEFAULT (datetime('now')));""",
    """CREATE TABLE IF NOT EXISTS recipes(
  id INTEGER PRIMARY KEY, household_id INTEGER NOT NULL REFERENCES households(id),
  created_by INTEGER REFERENCES users(id),
  title TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL DEFAULT 'found' CHECK(mode IN ('found','invented')),
  source_url TEXT, source_title TEXT,
  ingredients TEXT NOT NULL DEFAULT '[]',   -- JSON: [{name,quantity,unit,prep,guessed}]
  steps TEXT NOT NULL DEFAULT '[]',         -- JSON: [{text}]
  gaps TEXT NOT NULL DEFAULT '[]',          -- JSON: [{field,note}]
  equipment TEXT NOT NULL DEFAULT '[]',     -- JSON: [str]
  servings REAL, time_note TEXT,
  completeness TEXT NOT NULL DEFAULT '{}',  -- JSON: {complete, ingredient_count, missing_quantities}
  rating INTEGER,                            -- 1-5, null until cooked
  cooked_at TEXT,
  what_id_change TEXT NOT NULL DEFAULT '',
  source_conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')));""",
    """CREATE TABLE IF NOT EXISTS profile(
  household_id INTEGER PRIMARY KEY REFERENCES households(id),
  appliances TEXT NOT NULL DEFAULT '', diet TEXT NOT NULL DEFAULT '',
  dislikes TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT (datetime('now')));""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS recipes_fts
  USING fts5(title, ingredients, steps);""",
    "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, id);",
    "CREATE INDEX IF NOT EXISTS idx_conversations_household ON conversations(household_id, id);",
    "CREATE INDEX IF NOT EXISTS idx_recipes_household ON recipes(household_id, id);",
)


def get_conn(data_dir: Path) -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "rummage.db")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA:
        conn.execute(statement)
    conn.commit()


def fts_index(conn: sqlite3.Connection, recipe_id: int, title: str,
              ingredients: str, steps: str) -> None:
    """Replace the search row for one recipe (FTS5 has no upsert)."""
    conn.execute("DELETE FROM recipes_fts WHERE rowid = ?", (recipe_id,))
    conn.execute(
        "INSERT INTO recipes_fts(rowid, title, ingredients, steps) VALUES (?, ?, ?, ?)",
        (recipe_id, title, ingredients, steps),
    )


def fts_delete(conn: sqlite3.Connection, recipe_id: int) -> None:
    conn.execute("DELETE FROM recipes_fts WHERE rowid = ?", (recipe_id,))
