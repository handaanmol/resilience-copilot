"""Retrieval tests (offline): hash embedder + embedded Qdrant in a temp folder. No network needed.

Covers corpus loading, chunking rules, keyword/hybrid search quality on known cases, filters and the
error paths (empty query, stop-word-only query).
"""

from __future__ import annotations

import pytest

from resilience_copilot.chunking import chunk_document, estimate_tokens, split_sections
from resilience_copilot.config import get_settings
from resilience_copilot.corpus import load_corpus
from resilience_copilot.embeddings import HashEmbedder
from resilience_copilot.store import Store, StoreError


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    """Module fixture: ingest the corpus into a fresh temp Qdrant with the hash embedder.

    Yields:
        An open Store, closed after the module's tests.
    """
    import os

    os.environ["RC_QDRANT_PATH"] = str(tmp_path_factory.mktemp("qdrant"))
    os.environ.pop("RC_QDRANT_URL", None)
    s = get_settings()
    st = Store(s, HashEmbedder())
    chunks = [c for d in load_corpus(s.corpus_dir) for c in chunk_document(d)]
    st.recreate()
    st.upsert(chunks)
    yield st
    st.close()


def test_corpus_loads_both_types():
    """All 12 documents load, with both runbooks and postmortems."""
    docs = load_corpus(get_settings().corpus_dir)
    assert {d.type for d in docs} == {"runbook", "postmortem"}
    assert len(docs) == 12


def test_sections_drop_disclaimer_and_split_on_headings():
    """Sections follow ## headings and the synthetic-data disclaimer is removed."""
    docs = {d.id: d for d in load_corpus(get_settings().corpus_dir)}
    titles = [t for t, _ in split_sections(docs["INC-2026-021"].body)]
    assert titles[:3] == ["Summary", "Impact", "Timeline"]
    assert all("Synthetic postmortem" not in txt for _, txt in split_sections(docs["INC-2026-021"].body))


def test_chunks_respect_size_and_carry_header():
    """Chunks stay near the size limit and every embed_text starts with its context header."""
    for d in load_corpus(get_settings().corpus_dir):
        for c in chunk_document(d, max_tokens=120, overlap_tokens=20):
            assert estimate_tokens(c.text) <= 160  # small slack for one oversized paragraph
            assert c.embed_text.startswith(f"{d.type.title()} {d.id}")


def test_keyword_search_finds_exact_identifier(store):
    """Sparse search ranks the cert-expiry docs first for an exact `x509` error string."""
    hits = store.search("x509 certificate has expired", k=3, mode="sparse")
    assert hits[0].doc_id in {"INC-2026-014", "RB-003"}


def test_hybrid_finds_retry_storm(store):
    """Hybrid search finds the retry-storm postmortem from a paraphrased description."""
    ids = [h.doc_id for h in store.search("retries multiplied across layers and overloaded the processor", k=3)]
    assert "INC-2026-021" in ids


def test_filter_by_type(store):
    """doc_type filter returns only runbooks."""
    hits = store.search("database failover", k=5, doc_type="runbook")
    assert hits and all(h.doc_type == "runbook" for h in hits)


def test_empty_query_is_a_clear_error(store):
    """An empty query raises StoreError instead of reaching Qdrant."""
    with pytest.raises(StoreError):
        store.search("   ")


def test_stopword_only_query_falls_back_to_dense(store):
    """A query of only stop words still returns dense results instead of failing."""
    assert store.search("what is the", k=2)  # no crash, dense still answers
