# CLAUDE.md: Resilience Copilot

Context for Claude Code (and humans) working in this repo. Goals, components and decision log: @docs/BRIEF.md

## What this is
A local agentic AI pilot: a vector DB, a local MCP server and a multi-agent workflow that answers
on-call questions ("have we seen this before, and what do I do now?") from runbooks and postmortems.

## Hard rules
- Only the synthetic "Acme Pay" corpus or public data. No proprietary code, data, names or internal details.
- Do not copy real public postmortems into the repo (copyright).
- Never commit personal context: `CLAUDE.local.md` and `private/` are git-ignored on purpose.
- Runs fully on a laptop (macOS and Windows). Only external call: the Claude API. Embeddings are local.
- Every milestone ends with something runnable and passing tests.
- Check current versions before writing code that depends on them (Claude model IDs, MCP SDK).

## Stack (decided)
- Python 3.13 (pinned: `onnxruntime` has no 3.15 wheels), `uv` for everything.
- Qdrant: embedded mode by default (`.data/qdrant`, one process at a time); Docker server via `RC_QDRANT_URL`.
- Embeddings: fastembed `BAAI/bge-small-en-v1.5` (384d, cached in `.data/models`); `RC_EMBEDDER=hash` for offline tests.
- Hybrid search: dense + BM25 sparse (`sparse.py`, Qdrant `Modifier.IDF`), fused with RRF.
- Claude: Anthropic Python SDK `anthropic>=2.17`. Models: `claude-haiku-5-5` (routing/retrieval), `claude-sonnet-5-5` (analysis/writing/review), `claude-opus-5-5` only if needed.
- MCP: Python SDK **2.x** (`mcp>=2.3,<3`). v2 names: `from mcp.server.mcpserver import MCPServer, Context` (not FastMCP),
  inject `ctx: Context` (no `get_context()`), snake_case result fields (`is_error`, `structured_content`),
  `ToolError` = tool failure the model sees; `MCPError` = protocol-level JSON-RPC error. Most online examples are v1.

## Commands
```
uv sync                         # install (uv picks Python 3.13 from .python-version)
uv run rc doctor                # check setup
uv run rc ingest --recreate     # build the index
uv run rc search "..." / rc compare "..." / rc chunks INC-2026-021
uv run pytest                   # offline tests (hash embedder, temp Qdrant)
```

## Layout
- `data/corpus/{runbooks,postmortems}/*.md`: synthetic docs, YAML frontmatter (`id`, `type`, `title`, `services`, `severity`, `tags`)
- `src/resilience_copilot/`: `corpus`, `chunking`, `embeddings`, `sparse`, `store`, `cli` (+ `mcp_server`, `agents`, `evals` to come)
- `docs/BRIEF.md`: goals and decision log

## Milestones
1. ✅ Retrieval: corpus, heading-aware chunking, local embeddings, Qdrant hybrid search, `rc` CLI
2. ⏳ MCP server: `search_runbooks`, `get_incident`, `add_note`; typed schemas, structured errors; MCP Inspector; `.mcp.json`
3. Multi-agent: router + orchestrator-workers (retriever, analyst, writer) + reviewer (evaluator-optimizer)
4. Reliability: JSON-schema output, prompt caching, context management, retries/timeouts, chaos tests
5. Evals: golden questions, scored before/after a prompt change
6. Claude Code config: CLAUDE.md, a subagent, a hook, `.mcp.json`
7. Repo polish: README diagram, demo GIF, skill-mapping table

## Conventions
- Errors are part of the interface: raise `StoreError`/`EmbedderError`/`CorpusError` with one actionable sentence; the CLI prints it, no traceback.
- Keep tests offline (`RC_EMBEDDER=hash`, temp `RC_QDRANT_PATH`). Add a test for each new failure mode.
- Cross-platform: use `pathlib`, no shell-specific scripts without a PowerShell equivalent in the README.
