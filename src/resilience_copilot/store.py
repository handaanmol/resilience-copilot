"""Qdrant vector store: one collection, two named vectors per chunk (dense + BM25 sparse).

- Ingest: `recreate()` creates the collection, `upsert()` embeds chunks and stores both vectors + payload.
- Search: `search()` runs dense, sparse or hybrid (both, fused with Reciprocal Rank Fusion) with optional
  filters on doc_type and service.
- Errors are StoreError with one actionable sentence (missing collection, dimension mismatch, empty query).

The same code runs embedded (QdrantClient(path=...), no Docker; one process at a time) or against a
server (QdrantClient(url=...), docker compose).

Input:  Chunk objects (ingest), a question string (search).
Output: Hit objects.
Used by: cli.py, mcp_server.py.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

from qdrant_client import QdrantClient, models

from . import sparse
from .chunking import Chunk
from .config import Settings
from .embeddings import Embedder, get_embedder

DENSE = "dense"
SPARSE = "bm25"
Mode = Literal["hybrid", "dense", "sparse"]
_NS = uuid.UUID("6f1c2a52-6d2b-4b8e-9a51-2f1f0f5c9a10")


class StoreError(RuntimeError):
    """Raised for user-fixable store problems; the message says exactly what to run."""
    pass


@dataclass
class Hit:
    """One search result: a chunk plus its score.

    Attributes:
        score: Cosine similarity (dense), BM25 score (sparse) or fused RRF score (hybrid). Compare only
            within one result list.
        doc_id, doc_type, title, section, text, services, severity: From the chunk payload.
    """
    score: float
    doc_id: str
    doc_type: str
    title: str
    section: str
    text: str
    services: list[str]
    severity: str | None


class Store:
    """All Qdrant access for the project. Create one per process (CLI) or per call (MCP server)."""
    def __init__(self, settings: Settings, embedder: Embedder | None = None):
        """Open the Qdrant client (server if RC_QDRANT_URL is set, else embedded folder).

        Args:
            settings: From get_settings().
            embedder: An Embedder to use; None means load lazily from settings when first needed
                (so commands that fail early never pay for loading the model).

        Raises:
            RuntimeError: From qdrant-client if the embedded folder is locked by another process.
        """
        self.s = settings
        self._embedder = embedder  # None = load lazily, only when a vector is needed
        if settings.qdrant_url:
            self.client = QdrantClient(url=settings.qdrant_url, timeout=10)
        else:
            settings.qdrant_path.mkdir(parents=True, exist_ok=True)
            self.client = QdrantClient(path=str(settings.qdrant_path))

    @property
    def embedder(self) -> Embedder:
        """The dense embedder, created on first access if none was passed in.

        Returns:
            An object implementing Embedder.
        """
        if self._embedder is None:
            self._embedder = get_embedder(self.s.embedder, self.s.dense_model, str(self.s.model_cache))
        return self._embedder

    def collection_exists(self) -> bool:
        """Whether the configured collection exists.

        Returns:
            True if it exists.
        """
        return self.client.collection_exists(self.s.collection)

    # ---------- write ----------
    def recreate(self) -> None:
        """Drop (if present) and create the collection with a `dense` (cosine) and a `bm25` (sparse, IDF) vector.

        In server mode, also creates keyword payload indexes on doc_type, services and doc_id for fast filters.
        """
        name = self.s.collection
        if self.client.collection_exists(name):
            self.client.delete_collection(name)
        self.client.create_collection(
            name,
            vectors_config={DENSE: models.VectorParams(size=self.embedder.dim, distance=models.Distance.COSINE)},
            sparse_vectors_config={SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)},
        )
        if self.s.qdrant_url:  # payload indexes only matter (and only exist) in server mode
            for field in ("doc_type", "services", "doc_id"):
                self.client.create_payload_index(name, field, models.PayloadSchemaType.KEYWORD)

    def upsert(self, chunks: list[Chunk]) -> int:
        """Embed chunks and write them to Qdrant (creating the collection if needed).

        Point ids are uuid5(doc_id#chunk_index), so re-ingesting overwrites instead of duplicating.

        Args:
            chunks: Chunks from chunking.chunk_document.

        Returns:
            Number of points written.
        """
        if not self.client.collection_exists(self.s.collection):
            self.recreate()
        avg_len = sparse.average_length([c.embed_text for c in chunks])
        dense_vecs = self.embedder.embed_documents([c.embed_text for c in chunks])
        points = []
        for c, dv in zip(chunks, dense_vecs):
            idx, vals = sparse.doc_vector(c.embed_text, avg_len)
            points.append(
                models.PointStruct(
                    id=str(uuid.uuid5(_NS, c.point_key)),  # deterministic: re-ingest overwrites, no duplicates
                    vector={DENSE: dv, SPARSE: models.SparseVector(indices=idx, values=vals)},
                    payload={
                        "doc_id": c.doc_id,
                        "doc_type": c.doc_type,
                        "title": c.title,
                        "section": c.section,
                        "chunk_index": c.chunk_index,
                        "text": c.text,
                        "services": c.services,
                        "severity": c.severity,
                        "date": c.date,
                        "tags": c.tags,
                        "source_path": c.source_path,
                    },
                )
            )
        self.client.upsert(self.s.collection, points=points, wait=True)
        return len(points)

    # ---------- read ----------
    def _check_ready(self) -> None:
        """Fail fast with a clear message unless the collection exists and matches the embedder.

        Raises:
            StoreError: If the collection is missing, or its vector size differs from the embedder's
                (built with another RC_EMBEDDER).
        """
        name = self.s.collection
        if not self.client.collection_exists(name):
            where = self.s.qdrant_url or self.s.qdrant_path
            raise StoreError(
                f"Collection '{name}' does not exist in {where}. Run `uv run rc ingest --recreate` first "
                "(or `uv run rc doctor` to see what is wrong)."
            )
        info = self.client.get_collection(name)
        size = info.config.params.vectors[DENSE].size
        if size != self.embedder.dim:
            raise StoreError(
                f"Collection was built with {size}-dim vectors but embedder '{self.embedder.name}' "
                f"makes {self.embedder.dim}. Re-run `rc ingest --recreate` with the same RC_EMBEDDER."
            )

    def count(self) -> int:
        """Number of points (chunks) in the collection.

        Returns:
            Exact count.

        Raises:
            StoreError: If the collection isn't ready.
        """
        self._check_ready()
        return self.client.count(self.s.collection, exact=True).count

    def search(
        self,
        query: str,
        k: int = 5,
        mode: Mode = "hybrid",
        doc_type: str | None = None,
        service: str | None = None,
    ) -> list[Hit]:
        """Search the knowledge base.

        Args:
            query: The question; must not be empty.
            k: Number of results to return.
            mode: "hybrid" (default), "dense" (meaning only) or "sparse" (keywords only).
                A query with only stop words falls back to dense.
            doc_type: Optional filter, "runbook" or "postmortem".
            service: Optional filter, a service name such as "payments-api".

        Returns:
            Up to k Hits, best first.

        Raises:
            StoreError: If the query is empty or the collection isn't ready.
        """
        if not query or not query.strip():
            raise StoreError("Query is empty.")
        self._check_ready()
        must = []
        if doc_type:
            must.append(models.FieldCondition(key="doc_type", match=models.MatchValue(value=doc_type)))
        if service:
            must.append(models.FieldCondition(key="services", match=models.MatchValue(value=service)))
        flt = models.Filter(must=must) if must else None

        idx, vals = sparse.query_vector(query)
        if not idx and mode != "dense":
            mode = "dense"  # query had only stop words: keyword search has nothing to match
        sparse_q = models.SparseVector(indices=idx, values=vals)

        name = self.s.collection
        if mode == "dense":
            res = self.client.query_points(
                name, query=self.embedder.embed_query(query), using=DENSE,
                query_filter=flt, limit=k, with_payload=True,
            )
        elif mode == "sparse":
            res = self.client.query_points(
                name, query=sparse_q, using=SPARSE, query_filter=flt, limit=k, with_payload=True
            )
        else:
            res = self.client.query_points(
                name,
                prefetch=[
                    models.Prefetch(query=self.embedder.embed_query(query), using=DENSE, filter=flt, limit=k * 4),
                    models.Prefetch(query=sparse_q, using=SPARSE, filter=flt, limit=k * 4),
                ],
                query=models.FusionQuery(fusion=models.Fusion.RRF),  # Reciprocal Rank Fusion
                limit=k,
                with_payload=True,
            )
        return [
            Hit(
                score=p.score,
                doc_id=p.payload["doc_id"],
                doc_type=p.payload["doc_type"],
                title=p.payload["title"],
                section=p.payload["section"],
                text=p.payload["text"],
                services=p.payload.get("services", []),
                severity=p.payload.get("severity"),
            )
            for p in res.points
        ]

    def close(self) -> None:
        """Close the Qdrant client and release the embedded-mode folder lock."""
        self.client.close()
