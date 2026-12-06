"""Dense embedders: turn text into a vector of numbers that captures its meaning.

- FastEmbedEmbedder: BAAI/bge-small-en-v1.5 via ONNX on CPU (384 dims, ~67 MB download once, cached in
  .data/models). Runs fully on a laptop; the Claude API stays the only external call.
- HashEmbedder: deterministic feature hashing. No download, no model. Used by tests/CI. Quality is far
  lower; it exists so the pipeline is testable offline, not to be good.

Input:  strings (chunk embed_text at ingest, the user's question at query time).
Output: lists of floats, all the same length (`dim`).
Used by: store.py.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

_WORD = re.compile(r"[a-z0-9]+")


class EmbedderError(RuntimeError):
    """Raised when the embedding model can't be loaded (e.g. no network); message says what to do."""
    pass


class Embedder(Protocol):
    """Interface every embedder implements (structural typing: no inheritance needed).

    Attributes:
        name: Label for logs and errors, e.g. "fastembed:BAAI/bge-small-en-v1.5".
    """
    name: str

    @property
    def dim(self) -> int:
        """Number of dimensions in each vector (384 for bge-small)."""
        ...

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed many texts at ingest time.

        Args:
            texts: Chunk texts (with context headers).

        Returns:
            One vector per text, in the same order.
        """
        ...

    def embed_query(self, text: str) -> list[float]:
        """Embed one search question.

        Args:
            text: The question.

        Returns:
            One vector, comparable with document vectors.
        """
        ...


class FastEmbedEmbedder:
    """Real embedder: a small local model (bge-small by default) via the fastembed library."""
    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", cache_dir: str | None = None):
        """Load (and on first use, download) the model.

        Args:
            model_name: Any fastembed text model; default "BAAI/bge-small-en-v1.5".
            cache_dir: Where to keep the model files; None uses fastembed's temp folder.

        Raises:
            EmbedderError: If the model can't be downloaded or loaded.
        """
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
        """Vector size, measured once by embedding a probe string.

        Returns:
            Number of dimensions (384 for bge-small).
        """
        if self._dim is None:
            self._dim = len(self.embed_query("dimension probe"))
        return self._dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed chunk texts in batches of 32.

        Args:
            texts: Texts to embed.

        Returns:
            One list of floats per text.
        """
        return [v.tolist() for v in self._model.embed(texts, batch_size=32)]

    def embed_query(self, text: str) -> list[float]:
        # query_embed adds the instruction prefix bge models expect for queries
        """Embed a question with the query instruction prefix bge models expect.

        Args:
            text: The question.

        Returns:
            The query vector.
        """
        return next(iter(self._model.query_embed(text))).tolist()


class HashEmbedder:
    """Offline stand-in embedder: hashes words and word pairs into a fixed-size vector. Tests/CI only."""
    name = "hash:384"

    def __init__(self, dim: int = 384):
        """Args:
            dim: Vector size (default 384, matching bge-small so collections stay compatible in tests).
        """
        self._dim = dim

    @property
    def dim(self) -> int:
        """Vector size given at construction."""
        return self._dim

    def _vec(self, text: str) -> list[float]:
        """Hash a text into a unit-length vector.

        Each word and adjacent word pair adds +1 or -1 to one of `dim` buckets; the result is L2-normalised.

        Args:
            text: Any text.

        Returns:
            A vector of `dim` floats.
        """
        words = _WORD.findall(text.lower())
        feats = words + [f"{a}_{b}" for a, b in zip(words, words[1:])]
        v = [0.0] * self._dim
        for f in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            v[h % self._dim] += 1.0 if (h >> 63) & 1 else -1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed texts with feature hashing.

        Args:
            texts: Texts to embed.

        Returns:
            One vector per text.
        """
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        """Embed a question (same method as documents; no prefix).

        Args:
            text: The question.

        Returns:
            The query vector.
        """
        return self._vec(text)


def get_embedder(kind: str, model_name: str, cache_dir: str | None = None) -> Embedder:
    """Create the embedder named by RC_EMBEDDER.

    Args:
        kind: "fastembed" or "hash".
        model_name: fastembed model name (ignored for "hash").
        cache_dir: Model download folder (ignored for "hash").

    Returns:
        An object implementing Embedder.

    Raises:
        ValueError: If `kind` is unknown.
        EmbedderError: If the fastembed model can't be loaded.
    """
    if kind == "hash":
        return HashEmbedder()
    if kind == "fastembed":
        return FastEmbedEmbedder(model_name, cache_dir)
    raise ValueError(f"Unknown RC_EMBEDDER '{kind}'. Use 'fastembed' or 'hash'.")
