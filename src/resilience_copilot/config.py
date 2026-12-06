"""Settings for the whole project, read from environment variables.

Every setting has a working default, so nothing needs configuring to run locally. There is no .env
loading on purpose: explicit environment variables are easier to debug. See docs/SETUP.md for the table.

Used by: cli.py, store.py, mcp_server.py, tests.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _path(env: str, default: Path) -> Path:
    """Read a filesystem path from an environment variable, or fall back to a default.

    Args:
        env: Name of the environment variable, e.g. "RC_QDRANT_PATH".
        default: Path used when the variable is unset or empty.

    Returns:
        An absolute path (`~` expanded) if the variable is set, otherwise `default` unchanged.
    """
    raw = os.environ.get(env)
    return Path(raw).expanduser().resolve() if raw else default


@dataclass(frozen=True)
class Settings:
    """Immutable bundle of all runtime settings.

    Attributes:
        corpus_dir: Folder with the markdown documents (RC_CORPUS_DIR).
        qdrant_url: Qdrant server URL (RC_QDRANT_URL); None means embedded mode.
        qdrant_path: Folder for embedded Qdrant data (RC_QDRANT_PATH).
        collection: Qdrant collection name (RC_COLLECTION).
        embedder: "fastembed" (real model) or "hash" (offline tests) (RC_EMBEDDER).
        dense_model: fastembed model name (RC_DENSE_MODEL).
        model_cache: Where the embedding model is downloaded (RC_MODEL_CACHE).
        chunk_tokens: Target maximum tokens per chunk (RC_CHUNK_TOKENS).
        chunk_overlap: Tokens carried over between split chunks (RC_CHUNK_OVERLAP).
    """
    corpus_dir: Path
    qdrant_url: str | None  # set to use a Qdrant server (docker compose); unset = embedded mode
    qdrant_path: Path  # on-disk location for embedded mode
    collection: str
    embedder: str  # "fastembed" (default, real model) or "hash" (offline, tests/CI)
    dense_model: str
    model_cache: Path  # where fastembed keeps the model, so it downloads once
    chunk_tokens: int
    chunk_overlap: int


def get_settings() -> Settings:
    """Build a Settings object from the current environment.

    Called fresh each time (cheap), so tests and long-running processes see environment changes.

    Returns:
        Settings with defaults applied for every unset variable.
    """
    return Settings(
        corpus_dir=_path("RC_CORPUS_DIR", REPO_ROOT / "data" / "corpus"),
        qdrant_url=os.environ.get("RC_QDRANT_URL") or None,
        qdrant_path=_path("RC_QDRANT_PATH", REPO_ROOT / ".data" / "qdrant"),
        collection=os.environ.get("RC_COLLECTION", "resilience_kb"),
        embedder=os.environ.get("RC_EMBEDDER", "fastembed"),
        dense_model=os.environ.get("RC_DENSE_MODEL", "BAAI/bge-small-en-v1.5"),
        model_cache=_path("RC_MODEL_CACHE", REPO_ROOT / ".data" / "models"),
        chunk_tokens=int(os.environ.get("RC_CHUNK_TOKENS", "350")),
        chunk_overlap=int(os.environ.get("RC_CHUNK_OVERLAP", "50")),
    )
