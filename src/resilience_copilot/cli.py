"""`rc` command line.

  rc doctor                       check Python, model, Qdrant and the collection
  rc ingest [--recreate]          load corpus -> chunk -> embed -> Qdrant
  rc search "query" [-k 5] [--mode hybrid|dense|sparse] [--type runbook|postmortem] [--service NAME]
  rc compare "query"              same query in dense, sparse and hybrid, side by side
  rc chunks [DOC_ID]              show how documents were chunked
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
from .store import Store, StoreError


def _step(msg: str) -> None:
    print(f"-> {msg}", flush=True)


def cmd_ingest(args) -> int:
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
    for i, h in enumerate(hits, 1):
        print(f"{i}. [{h.score:.3f}] {h.doc_id} ({h.doc_type}) - {h.title}")
        print(f"   section: {h.section} | services: {', '.join(h.services)}")
        snippet = " ".join(h.text.split())[:240]
        print(textwrap.indent(textwrap.fill(snippet, width - 6), "   > "))


def cmd_search(args) -> int:
    store = Store(get_settings())
    hits = store.search(args.query, k=args.k, mode=args.mode, doc_type=args.type, service=args.service)
    if not hits:
        print("No results.")
    _print_hits(hits)
    store.close()
    return 0


def cmd_compare(args) -> int:
    store = Store(get_settings())
    print(f'Query: "{args.query}"\n')
    for mode in ("dense", "sparse", "hybrid"):
        hits = store.search(args.query, k=args.k, mode=mode)
        ranked = ", ".join(f"{h.doc_id}/{h.section}" for h in hits)
        print(f"{mode:>7}: {ranked}")
    store.close()
    return 0


def cmd_chunks(args) -> int:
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


def cmd_doctor(args) -> int:
    s = get_settings()
    ok = True

    def check(name: str, fn) -> None:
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

    pk = sub.add_parser("chunks", help="show how documents are chunked")
    pk.add_argument("doc_id", nargs="?")
    pk.set_defaults(fn=cmd_chunks)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (StoreError, EmbedderError, CorpusError) as e:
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
