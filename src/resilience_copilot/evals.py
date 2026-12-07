"""`rc eval`: score retrieval on a golden question set, offline (no Claude API, no cost).

For each question in evals/golden.json and each search mode (dense, sparse, hybrid) we record:
    hit@3     share of questions where at least one expected document is in the top-3 documents
    recall@5  share of expected documents found in the top-5 documents (averaged over questions)
    MRR       mean reciprocal rank of the first expected document (1.0 = always first)

Results are per *document*: a search returns sections, so repeated sections of one document count once
(this is exactly the crowding effect we saw in MCP Inspector).

Use it before and after a retrieval change (stop words, chunking, weights) and keep the change only if the
numbers improve. Saved to evals/results/<label>.json.

Used by: cli.py. Tests run it with the hash embedder.
"""

from __future__ import annotations

import json
from pathlib import Path

from .config import REPO_ROOT, get_settings
from .store import Store

GOLDEN = REPO_ROOT / "evals" / "golden.json"
RESULTS_DIR = REPO_ROOT / "evals" / "results"
MODES = ("dense", "sparse", "hybrid")


def _doc_ranking(store: Store, query: str, mode: str, k_sections: int = 15) -> list[str]:
    """Search and collapse section hits into a ranked list of unique document ids.

    Args:
        store: Open store.
        query: Question.
        mode: "dense", "sparse" or "hybrid".
        k_sections: How many sections to fetch before collapsing.

    Returns:
        Document ids in order of their best section.
    """
    seen: list[str] = []
    for h in store.search(query, k=k_sections, mode=mode):
        if h.doc_id not in seen:
            seen.append(h.doc_id)
    return seen


def score(ranking: list[str], expected: list[str]) -> dict[str, float]:
    """Score one ranking against the expected documents.

    Args:
        ranking: Document ids, best first.
        expected: Documents that should be found.

    Returns:
        {"hit@3", "recall@5", "rr"} for this question.
    """
    hit3 = float(any(d in ranking[:3] for d in expected))
    recall5 = sum(d in ranking[:5] for d in expected) / len(expected)
    rr = next((1.0 / (i + 1) for i, d in enumerate(ranking) if d in expected), 0.0)
    return {"hit@3": hit3, "recall@5": recall5, "rr": rr}


def run_eval(label: str = "retrieval", golden: Path = GOLDEN, save: bool = True) -> dict:
    """Evaluate all modes on the golden set.

    Args:
        label: Name for the results file.
        golden: Path to the golden questions JSON.
        save: Write evals/results/<label>.json.

    Returns:
        {"label", "summary": {mode: {"hit@3", "recall@5", "MRR"}}, "per_question": [...]}.
    """
    questions = json.loads(Path(golden).read_text())["questions"]
    store = Store(get_settings())
    per_q, summary = [], {}
    try:
        for mode in MODES:
            scores = []
            for item in questions:
                ranking = _doc_ranking(store, item["q"], mode)
                s = score(ranking, item["expected"])
                scores.append(s)
                per_q.append({"mode": mode, "q": item["q"], "expected": item["expected"], "top5": ranking[:5], **s})
            n = len(scores)
            summary[mode] = {"hit@3": round(sum(s["hit@3"] for s in scores) / n, 3),
                             "recall@5": round(sum(s["recall@5"] for s in scores) / n, 3),
                             "MRR": round(sum(s["rr"] for s in scores) / n, 3)}
    finally:
        store.close()
    out = {"label": label, "embedder": get_settings().embedder, "summary": summary, "per_question": per_q}
    if save:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        (RESULTS_DIR / f"{label}.json").write_text(json.dumps(out, indent=2))
    return out


def print_eval(result: dict) -> None:
    """Print the summary table and the questions hybrid search missed.

    Args:
        result: Output of run_eval.
    """
    print(f"Retrieval eval '{result['label']}' ({len(result['per_question']) // len(MODES)} golden questions, "
          f"embedder: {result['embedder']})\n")
    print(f"  {'mode':<8}{'hit@3':>8}{'recall@5':>10}{'MRR':>7}")
    for mode, s in result["summary"].items():
        print(f"  {mode:<8}{s['hit@3']:>8.2f}{s['recall@5']:>10.2f}{s['MRR']:>7.2f}")
    misses = [p for p in result["per_question"] if p["mode"] == "hybrid" and p["hit@3"] == 0]
    if misses:
        print("\n  hybrid misses (no expected doc in top 3):")
        for p in misses:
            print(f"    - {p['q']}  expected {p['expected']}, got {p['top5'][:3]}")
