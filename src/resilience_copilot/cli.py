"""The `rc` command line: build the index, search it, and inspect how retrieval works.

Commands:
    rc doctor                     check Python, corpus, Qdrant, embedder and collection
    rc ingest [--recreate]        load corpus -> chunk -> embed -> Qdrant
    rc search "q" [-k 5] [--mode hybrid|dense|sparse] [--type runbook|postmortem] [--service NAME]
    rc compare "q"                dense, sparse and hybrid rankings side by side
    rc ask "q" [--trace]          answer with the Claude agents (needs ANTHROPIC_API_KEY)
    rc ask --resume RUN_ID        resume a failed/timed-out run from its checkpoints
    rc runs                       list recent runs (audit logs in .data/runs/)
    rc bench [--label L] [--baseline] | --compare A.json B.json   measure agents before/after optimisations
    rc eval [--label L]           retrieval quality on evals/golden.json (hit@3, recall@5, MRR), offline
    rc trace "q"                  every retrieval step for one question, explained (docs/user-journey.md)
    rc chunks [DOC_ID]            how documents were chunked

Errors from the store, embedder or corpus are printed as one line (exit code 2), never as a traceback.
Entry point: `rc = "resilience_copilot.cli:main"` in pyproject.toml.
"""

from __future__ import annotations

import argparse
import platform
import sys
import textwrap
import time

from .chunking import chunk_document, estimate_tokens
from .config import get_settings
from .corpus import CorpusError, load_corpus
from .embeddings import EmbedderError
from .agents.llm import AgentError
from .store import Store, StoreError


def _step(msg: str) -> None:
    """Print one progress line ("-> ...") and flush, so slow steps show immediately.

    Args:
        msg: Text to print.
    """
    print(f"-> {msg}", flush=True)


def cmd_ingest(args) -> int:
    """`rc ingest`: load the corpus, chunk it, embed it and write it to Qdrant.

    Args:
        args: Parsed CLI args; uses `args.recreate` (drop and rebuild the collection).

    Returns:
        Exit code 0 on success.
    """
    s = get_settings()
    t0 = time.perf_counter()
    _step(f"Loading corpus from {s.corpus_dir}")
    docs = load_corpus(s.corpus_dir)
    chunks = [c for d in docs for c in chunk_document(d, s.chunk_tokens, s.chunk_overlap)]
    _step(f"{len(docs)} documents -> {len(chunks)} chunks")
    store = Store(s)
    _step(f"Loading embedder '{s.embedder}' (first run downloads the model to {s.model_cache})")
    _ = store.embedder.dim
    if args.recreate or not store.collection_exists():
        _step(f"Creating collection '{s.collection}'")
        store.recreate()
    _step("Embedding and upserting")
    n = store.upsert(chunks)
    print(f"Done: {n} chunks in {time.perf_counter() - t0:.1f}s")
    print(f"  embedder: {store.embedder.name} ({store.embedder.dim} dims)")
    print(f"  qdrant:   {s.qdrant_url or s.qdrant_path} / collection '{s.collection}' ({store.count()} points)")
    store.close()
    return 0


def _print_hits(hits, width=100) -> None:
    """Print search hits as numbered blocks with score, doc id, section, services and a snippet.

    Args:
        hits: Hits from Store.search.
        width: Line width for wrapping snippets.
    """
    for i, h in enumerate(hits, 1):
        print(f"{i}. [{h.score:.3f}] {h.doc_id} ({h.doc_type}) - {h.title}")
        print(f"   section: {h.section} | services: {', '.join(h.services)}")
        snippet = " ".join(h.text.split())[:240]
        print(textwrap.indent(textwrap.fill(snippet, width - 6), "   > "))


def cmd_search(args) -> int:
    """`rc search`: run one search and print the hits.

    Args:
        args: Parsed CLI args: query, k, mode, type, service.

    Returns:
        Exit code 0.
    """
    store = Store(get_settings())
    hits = store.search(args.query, k=args.k, mode=args.mode, doc_type=args.type, service=args.service)
    if not hits:
        print("No results.")
    _print_hits(hits)
    store.close()
    return 0


def cmd_compare(args) -> int:
    """`rc compare`: run the same query in dense, sparse and hybrid mode and print one ranking per line.

    Args:
        args: Parsed CLI args: query, k.

    Returns:
        Exit code 0.
    """
    store = Store(get_settings())
    print(f'Query: "{args.query}"\n')
    for mode in ("dense", "sparse", "hybrid"):
        hits = store.search(args.query, k=args.k, mode=mode)
        ranked = ", ".join(f"{h.doc_id}/{h.section}" for h in hits)
        print(f"{mode:>7}: {ranked}")
    store.close()
    return 0


def cmd_chunks(args) -> int:
    """`rc chunks`: show chunk counts and sizes per document; with a DOC_ID, also print chunk #0's embed_text.

    Args:
        args: Parsed CLI args: optional doc_id.

    Returns:
        Exit code 0.
    """
    s = get_settings()
    for d in load_corpus(s.corpus_dir):
        if args.doc_id and d.id != args.doc_id:
            continue
        chunks = chunk_document(d, s.chunk_tokens, s.chunk_overlap)
        print(f"{d.id} ({d.type}): {len(chunks)} chunks")
        for c in chunks:
            print(f"  #{c.chunk_index:<2} ~{estimate_tokens(c.embed_text):>3} tok  {c.section}")
        if args.doc_id and chunks:
            print("\n--- embed_text of chunk #0 ---\n" + chunks[0].embed_text)
    return 0


def _bar(title: str) -> None:
    """Print a section banner for `rc trace` output.

    Args:
        title: Banner text.
    """
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def cmd_trace(args) -> int:
    """`rc trace`: explain retrieval for one question, step by step (a learning tool).

    Prints: keyword tokens, the meaning vector, dense ranking, sparse ranking, the fused ranking with each
    chunk's position in both lists, and the inside of the winning chunk (embedded text, recomputed cosine,
    shared keywords). See docs/user-journey.md for an annotated example.

    Args:
        args: Parsed CLI args: query, k.

    Returns:
        Exit code 0.
    """
    from qdrant_client import models

    from . import sparse
    from .store import DENSE, SPARSE

    s = get_settings()
    store = Store(s)
    q = args.query
    k = args.k

    _bar("STEP 1  The question")
    print(f'"{q}"')

    _bar("STEP 2  Question -> keyword tokens (sparse / BM25), see sparse.py")
    toks = sorted(set(sparse.tokenize(q)))
    print(f"tokens after lowercasing + dropping stop words: {toks}")
    idx, _ = sparse.query_vector(q)
    print(f"each token becomes a number (hash) Qdrant can index: {dict(zip(toks, [sparse.term_index(t) for t in toks]))}")

    _bar("STEP 3  Question -> meaning vector (dense), see embeddings.py")
    qv = store.embedder.embed_query(q)
    print(f"model: {store.embedder.name}")
    print(f"vector: {len(qv)} numbers, first 6 = {[round(x, 3) for x in qv[:6]]} ...")

    name = s.collection
    store._check_ready()

    def run(using, query):
        """Run a single-vector Qdrant query.

        Args:
            using: Named vector, "dense" or "bm25".
            query: The query vector (list of floats or SparseVector).

        Returns:
            Scored points with payload.
        """
        return store.client.query_points(name, query=query, using=using, limit=k, with_payload=True).points

    dense_pts = run(DENSE, qv)
    sparse_pts = run(SPARSE, models.SparseVector(indices=idx, values=[1.0] * len(idx))) if idx else []
    fused = store.search(q, k=k, mode="hybrid")

    def label(p):
        """Format a point as "DOC_ID/Section" for display.

        Args:
            p: A scored Qdrant point.

        Returns:
            The label string.
        """
        return f"{p.payload['doc_id']}/{p.payload['section']}"

    _bar(f"STEP 4  Dense search: closest meaning (cosine similarity, 1.0 = identical)")
    for i, p in enumerate(dense_pts, 1):
        print(f"  {i}. {p.score:.3f}  {label(p)}")

    _bar("STEP 5  Sparse search: shared keywords (BM25 score, higher = more/rarer matches)")
    if not sparse_pts:
        print("  (no keywords left after stop words: sparse search skipped)")
    for i, p in enumerate(sparse_pts, 1):
        print(f"  {i}. {p.score:.3f}  {label(p)}")

    _bar("STEP 6  Hybrid: Reciprocal Rank Fusion merges the two RANKINGS (not the scores)")
    d_rank = {label(p): i for i, p in enumerate(dense_pts, 1)}
    s_rank = {label(p): i for i, p in enumerate(sparse_pts, 1)}
    print("  A chunk ranked high in BOTH lists wins. Scores below are Qdrant's fused scores.")
    for i, h in enumerate(fused, 1):
        lab = f"{h.doc_id}/{h.section}"
        print(f"  {i}. {h.score:.3f}  {lab:<55} dense #{d_rank.get(lab, '-')}  sparse #{s_rank.get(lab, '-')}")

    if not fused:
        return 0
    top = fused[0]
    _bar(f"STEP 7  Look inside the winning chunk: {top.doc_id} / {top.section}")
    pt = store.client.scroll(
        name,
        scroll_filter=models.Filter(must=[
            models.FieldCondition(key="doc_id", match=models.MatchValue(value=top.doc_id)),
            models.FieldCondition(key="section", match=models.MatchValue(value=top.section)),
        ]),
        limit=1, with_payload=True, with_vectors=True,
    )[0][0]
    pl = pt.payload
    print(f"source file : data/corpus/.../{pl['source_path']}")
    print(f"stored with : services={pl['services']} severity={pl['severity']} chunk #{pl['chunk_index']}")
    from .chunking import contextual_header  # noqa
    print("\nText that was EMBEDDED at ingest (header + section):")
    header = f"{pl['doc_type'].title()} {pl['doc_id']}: {pl['title']}\nServices: {', '.join(pl['services'])}\nSection: {pl['section']}"
    print("  | " + "\n  | ".join((header + "\n\n" + pl["text"]).splitlines()[:14]))
    dv = pt.vector[DENSE]
    print(f"\nIts dense vector: {len(dv)} numbers, first 6 = {[round(x, 3) for x in dv[:6]]} ...")
    cos = sum(a * b for a, b in zip(dv, qv))
    print(f"Cosine(question, chunk) = {cos:.3f}  <- that is the dense score from step 4")
    sv = pt.vector[SPARSE]
    weights = dict(zip(sv.indices, sv.values))
    chunk_toks = set(sparse.tokenize(header + "\n\n" + pl["text"]))
    shared = [(t, weights.get(sparse.term_index(t), 0.0)) for t in toks if t in chunk_toks]
    print(f"Keywords shared with the question (with this chunk's BM25 term weight): "
          f"{[(t, round(w, 2)) for t, w in shared] or 'none'}")

    _bar("STEP 8  What happens next (milestones 2-3)")
    print("  These top chunks become the tool result of `search_knowledge_base` (MCP server),")
    print("  and the agent reads them to write an answer that cites doc ids.")
    store.close()
    return 0


def cmd_ask(args) -> int:
    """`rc ask`: answer a question with the multi-agent workflow (needs ANTHROPIC_API_KEY).

    Every run gets a folder in .data/runs/<run_id>/ with checkpoints and an audit log (trace.json).

    Args:
        args: Parsed CLI args: question (or --resume RUN_ID), trace (print agents, tool calls, tokens, cost).

    Returns:
        Exit code 0, or 2 if the API key or question is missing.
    """
    import asyncio
    import os

    from .agents.pipeline import answer

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("error: ANTHROPIC_API_KEY is not set. See docs/SETUP.md (section 'Claude API key').", file=sys.stderr)
        return 2
    if not args.question and not args.resume:
        print("error: give a question, or --resume RUN_ID (see `rc runs`).", file=sys.stderr)
        return 2
    t0 = time.perf_counter()
    res = asyncio.run(answer(args.question, resume=args.resume))
    print(res.answer)
    if res.cited_ids:
        print(f"\nSources: {', '.join(res.cited_ids)}")
    tot = res.tracer.totals()
    print(f"\n[{res.route} | {res.rounds} draft(s){'' if res.approved else ' | NOT approved'}"
          f"{' | PARTIAL' if res.warnings else ''} | {tot['calls']} Claude calls | "
          f"{tot['input_tokens']}+{tot['output_tokens']} tokens (cache read {tot['cache_read']}) | "
          f"~${tot['cost_usd']:.4f} | {time.perf_counter() - t0:.1f}s]")
    print(f"[run {res.run_id}: audit log .data/runs/{res.run_id}/trace.json]")
    if args.trace:
        _bar("TRACE: events")
        for e in res.tracer.events:
            print("  " + e)
        _bar("TRACE: Claude calls")
        for c in res.tracer.calls:
            print(f"  {c.agent:<13} {c.model:<18} in {c.input_tokens:>6}  out {c.output_tokens:>5}  "
                  f"cache w {c.cache_write:>5} r {c.cache_read:>6}  {c.ms:>6} ms  ${c.cost_usd:.5f}")
    return 0


def cmd_runs(args) -> int:
    """`rc runs`: list recent runs (audit logs) with status and cost.

    Args:
        args: Parsed CLI args: limit.

    Returns:
        Exit code 0.
    """
    from .agents.runs import list_runs, runs_dir

    runs = list_runs(args.limit)
    if not runs:
        print(f"No runs yet in {runs_dir()}.")
    for r in runs:
        cost = f"${r['cost_usd']:.4f}" if r["cost_usd"] is not None else "-"
        print(f"{r['run_id']}  {r['status']:<10} {cost:>9}  {r['question'][:60]}")
    return 0


def cmd_bench(args) -> int:
    """`rc bench`: measure the agents on fixed questions, or compare two saved runs.

    Args:
        args: Parsed CLI args: label, baseline (all milestone-4 switches off), compare (two result files).

    Returns:
        Exit code 0, or 2 if the API key is missing for a live run.
    """
    import os

    from .bench import compare, main_bench

    if args.compare:
        print(compare(*args.compare))
        return 0
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("error: ANTHROPIC_API_KEY is not set. See docs/SETUP.md (section 'Claude API key').", file=sys.stderr)
        return 2
    main_bench(args.label, args.baseline)
    return 0


def cmd_eval(args) -> int:
    """`rc eval`: score dense / sparse / hybrid retrieval on the golden questions (offline, free).

    Args:
        args: Parsed CLI args: label.

    Returns:
        Exit code 0.
    """
    from .evals import print_eval, run_eval

    print_eval(run_eval(args.label))
    print(f"\nSaved: evals/results/{args.label}.json")
    return 0


def cmd_doctor(args) -> int:
    """`rc doctor`: check each part of the setup and print [ok] / [FAIL] per item, without stopping early.

    Args:
        args: Parsed CLI args (unused).

    Returns:
        0 if everything passed, 1 otherwise.
    """
    s = get_settings()
    ok = True

    def check(name: str, fn) -> None:
        """Run one check; print [ok] with its result or [FAIL] with the error, and record failures.

        Args:
            name: Label for the check.
            fn: Zero-argument callable returning a short status string; may raise.
        """
        nonlocal ok
        try:
            print(f"[ok]   {name}: {fn()}")
        except Exception as e:  # report every failure, keep going
            ok = False
            print(f"[FAIL] {name}: {e}")

    check("python", lambda: f"{platform.python_version()} on {platform.system()} {platform.machine()}"
          + ("" if (3, 12) <= sys.version_info[:2] < (3, 15) else "  (need 3.12-3.14)"))
    check("corpus", lambda: f"{len(load_corpus(s.corpus_dir))} documents in {s.corpus_dir}")
    store = Store(s)
    check("qdrant", lambda: f"{s.qdrant_url or s.qdrant_path} reachable, collections: "
          f"{[c.name for c in store.client.get_collections().collections] or 'none'}")
    check("embedder", lambda: f"{store.embedder.name}, {store.embedder.dim} dims (cache: {s.model_cache})")
    check("collection", lambda: f"'{s.collection}' has {store.count()} points")
    store.close()
    print("\nAll good." if ok else "\nFix the [FAIL] lines above, then run `uv run rc ingest --recreate`.")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch to a `cmd_*` function.

    Known errors (StoreError, EmbedderError, CorpusError, embedded-Qdrant lock) are printed as one line.

    Args:
        argv: Arguments without the program name; None means sys.argv[1:].

    Returns:
        Process exit code.
    """
    p = argparse.ArgumentParser(prog="rc", description="Resilience Copilot")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="check the local setup").set_defaults(fn=cmd_doctor)

    pi = sub.add_parser("ingest", help="chunk, embed and load the corpus into Qdrant")
    pi.add_argument("--recreate", action="store_true", help="drop and rebuild the collection")
    pi.set_defaults(fn=cmd_ingest)

    ps = sub.add_parser("search", help="search the knowledge base")
    ps.add_argument("query")
    ps.add_argument("-k", type=int, default=5)
    ps.add_argument("--mode", choices=["hybrid", "dense", "sparse"], default="hybrid")
    ps.add_argument("--type", choices=["runbook", "postmortem"])
    ps.add_argument("--service")
    ps.set_defaults(fn=cmd_search)

    pc = sub.add_parser("compare", help="compare dense / sparse / hybrid for one query")
    pc.add_argument("query")
    pc.add_argument("-k", type=int, default=3)
    pc.set_defaults(fn=cmd_compare)

    pa = sub.add_parser("ask", help="answer a question with the Claude agents (needs ANTHROPIC_API_KEY)")
    pa.add_argument("question", nargs="?")
    pa.add_argument("--trace", action="store_true", help="print agents, tool calls, tokens and cost")
    pa.add_argument("--resume", metavar="RUN_ID", help="resume a failed/timed-out run from its checkpoints")
    pa.set_defaults(fn=cmd_ask)

    pr = sub.add_parser("runs", help="list recent runs (audit logs) with status and cost")
    pr.add_argument("--limit", type=int, default=20)
    pr.set_defaults(fn=cmd_runs)

    pb = sub.add_parser("bench", help="measure cost/latency/tokens on fixed questions, or compare two runs")
    pb.add_argument("--label", default="run", help="name of this run (bench/results/<label>.json)")
    pb.add_argument("--baseline", action="store_true", help="milestone-3 behaviour: caching/trim/doc-sharing off, planner v1")
    pb.add_argument("--compare", nargs=2, metavar=("BEFORE.json", "AFTER.json"), help="print a before/after table")
    pb.set_defaults(fn=cmd_bench)

    pe = sub.add_parser("eval", help="score retrieval on the golden questions (offline, no API)")
    pe.add_argument("--label", default="retrieval")
    pe.set_defaults(fn=cmd_eval)

    pt = sub.add_parser("trace", help="show every retrieval step for one query (learning tool)")
    pt.add_argument("query")
    pt.add_argument("-k", type=int, default=5)
    pt.set_defaults(fn=cmd_trace)

    pk = sub.add_parser("chunks", help="show how documents are chunked")
    pk.add_argument("doc_id", nargs="?")
    pk.set_defaults(fn=cmd_chunks)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (StoreError, EmbedderError, CorpusError, AgentError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        if "already accessed by another instance" in str(e):  # Qdrant embedded-mode folder lock
            print("error: another `rc` process (or the MCP server) is using the embedded Qdrant folder. "
                  "Close it, or run Qdrant in Docker (see README).", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    raise SystemExit(main())
