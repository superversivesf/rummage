"""Service settings, read from ``RUMMAGE_``-prefixed environment variables.

Every knob that a stranger running this repo might need to change lives here
and nowhere else, so the README and ``.env.example`` stay honest.
"""

from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RUMMAGE_")

    data_dir: Path = Path("/data")

    # Any OpenAI-compatible endpoint. The default is a host Ollama, which is
    # what the author runs; nothing in the code assumes it.
    llm_base_url: str = "http://host.docker.internal:11434/v1"
    llm_model: str = "qwen3:8b"
    llm_api_key: str | None = None
    llm_timeout_seconds: float = 180.0
    # Ollama's OpenAI-compatible endpoint has no context-length field; see the
    # OLLAMA_CONTEXT_LENGTH note in the README before raising prompt sizes.
    llm_max_tokens: int | None = None

    # Search. SearXNG is the real path; without it Rummage searches its own
    # library only and says so.
    searxng_url: str | None = None
    # Optional Morphic fallback, kept from cook-clone. Drives one research
    # chat and harvests its tool-search results.
    morphic_url: str | None = None

    jwt_secret: str = ""
    jwt_exp_hours: int = 720

    # The research loop's budget. Deliberately few knobs: the gate is the
    # interesting control, not the dials.
    loop_deadline_seconds: float = 90.0
    loop_target_recipes: int = 3
    loop_min_recipes: int = 2
    loop_max_pages: int = 8
    loop_max_queries: int = 5
    # Pages per turn allowed a model extraction, for sites with no JSON-LD.
    loop_max_model_pages: int = 3

    # Page fetch bounds.
    page_text_cap: int = 12000
    fetch_timeout_seconds: float = 20.0

    # Built web client. Mounted at / so browser refreshes work.
    web_dist_dir: str | None = None

    @computed_field
    @property
    def db_path(self) -> Path:
        return self.data_dir / "rummage.db"


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """Forget the cached settings so the next ``get_settings()`` re-reads env."""
    get_settings.cache_clear()


def __getattr__(name: str):
    # `from app.config import settings` resolves lazily against the cache, so
    # importing this module never reads the environment prematurely.
    if name == "settings":
        return get_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if TYPE_CHECKING:
    settings: Settings
