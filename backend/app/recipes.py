"""Household-scoped recipe CRUD, FTS5 search, and the "what worked" fields.

Recipes arrive here from the chat card's Save button. Nothing is saved
implicitly, so everything in this table is something a person chose to keep.

The search path is FTS5 over title, ingredient text and step text. That is
plenty for tens of recipes and needs no embedding model.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import get_current_user
from app.db import fts_delete, fts_index, get_conn
from app.recipe_schema import Ingredient, Recipe, Step

router = APIRouter(tags=["recipes"])


class RecipeBody(BaseModel):
    """A recipe as the card's Save action sends it."""

    title: str
    mode: str = "found"
    source_url: str | None = None
    source_title: str | None = None
    ingredients: list[Ingredient] = []
    steps: list[Step] = []
    gaps: list[dict[str, Any]] = []
    equipment: list[str] = []
    servings: float | None = None
    time_note: str | None = None
    source_conversation_id: int | None = None


class RecipePatch(BaseModel):
    title: str | None = None
    ingredients: list[Ingredient] | None = None
    steps: list[Step] | None = None
    gaps: list[dict[str, Any]] | None = None
    equipment: list[str] | None = None
    servings: float | None = None
    time_note: str | None = None
    rating: int | None = None
    cooked: bool | None = None
    what_id_change: str | None = None


def _not_found() -> HTTPException:
    # "No such recipe" and "someone else's recipe" answer identically.
    return HTTPException(status_code=404, detail="recipe not found")


def _row_to_record(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(zip(row.keys(), row, strict=True))
    for key in ("ingredients", "steps", "gaps", "equipment", "completeness"):
        record[key] = json.loads(record[key]) if record.get(key) else ([] if key != "completeness" else {})
    return record


def _ingredient_text(ingredients: list[dict[str, Any]]) -> str:
    parts = []
    for item in ingredients:
        line = " ".join(
            str(item.get(k) or "") for k in ("quantity", "unit", "name", "prep")
        ).strip()
        if line:
            parts.append(line)
    return "\n".join(parts)


def _step_text(steps: list[dict[str, Any]]) -> str:
    return "\n".join(str(s.get("text") or "") for s in steps if s.get("text"))


def _fts_query(raw: str) -> str:
    """Turn free text into a safe FTS5 MATCH expression.

    Quoting each token makes FTS operators in the cook's words harmless, and
    OR-ing them means "creamy cold dessert" still matches a recipe that only
    says "creamy".
    """
    tokens = [t for t in re.split(r"[^\w']+", raw.lower()) if len(t) > 1]
    return " OR ".join(f'"{t}"' for t in tokens)


def search_library(
    conn: sqlite3.Connection, household_id: int, query: str, limit: int = 5
) -> list[dict[str, Any]]:
    match = _fts_query(query)
    if not match:
        return []
    try:
        rows = conn.execute(
            """SELECT r.id, r.title, r.source_url, r.mode, r.servings, r.time_note,
                      r.ingredients, r.steps, r.gaps, r.equipment, r.completeness
                 FROM recipes_fts f JOIN recipes r ON r.id = f.rowid
                WHERE recipes_fts MATCH ? AND r.household_id = ?
                ORDER BY rank LIMIT ?""",
            (match, household_id, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        # A malformed MATCH expression is a caller problem, not a crash.
        return []
    return [_row_to_record(row) for row in rows]


def library_as_recipes(rows: list[dict[str, Any]]) -> list[Recipe]:
    """Reshape stored JSON rows into Recipes for the synthesis prompt."""
    out: list[Recipe] = []
    for row in rows:
        try:
            out.append(
                Recipe.model_validate(
                    {
                        "title": row["title"],
                        "mode": row.get("mode") or "found",
                        "source_url": row.get("source_url"),
                        "ingredients": row["ingredients"],
                        "steps": row["steps"],
                        "gaps": row["gaps"],
                        "equipment": row.get("equipment") or [],
                        "servings": row.get("servings"),
                        "time_note": row.get("time_note"),
                    }
                )
            )
        except Exception:
            continue
    return out


@router.get("/recipes")
def list_recipes(
    request: Request,
    user: sqlite3.Row = Depends(get_current_user),
    q: str | None = None,
) -> list[dict[str, Any]]:
    """The household's library, newest first; ``q`` runs FTS5 search."""
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        if q and q.strip():
            rows = search_library(conn, user["household_id"], q, limit=50)
            return rows
        rows = conn.execute(
            "SELECT * FROM recipes WHERE household_id = ? ORDER BY id DESC",
            (user["household_id"],),
        ).fetchall()
    return [_row_to_record(row) for row in rows]


@router.get("/recipes/{recipe_id}")
def get_recipe(
    request: Request, recipe_id: int, user: sqlite3.Row = Depends(get_current_user)
) -> dict[str, Any]:
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        row = conn.execute(
            "SELECT * FROM recipes WHERE id = ? AND household_id = ?",
            (recipe_id, user["household_id"]),
        ).fetchone()
    if row is None:
        raise _not_found()
    return _row_to_record(row)


@router.post("/recipes", status_code=201)
def create_recipe(
    request: Request,
    body: RecipeBody,
    user: sqlite3.Row = Depends(get_current_user),
) -> dict[str, Any]:
    """Save a card. Nothing lands here without this call."""
    ingredients = [i.model_dump() for i in body.ingredients]
    steps = [s.model_dump() for s in body.steps]

    # Completeness is recomputed here rather than trusted from the client, so
    # the badge on the card and the row in the table always agree.
    recipe_model = Recipe(
        title=body.title,
        mode=body.mode,
        source_url=body.source_url,
        source_title=body.source_title,
        ingredients=body.ingredients,
        steps=body.steps,
        gaps=[],
        equipment=body.equipment,
        servings=body.servings,
        time_note=body.time_note,
    )
    from app.recipe_schema import completeness

    marks = completeness(recipe_model)

    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        cursor = conn.execute(
            """INSERT INTO recipes(household_id, created_by, title, mode, source_url,
                    source_title, ingredients, steps, gaps, equipment, servings,
                    time_note, completeness, source_conversation_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                user["household_id"], user["id"], body.title, body.mode,
                body.source_url, body.source_title,
                json.dumps(ingredients, ensure_ascii=False),
                json.dumps(steps, ensure_ascii=False),
                json.dumps(body.gaps, ensure_ascii=False),
                json.dumps(body.equipment, ensure_ascii=False),
                body.servings, body.time_note,
                json.dumps(marks, ensure_ascii=False),
                body.source_conversation_id,
            ),
        )
        recipe_id = cursor.lastrowid
        fts_index(conn, recipe_id, body.title, _ingredient_text(ingredients), _step_text(steps))
        conn.commit()
        row = conn.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    return _row_to_record(row)


@router.patch("/recipes/{recipe_id}")
def patch_recipe(
    request: Request,
    recipe_id: int,
    body: RecipePatch,
    user: sqlite3.Row = Depends(get_current_user),
) -> dict[str, Any]:
    """Edit in place. Unspecified fields are untouched."""
    updates: dict[str, Any] = {}
    if body.title is not None:
        updates["title"] = body.title
    if body.ingredients is not None:
        updates["ingredients"] = json.dumps(
            [i.model_dump() for i in body.ingredients], ensure_ascii=False
        )
    if body.steps is not None:
        updates["steps"] = json.dumps([s.model_dump() for s in body.steps], ensure_ascii=False)
    if body.gaps is not None:
        updates["gaps"] = json.dumps(body.gaps, ensure_ascii=False)
    if body.equipment is not None:
        updates["equipment"] = json.dumps(body.equipment, ensure_ascii=False)
    if body.servings is not None:
        updates["servings"] = body.servings
    if body.time_note is not None:
        updates["time_note"] = body.time_note
    if body.rating is not None:
        updates["rating"] = max(1, min(5, body.rating))
    if body.what_id_change is not None:
        updates["what_id_change"] = body.what_id_change
    if body.cooked is not None:
        updates["cooked_at"] = (
            datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S") if body.cooked else None
        )

    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        row = conn.execute(
            "SELECT * FROM recipes WHERE id = ? AND household_id = ?",
            (recipe_id, user["household_id"]),
        ).fetchone()
        if row is None:
            raise _not_found()
        if updates:
            # Column names are literals from RecipePatch, never user input.
            assignments = ", ".join(f"{c} = ?" for c in updates)
            conn.execute(
                f"UPDATE recipes SET {assignments}, updated_at = datetime('now')"
                " WHERE id = ? AND household_id = ?",
                [*updates.values(), recipe_id, user["household_id"]],
            )
            if {"title", "ingredients", "steps"} & updates.keys():
                fresh = conn.execute(
                    "SELECT title, ingredients, steps FROM recipes WHERE id = ?", (recipe_id,)
                ).fetchone()
                fts_index(
                    conn,
                    recipe_id,
                    fresh["title"],
                    _ingredient_text(json.loads(fresh["ingredients"])),
                    _step_text(json.loads(fresh["steps"])),
                )
            conn.commit()
        row = conn.execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    return _row_to_record(row)


@router.delete("/recipes/{recipe_id}", status_code=204)
def delete_recipe(
    request: Request, recipe_id: int, user: sqlite3.Row = Depends(get_current_user)
) -> None:
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        row = conn.execute(
            "SELECT id FROM recipes WHERE id = ? AND household_id = ?",
            (recipe_id, user["household_id"]),
        ).fetchone()
        if row is None:
            raise _not_found()
        fts_delete(conn, recipe_id)
        conn.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
        conn.commit()
