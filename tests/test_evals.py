"""Eval harness tests: scoring math, and an end-to-end run on the golden set with the hash embedder (offline)."""

from __future__ import annotations

import os

from resilience_copilot.chunking import chunk_document
from resilience_copilot.config import get_settings
from resilience_copilot.corpus import load_corpus
from resilience_copilot.embeddings import HashEmbedder
from resilience_copilot.evals import MODES, run_eval, score
from resilience_copilot.store import Store


def test_score_math():
    """hit@3, recall@5 and reciprocal rank are computed per question."""
    s = score(["A", "B", "C", "D"], ["C", "Z"])
    assert s == {"hit@3": 1.0, "recall@5": 0.5, "rr": 1 / 3}
    assert score(["A"], ["Z"]) == {"hit@3": 0.0, "recall@5": 0.0, "rr": 0.0}


def test_eval_runs_on_golden_set(tmp_path):
    """The golden set loads and every mode gets a summary in [0, 1]."""
    os.environ.update(RC_EMBEDDER="hash", RC_QDRANT_PATH=str(tmp_path / "q"))
    try:
        s = get_settings()
        st = Store(s, HashEmbedder())
        st.recreate()
        st.upsert([c for d in load_corpus(s.corpus_dir) for c in chunk_document(d)])
        st.close()
        out = run_eval("test", save=False)
        assert set(out["summary"]) == set(MODES)
        assert all(0 <= v <= 1 for m in out["summary"].values() for v in m.values())
        assert out["summary"]["sparse"]["hit@3"] >= 0.5  # keyword search alone should find most golden docs
    finally:
        for k in ("RC_EMBEDDER", "RC_QDRANT_PATH"):
            os.environ.pop(k, None)
