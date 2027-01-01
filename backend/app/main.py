import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import household_router
from app.auth import router as auth_router
from app.chat import router as chat_router
from app.config import Settings
from app.conversations import router as conversations_router
from app.db import get_conn, init_db
from app.profile import router as profile_router
from app.recipes import router as recipes_router

logging.getLogger("app").addHandler(logging.StreamHandler())
logging.getLogger("app").setLevel(logging.INFO)


class SpaStaticFiles(StaticFiles):
    """Static files with the single-page-app fallback.

    A plain ``StaticFiles`` mount answers 404 for any unknown path, which
    breaks a browser refresh on a deep link. Starlette raises rather than
    returning for that case, so both shapes are handled: unknown paths get
    index.html and the client router takes over.
    """

    async def get_response(self, path: str, scope):
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 404:
                return await super().get_response("index.html", scope)
            raise
        if response.status_code == 404:
            return await super().get_response("index.html", scope)
        return response


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app, reading settings from the current environment.

    Uvicorn is started in factory mode (``app.main:create_app --factory``) so
    importing this module never requires a configured environment.
    """
    if settings is None:
        settings = Settings()
    if not settings.jwt_secret.strip():
        # An empty secret signs every token with the same nothing.
        raise RuntimeError("RUMMAGE_JWT_SECRET is not set")
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    conn = get_conn(settings.data_dir)
    try:
        init_db(conn)
    finally:
        conn.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield

    app = FastAPI(title="Rummage", lifespan=lifespan)
    app.state.settings = settings
    app.include_router(auth_router)
    app.include_router(household_router)
    app.include_router(chat_router)
    app.include_router(conversations_router)
    app.include_router(recipes_router)
    app.include_router(profile_router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/config")
    def public_config() -> dict[str, str]:
        """What this instance can actually do.

        The client uses this to say "no search engine" *before* a turn, rather
        than letting a silently invented recipe look like a searched one.
        Nothing secret goes here.
        """
        engine = (
            "searxng"
            if settings.searxng_url
            else "morphic"
            if settings.morphic_url
            else "none"
        )
        return {"search": engine, "model": settings.llm_model}

    # Mounted last: the API routes above win, everything else is the PWA.
    web_dist = settings.web_dist_dir
    if web_dist and (dist := Path(web_dist)).is_dir():
        app.mount("/", SpaStaticFiles(directory=dist, html=True), name="web")
    else:

        @app.get("/", include_in_schema=False)
        def no_client() -> dict[str, str]:
            return {
                "status": "ok",
                "detail": "web client not built; API is at /docs",
            }

    return app
