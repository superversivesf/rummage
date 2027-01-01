"""Authentication: bcrypt password hashing, JWT minting/validation, and the
/auth endpoints (first-user registration, invite-gated join, and login) plus
the household invite-code endpoint.

Endpoints read the database via ``db.get_conn`` against the app's data dir;
the schema is created once in ``create_app`` at startup.
"""

import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.config import Settings
from app.db import get_conn

# bcrypt only ever uses the first 72 bytes of a password and raises on longer
# input, so hash and verify truncate explicitly to the same bytes.
_BCRYPT_MAX_BYTES = 72


def _as_bcrypt_bytes(pw: str) -> bytes:
    return pw.encode("utf-8")[:_BCRYPT_MAX_BYTES]


def hash_password(pw: str) -> str:
    """Hash a password with bcrypt, truncating to bcrypt's 72-byte limit."""
    return bcrypt.hashpw(_as_bcrypt_bytes(pw), bcrypt.gensalt()).decode("utf-8")


def verify_password(pw: str, hashed: str) -> bool:
    """Check a password against a bcrypt hash; False for any mismatch or
    malformed hash."""
    try:
        return bcrypt.checkpw(_as_bcrypt_bytes(pw), hashed.encode("utf-8"))
    except ValueError:
        return False


def create_token(user_id: int, household_id: int, settings: Settings) -> str:
    """Mint an HS256 JWT for a user (``sub``) and their household.

    Settings are passed in rather than read from the environment so that a
    test (or a second app instance) signs with the secret it was configured
    with, not whatever the process happens to have.
    """
    payload = {
        "sub": str(user_id),
        "household_id": household_id,
        "exp": datetime.now(UTC) + timedelta(hours=settings.jwt_exp_hours),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def decode_token(token: str, settings: Settings) -> dict | None:
    """Decode and validate a JWT; None on any failure (bad signature,
    expiry, malformed token, missing required claims)."""
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    except (jwt.PyJWTError, TypeError, ValueError):
        return None
    if "sub" not in payload or "household_id" not in payload:
        return None
    return payload


def get_current_user(request: Request) -> sqlite3.Row:
    """FastAPI dependency: resolve the request's Bearer token to the user row,
    401 on missing/expired/bad token or when the user no longer exists."""
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    settings: Settings = request.app.state.settings
    claims = decode_token(token, settings) if scheme.lower() == "bearer" and token else None
    if claims is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        user_id = int(claims["sub"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Not authenticated") from None
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    # Defence-in-depth: JWT household_id must match DB row.
    if int(claims.get("household_id", -1)) != row["household_id"]:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return row


class FirstUserBody(BaseModel):
    username: str
    password: str
    household_name: str


class LoginBody(BaseModel):
    username: str
    password: str


class JoinBody(BaseModel):
    username: str
    password: str
    invite_code: str


router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/initialized")
def initialized(request: Request) -> dict[str, bool]:
    """Whether any user exists yet.

    The client asks this on load so a fresh install offers "create the
    household" instead of a sign-in form nobody could possibly satisfy.
    """
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        row = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
    return {"initialized": row is not None}


@router.post("/first-user")
def first_user(body: FirstUserBody, request: Request) -> dict[str, str]:
    """Register the very first user, creating their household; 409 if any
    user already exists.

    The existence check and both inserts run inside one BEGIN IMMEDIATE
    transaction: the write lock is taken before the check, so concurrent
    requests are serialized — the loser blocks, then sees the committed
    user row and gets 409.
    """
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        conn.isolation_level = None  # manual transaction control below
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None:
                raise HTTPException(
                    status_code=409,
                    detail="a household already exists - sign in instead",
                )
            result = conn.execute(
                "INSERT INTO households(name, invite_code) VALUES (?, ?)",
                (body.household_name, secrets.token_urlsafe(8)),
            )
            household_id = result.lastrowid
            result = conn.execute(
                "INSERT INTO users(household_id, username, password_hash) VALUES (?, ?, ?)",
                (household_id, body.username, hash_password(body.password)),
            )
            user_id = result.lastrowid
            conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            # A user row appeared between check and insert despite the lock;
            # map the duplicate to the same 409 contract.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(
                status_code=409,
                detail="a household already exists - sign in instead",
            ) from None
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return {"token": create_token(user_id, household_id, request.app.state.settings)}


@router.post("/login")
def login(body: LoginBody, request: Request) -> dict[str, str]:
    """Exchange a username/password pair for a JWT; 401 on any mismatch."""
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        row = conn.execute(
            "SELECT id, household_id, password_hash FROM users WHERE username = ?",
            (body.username,),
        ).fetchone()
    if row is None or not verify_password(body.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="invalid username or password")
    return {"token": create_token(row["id"], row["household_id"], request.app.state.settings)}


@router.post("/join")
def join(body: JoinBody, request: Request) -> dict[str, str]:
    """Create a new user in an existing household via a valid invite code —
    the second (and only other) registration path; there is no open sign-up.

    Deliberately NOT JWT-protected: the caller is creating an account here.
    The invite lookup, username check, and insert run inside one BEGIN
    IMMEDIATE transaction, mirroring first-user — the write lock serializes
    concurrent joins with the same username, and a row that slips between
    check and insert anyway maps from IntegrityError to the same 409.
    """
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        conn.isolation_level = None  # manual transaction control below
        conn.execute("BEGIN IMMEDIATE")
        try:
            household = conn.execute(
                "SELECT id FROM households WHERE invite_code = ?", (body.invite_code,)
            ).fetchone()
            if household is None:
                # Gate on the code first: a bad code must neither create an
                # account nor leak username availability.
                raise HTTPException(status_code=403, detail="invalid invite code")
            if (
                conn.execute(
                    "SELECT 1 FROM users WHERE username = ?", (body.username,)
                ).fetchone()
                is not None
            ):
                raise HTTPException(status_code=409, detail="username already taken")
            result = conn.execute(
                "INSERT INTO users(household_id, username, password_hash) VALUES (?, ?, ?)",
                (household["id"], body.username, hash_password(body.password)),
            )
            user_id = result.lastrowid
            conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            # A user row with this username appeared between check and insert
            # despite the lock; map the duplicate to the same 409 contract.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(
                status_code=409, detail="username already taken"
            ) from None
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return {"token": create_token(user_id, household["id"], request.app.state.settings)}


household_router = APIRouter(prefix="/household", tags=["auth"])


@household_router.get("/invite-code")
def household_invite_code(
    request: Request, user: sqlite3.Row = Depends(get_current_user)
) -> dict[str, str]:
    """Return the caller's household invite code and name (JWT required)."""
    with closing(get_conn(request.app.state.settings.data_dir)) as conn:
        row = conn.execute(
            "SELECT invite_code, name FROM households WHERE id = ?",
            (user["household_id"],),
        ).fetchone()
    if row is None:
        # Unreachable while foreign keys are enforced; fail loudly rather
        # than crash on a missing row.
        raise HTTPException(status_code=404, detail="household not found")
    return {"invite_code": row["invite_code"], "household_name": row["name"]}
