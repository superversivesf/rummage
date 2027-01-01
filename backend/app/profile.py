"""The kitchen profile: appliances, diet, dislikes.

One editable record per household, always injected into the assistant's
prompt. Facts arrive here by auto-extraction with a visible, undoable chip in
the UI, and can be edited by hand at any time - which is the only thing that
keeps a profile from quietly rotting into wrong.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from app.auth import get_current_user
from app.chat import _profile
from app.db import get_conn

router = APIRouter(tags=["profile"])


class ProfileBody(BaseModel):
    appliances: str = ""
    diet: str = ""
    dislikes: str = ""


@router.get("/profile")
def get_profile(
    request: Request, user: sqlite3.Row = Depends(get_current_user)
) -> dict[str, str]:
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        return _profile(conn, user["household_id"])


@router.put("/profile")
def put_profile(
    request: Request,
    body: ProfileBody,
    user: sqlite3.Row = Depends(get_current_user),
) -> dict[str, str]:
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        conn.execute(
            """INSERT INTO profile(household_id, appliances, diet, dislikes)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(household_id) DO UPDATE SET
                 appliances = excluded.appliances, diet = excluded.diet,
                 dislikes = excluded.dislikes, updated_at = datetime('now')""",
            (user["household_id"], body.appliances, body.diet, body.dislikes),
        )
        conn.commit()
        return _profile(conn, user["household_id"])
