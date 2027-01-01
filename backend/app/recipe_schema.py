"""The recipe model, shared by extraction, synthesis, persistence and the API.

Same shape as cook-clone's: ingredients are structured fields from the first
write, so a shopping list or a scale-by-servings feature is a data problem
rather than a migration. ``guessed`` exists for invented-mode recipes, where
the model is allowed an educated guess and must say which line it guessed.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, field_validator


class Ingredient(BaseModel):
    name: str
    quantity: str | None = None
    unit: str | None = None
    prep: str | None = None
    # Invented mode only: this quantity was reasoned out, not read.
    guessed: bool = False

    @field_validator("name", mode="before")
    @classmethod
    def _name_from_string(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip() or None
        return v

    @field_validator("quantity", "unit", "prep", mode="before")
    @classmethod
    def _quantity_from_number(cls, v: Any) -> Any:
        # Small local models emit numbers where the schema says string.
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
        return v


class Step(BaseModel):
    text: str

    @field_validator("text", mode="before")
    @classmethod
    def _text_from_string(cls, v: Any) -> Any:
        return v


class Gap(BaseModel):
    field: str
    note: str


class Recipe(BaseModel):
    """A validated recipe.

    ``gaps`` is required on purpose: an answer that omits gaps has not
    considered what it is missing, and must not silently persist as clean.
    """

    title: str
    mode: str = "found"
    source_url: str | None = None
    source_title: str | None = None
    ingredients: list[Ingredient] = []
    steps: list[Step] = []
    gaps: list[Gap]
    equipment: list[str] = []
    servings: float | None = None
    time_note: str | None = None

    @field_validator("ingredients", mode="before")
    @classmethod
    def _coerce_ingredients(cls, v: Any) -> Any:
        if not isinstance(v, list):
            return v
        out: list[Any] = []
        for item in v:
            if isinstance(item, str):
                if item.strip():
                    out.append({"name": item.strip()})
                continue
            out.append(item)
        return out

    @field_validator("steps", mode="before")
    @classmethod
    def _coerce_steps(cls, v: Any) -> Any:
        if not isinstance(v, list):
            return v
        out: list[Any] = []
        for item in v:
            if isinstance(item, str):
                if item.strip():
                    out.append({"text": item.strip()})
                continue
            out.append(item)
        return out

    @field_validator("mode", mode="before")
    @classmethod
    def _mode_known(cls, v: Any) -> Any:
        return v if v in ("found", "invented") else "found"


def completeness(recipe: Recipe) -> dict[str, Any]:
    """The gate, in code rather than in a prompt.

    A recipe counts toward the loop's target only if it passes; the same
    numbers are shown on the card as a quiet badge, so the user sees exactly
    what the gate saw.
    """
    missing = [
        i.name for i in recipe.ingredients if i.quantity is None or not str(i.quantity).strip()
    ]
    complete = (
        bool(recipe.title.strip())
        and len(recipe.ingredients) >= 3
        and len(recipe.steps) >= 2
        and bool(recipe.source_url)
    )
    return {
        "complete": complete,
        "ingredient_count": len(recipe.ingredients),
        "step_count": len(recipe.steps),
        "missing_quantities": missing,
    }
