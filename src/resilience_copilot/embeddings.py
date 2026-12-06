"""Dense embedders.

- FastEmbedEmbedder: BAAI/bge-small-en-v1.5 via ONNX on CPU (384 dims, ~130 MB download once).
  Runs fully on a laptop; the Claude API stays the only external call.
- HashEmbedder: deterministic feature hashing. No download, no model. Used by tests/CI
  and as a fallback when the model cannot be fetched. Quality is far lower; it exists so
  the pipeline is testable offline, not to be good.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

_WORD = re.compile(r"[a-z0-9]+")


class EmbedderError(RuntimeError):
    pass


class Embedder(Protocol):
    name: str

    @property
    def dim(self) -> int: ...

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class FastEmbedEmbedder:
    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", cache_dir: str | None = None):
        from fastembed import TextEmbedding  # imported lazily: heavy

        self.name = f"fastembed:{model_name}"
        try:
            self._model = TextEmbedding(model_name, cache_dir=cache_dir)
        except Exception as e:  # network blocked, proxy, disk full...
            raise EmbedderError(
                f"Could not load embedding model '{model_name}' ({e}). Check your network, "
                "or run offline with RC_EMBEDDER=hash (lower quality, fine for tests)."
            ) from e
        self._dim: int | None = None

    @property
    def dim(self) -> int:
        if self._dim is None:
            self._dim = len(self.embed_query("dimension probe"))
        return self._dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self._model.embed(texts, batch_size=32)]

    def embed_query(self, text: str) -> list[float]:
        # query_embed adds the instruction prefix bge models expect for queries
        return next(iter(self._model.query_embed(text))).tolist()


class HashEmbedder:
    name = "hash:384"

    def __init__(self, dim: int = 384):
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    def _vec(self, text: str) -> list[float]:
        words = _WORD.findall(text.lower())
        feats = words + [f"{a}_{b}" for a, b in zip(words, words[1:])]
        v = [0.0] * self._dim
        for f in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            v[h % self._dim] += 1.0 if (h >> 63) & 1 else -1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


def get_embedder(kind: str, model_name: str, cache_dir: str | None = None) -> Embedder:
    if kind == "hash":
        return HashEmbedder()
    if kind == "fastembed":
        return FastEmbedEmbedder(model_name, cache_dir)
    raise ValueError(f"Unknown RC_EMBEDDER '{kind}'. Use 'fastembed' or 'hash'.")
