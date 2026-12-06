"""Settings, read once from environment variables. No .env magic: explicit is easier to debug."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _path(env: str, default: Path) -> Path:
    raw = os.environ.get(env)
    return Path(raw).expanduser().resolve() if raw else default


@dataclass(frozen=True)
class Settings:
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
