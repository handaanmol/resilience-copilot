# Project brief: Resilience Copilot

## Goal
A local agentic AI pilot that answers on-call questions ("have we seen this before, and what do I do now?")
from runbooks and incident postmortems. Each part practises a core skill for building with Claude: retrieval,
MCP servers, multi-agent patterns, structured output, prompt caching, evals and Claude Code configuration,
and is then stress-tested with chaos experiments.

## Ground rules
- Synthetic or public sample data only; no proprietary code, data or internal details.
- Do not copy real public postmortems into the repo (copyright). Write synthetic ones modelled on public failure patterns.
- Runs fully on a laptop (macOS, Windows, Linux) with `uv`; Docker optional. The only external call is the Claude API.
- Every milestone ends with something runnable and passing tests.
- Use current Claude model IDs and the current MCP Python SDK.

## Components
1. **Vector DB**: ingest runbooks and postmortems; explain chunking and embedding choices.
2. **Local MCP server** (Python): `search_runbooks`, `get_incident`, `add_note`; tight descriptions, typed input schemas, structured errors; testable with MCP Inspector; usable from Claude Code via `.mcp.json`.
3. **Multi-agent workflow**: router + orchestrator-workers (retriever, analyst, writer) + reviewer; when to use orchestrator-workers vs routing vs parallelization vs evaluator-optimizer.
4. **Reliability**: structured output (JSON schema), prompt caching, context management, retries and timeouts, chaos tests (MCP server down, empty results, bad tool input).
5. **Evals**: small golden question set, scored before and after a prompt change.
6. **Claude Code setup**: CLAUDE.md, a subagent, a hook, `.mcp.json`.
7. **Repo polish**: architecture diagram, one-command quick start, demo GIF, table mapping each part to the skill it practises.

## Decision log
- Framing: "have we seen this before, and what do I do now?". Synthetic corpus for a fictional company, Acme Pay.
- Qdrant over Chroma/pgvector: named dense + sparse vectors, server-side RRF hybrid search, payload filters, same code embedded or as a server.
- Local embeddings with fastembed `bge-small-en-v1.5`; BM25 computed in our code; hash embedder for offline tests.
- Plain Anthropic SDK + MCP client for agents, so the patterns are visible rather than hidden by a framework.
- Python pinned to 3.13 (onnxruntime has no 3.15 wheels).
- MCP tools renamed from the first draft: `search_runbooks` -> `search_knowledge_base` (it searches postmortems too; tool names drive tool choice), `get_incident` -> `get_document` (one tool for both kinds, fewer choices for the model).
- Also expose one resource (`kb://services`) and one prompt (`triage_incident`) to cover all three MCP primitives.
- Notes go to an append-only JSONL file; source documents are never edited by the agent.
- Errors: JSON tool errors with `error_code` + `hint`, so the model can recover (retry, fix input, follow a suggested id).
- Embedded Qdrant is opened per tool call (not held), so `rc ingest` can run while the server is idle.
- `mcp` moved from an optional extra to a core dependency.
