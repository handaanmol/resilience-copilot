"""BM25 sparse vectors, computed in plain Python.

Qdrant stores the term-frequency part; the collection is created with `Modifier.IDF`,
so Qdrant applies inverse document frequency at query time from its own statistics.
Together that is BM25, with no extra model to download.

Why keep keyword search next to embeddings (article note): on-call questions are full
of exact tokens: `x509`, `INC-2026-021`, `CrashLoopBackOff`, `payments-api`. Dense models
blur these; BM25 nails them. Hybrid gets both.
"""

from __future__ import annotations

import re
import zlib
from collections import Counter

# Keep compound tokens like "payments-api", "inc-2026-021", "x509" and also their parts.
_TOKEN = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*")
_STOP = frozenset(
    "a an and are as at be by for from has have if in into is it its of on or that the this "
    "to was were will with we our you your not no do does did can when what how why which".split()
)

K1 = 1.2
B = 0.75


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for tok in _TOKEN.findall(text.lower()):
        parts = re.split(r"[-_.]", tok)
        candidates = [tok] + (parts if len(parts) > 1 else [])
        out.extend(t for t in candidates if len(t) > 1 and t not in _STOP)
    return out


def term_index(token: str) -> int:
    # Stable 31-bit hash. Collisions are possible but negligible for a corpus this size.
    return zlib.crc32(token.encode()) & 0x7FFFFFFF


def _to_sparse(weights: dict[int, float]) -> tuple[list[int], list[float]]:
    items = sorted(weights.items())
    return [i for i, _ in items], [w for _, w in items]


def doc_vector(text: str, avg_len: float) -> tuple[list[int], list[float]]:
    toks = tokenize(text)
    tf = Counter(toks)
    length = len(toks) or 1
    weights: dict[int, float] = {}
    for tok, f in tf.items():
        w = f * (K1 + 1) / (f + K1 * (1 - B + B * length / max(avg_len, 1.0)))
        idx = term_index(tok)
        weights[idx] = weights.get(idx, 0.0) + w
    return _to_sparse(weights)


def query_vector(text: str) -> tuple[list[int], list[float]]:
    return _to_sparse({term_index(t): 1.0 for t in set(tokenize(text))})


def average_length(texts: list[str]) -> float:
    lengths = [len(tokenize(t)) for t in texts]
    return sum(lengths) / len(lengths) if lengths else 1.0
