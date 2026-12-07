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
- Agents use the plain Anthropic SDK (`anthropic` 2.17, async) rather than the Claude Agent SDK, so each pattern is visible in code.
- Router labels: triage, lookup, history, out_of_scope. Haiku for router/retrievers; Sonnet for orchestrator/analyst/writer/reviewer.
- Typed hand-offs via forced tool calls + Pydantic validation (one self-correction retry). Milestone 4 adds `output_config` JSON schema and prompt caching.
- Reviewer = deterministic citation check first (free, can't be argued with), then a Sonnet grounding review; max 2 revisions, then flag.
- Pipeline follows `related` links of retrieved postmortems, fixing the "one document crowds out the runbook" problem found in MCP Inspector.
- MCP server serialises embedded-Qdrant access with a lock: parallel retrievers exposed that concurrent opens of the embedded folder fail (3 of 5 parallel searches failed before the fix).
- API key is never stored in the repo; users set `ANTHROPIC_API_KEY` themselves. Agent tests use a scripted fake Claude, so CI needs no key.
- `anthropic` is a core dependency (an optional extra would leave `rc ask` broken after a plain `uv sync`).
- Typed outputs switched from forced tool calls to structured outputs (`output_config.format`, JSON schema): the first live run failed with 400 "tool_choice type tool/any not supported for this model" on Sonnet 5.5 (Haiku accepted it, so the router worked and hid the problem). Schemas are sent in strict form (refs inlined, `additionalProperties: false`, length/count keywords dropped); Pydantic still enforces those limits.
- Milestone 4 optimisations are switchable (`RC_CACHE`, `RC_TRIM`, `RC_DOC_CACHE`, `RC_PLANNER`) and measured with `rc bench` (3 fixed questions, real API, JSON results in bench/results/), so the article reports measured before/after numbers.
- Prompt caching uses automatic caching (top-level `cache_control`); the minimum cacheable prompt is 512 tokens on all 5.5 models, and shorter prompts are processed uncached without error.
- Shared document fetches dedupe *in-flight* requests too: a test found two parallel retrievers both missing the cache and fetching the same document.
- Checkpoints + audit log per question (`.data/runs/<run_id>/`): each stage's typed output saved as it finishes; `rc ask --resume` skips finished stages; `trace.json` written for every run including failures.
- Overall deadline (RC_DEADLINE_S, 180 s) and MCP request timeout (RC_TOOL_TIMEOUT_S, 30 s); retrievers run with `return_exceptions` so one failure gives a partial answer; MCP server failure gives an explicit "knowledge base unavailable" answer, never a guess.
- Evals scope: offline retrieval eval (10 golden questions, hit@3/recall@5/MRR) shipped now; LLM-judged answer evals deferred. First result: dense MRR 0.95 > hybrid 0.88 on this set.
- Claude Code config: subagent `incident-triager` (read-only MCP tools), PreToolUse hook protecting postmortems, PostToolUse docstring hook, settings allowing read tools and asking before `add_note`.
