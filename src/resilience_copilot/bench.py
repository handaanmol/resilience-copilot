"""`rc bench`: measure the agent workflow on fixed questions, so optimisations are judged by numbers, not hunches.

Runs each question through the full pipeline (real Claude API) and records, per question: route, Claude calls,
uncached input / output / cache-write / cache-read tokens, estimated cost, wall time, MCP get_document calls,
documents used, cited ids and whether the reviewer approved. Results are saved as JSON in bench/results/.

    rc bench --label baseline --baseline   milestone-3 behaviour (all milestone-4 switches off)
    rc bench --label optimized             current defaults (caching, trimming, shared docs, planner v2)
    rc bench --compare bench/results/baseline.json bench/results/optimized.json

Used by: cli.py. Needs ANTHROPIC_API_KEY (except --compare).
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from .agents.llm import LLM, Features
from .agents.mcp_tools import Toolbox
from .agents.pipeline import answer
from .config import REPO_ROOT

QUESTIONS = [
    "payments slow after the provider started struggling",
    "have we ever had an outage caused by an expired certificate?",
    "what does RB-002 say about checking clients after a failover?",
]
RESULTS_DIR = REPO_ROOT / "bench" / "results"
BASELINE = Features(cache=False, trim=False, doc_cache=False, planner="v1")


async def _run_one(question: str, features: Features, toolbox: Toolbox) -> dict:
    """Answer one question and collect its metrics.

    Args:
        question: The question.
        features: Optimisation switches for this run.
        toolbox: Open MCP session (shared across questions, like a long-running service).

    Returns:
        Metrics dict for this question.
    """
    llm = LLM(features=features)
    calls_before = len(toolbox.calls)
    toolbox._doc_cache.clear()  # sharing is per question
    toolbox.doc_cache_hits = 0
    t0 = time.perf_counter()
    res = await answer(question, llm, toolbox)
    seconds = round(time.perf_counter() - t0, 1)
    tot = res.tracer.totals()
    gets = sum(1 for n, _, _ in toolbox.calls[calls_before:] if n == "get_document")
    return {"question": question, "route": res.route, "seconds": seconds, **tot,
            "get_document_mcp_calls": gets, "documents": res.documents, "cited_ids": res.cited_ids,
            "approved": res.approved, "rounds": res.rounds}


async def run_bench(label: str, features: Features) -> dict:
    """Run all QUESTIONS with one feature set and save the results.

    Args:
        label: Name of this run (file name in bench/results/).
        features: Optimisation switches.

    Returns:
        {"label", "features", "questions": [...], "totals": {...}}.
    """
    async with Toolbox() as tb:
        rows = [await _run_one(q, features, tb) for q in QUESTIONS]
    keys = ("calls", "input_tokens", "output_tokens", "cache_write", "cache_read", "cost_usd", "seconds",
            "get_document_mcp_calls")
    totals = {k: round(sum(r[k] for r in rows), 5) for k in keys}
    out = {"label": label, "features": features.__dict__, "questions": rows, "totals": totals}
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / f"{label}.json").write_text(json.dumps(out, indent=2))
    return out


def print_run(run: dict) -> None:
    """Print one run as a per-question table plus totals.

    Args:
        run: Output of run_bench (or a loaded results file).
    """
    print(f"\n{run['label']}  features={run['features']}")
    print(f"  {'route':<9}{'calls':>6}{'in':>8}{'out':>7}{'c.write':>9}{'c.read':>8}{'cost $':>9}{'sec':>7}{'docs':>6}  question")
    for r in run["questions"]:
        print(f"  {r['route']:<9}{r['calls']:>6}{r['input_tokens']:>8}{r['output_tokens']:>7}{r['cache_write']:>9}"
              f"{r['cache_read']:>8}{r['cost_usd']:>9.4f}{r['seconds']:>7}{r['get_document_mcp_calls']:>6}  "
              f"{r['question'][:48]}{'' if r['approved'] else '  (NOT approved)'}")
    t = run["totals"]
    print(f"  {'TOTAL':<9}{t['calls']:>6}{t['input_tokens']:>8}{t['output_tokens']:>7}{t['cache_write']:>9}"
          f"{t['cache_read']:>8}{t['cost_usd']:>9.4f}{t['seconds']:>7}{t['get_document_mcp_calls']:>6}")


def compare(path_a: Path, path_b: Path) -> str:
    """Compare two saved runs and return a markdown table (for README / article).

    Args:
        path_a: The "before" results file.
        path_b: The "after" results file.

    Returns:
        Markdown table with before, after and change for each total.
    """
    a, b = (json.loads(Path(p).read_text()) for p in (path_a, path_b))
    rows = [("Claude calls", "calls"), ("Uncached input tokens", "input_tokens"), ("Output tokens", "output_tokens"),
            ("Cache-read tokens", "cache_read"), ("Cost (USD)", "cost_usd"), ("Wall time (s)", "seconds"),
            ("MCP get_document calls", "get_document_mcp_calls")]
    lines = [f"| Metric (3 questions) | {a['label']} | {b['label']} | Change |", "|---|---|---|---|"]
    for name, k in rows:
        va, vb = a["totals"][k], b["totals"][k]
        change = f"{(vb - va) / va * 100:+.0f}%" if va else "n/a"
        fmt = (lambda v: f"${v:.4f}") if k == "cost_usd" else (lambda v: f"{v:g}")
        lines.append(f"| {name} | {fmt(va)} | {fmt(vb)} | {change} |")
    same = [qa["cited_ids"] == qb["cited_ids"] for qa, qb in zip(a["questions"], b["questions"])]
    lines.append(f"\nSame citations on {sum(same)}/{len(same)} questions; approved: "
                 f"{sum(q['approved'] for q in a['questions'])}/{len(same)} -> {sum(q['approved'] for q in b['questions'])}/{len(same)}.")
    return "\n".join(lines)


def main_bench(label: str, baseline: bool) -> dict:
    """Run the benchmark synchronously and print it (CLI entry).

    Args:
        label: Run name.
        baseline: True for milestone-3 behaviour (all switches off), False for current defaults.

    Returns:
        The run dict.
    """
    run = asyncio.run(run_bench(label, BASELINE if baseline else Features.from_env()))
    print_run(run)
    print(f"\nSaved: bench/results/{label}.json")
    return run
