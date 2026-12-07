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
uv run rc search "..." / rc compare "..." / rc trace "..." / rc chunks INC-2026-021
uv run rc ask "..." --trace     # multi-agent answer (needs ANTHROPIC_API_KEY in the environment)
uv run rc ask --resume RUN_ID   # resume a failed/timed-out run from checkpoints; `rc runs` lists runs
uv run rc eval                  # retrieval eval on evals/golden.json (offline)
uv run rc bench --label X [--baseline]   # measure agents (real API); --compare A.json B.json
uv run rc-mcp                   # MCP server (stdio); normally launched by a client via .mcp.json
npx @modelcontextprotocol/inspector uv run rc-mcp   # inspect tools in a browser
uv run pytest                   # offline tests (hash embedder, temp Qdrant), 42 tests incl. agents + chaos (fake Claude), evals, docstrings
```

## Layout
- `data/corpus/{runbooks,postmortems}/*.md`: synthetic docs, YAML frontmatter (`id`, `type`, `title`, `services`, `severity`, `tags`)
- `src/resilience_copilot/`: `corpus`, `chunking`, `embeddings`, `sparse`, `store`, `cli`, `mcp_server`, `agents/` (`llm`, `mcp_tools`, `roles`, `pipeline`) (+ `evals` to come)
- `.mcp.json`: registers `rc-mcp` for Claude Code; `data/notes/notes.jsonl`: notes from `add_note`
- `docs/BRIEF.md`: goals and decision log; `docs/SETUP.md`: install guide (macOS/Windows); `docs/user-journey.md`: one question traced end to end

## Milestones
1. ✅ Retrieval: corpus, heading-aware chunking, local embeddings, Qdrant hybrid search, `rc` CLI
2. ✅ MCP server: tools `search_knowledge_base`, `get_document`, `add_note`; resource `kb://services`; prompt `triage_incident`; structured ToolErrors; `.mcp.json`
3. ✅ Multi-agent: router + orchestrator-workers (parallel retrievers, analyst, writer) + reviewer (evaluator-optimizer); `rc ask`
4. ✅ Reliability: structured output, caching, trimmed context, shared docs, deadline, MCP timeout, partial answers, checkpoints/resume, audit log, chaos tests
5. ✅ Evals: `rc eval` (retrieval, offline); LLM-judged answer evals next
6. ✅ Claude Code config: `.claude/agents/incident-triager.md`, hooks (protect postmortems, docstrings), `.claude/settings.json`, `.mcp.json`
7. ⏳ Polish: demo GIF; LLM-judged evals

## Docs to keep current (part of "done" for every milestone)
Update all of these in the same change as the code, never later:
- `README.md`: components, commands table, roadmap status, layout.
- `CLAUDE.md`: stack, commands, layout, milestone status.
- `docs/user-journey.md`: extend the journey with the new layer (e.g. MCP tool call, agent answer), using real output.
- `docs/SETUP.md`: new prerequisites, commands and troubleshooting, for both macOS and Windows.
- `docs/code-walkthrough.md`: the step-by-step code tour (files, functions, flow) whenever code paths change.
- `docs/BRIEF.md`: decision log entry for each real decision.
Copy-paste commands in docs: no inline `# comments` (zsh), give a PowerShell variant when syntax differs.

## Documentation rule (enforced by tests/test_docstrings.py)
Every module, class, function and method, in `src/` and `tests/`, nested helpers included, has a docstring:
- **Module**: what the file does, its input and output, and which modules use it.
- **Function/method**: one-line summary, then Google-style `Args:`, `Returns:` (or `Yields:`), `Raises:` sections.
  Trivial helpers may be one line, but still say what they return.
- **Class**: purpose plus `Attributes:` for data classes and models.
- **MCP tools/prompts**: the docstring is for developers; the model-facing text goes in the decorator's
  `description=` (keep it short, no Args/Raises; checked by `test_tool_descriptions_are_model_facing`).
- Update docstrings in the same change as the code. A missing docstring fails the test suite.

## MCP server rules
- Never print to stdout in server code paths (stdout is the protocol). Log to stderr.
- Tool failures: `raise _fail(code, message, hint)` (ToolError with JSON). SDK prefixes "Error executing tool <name>: ".
- Error codes: INVALID_INPUT, NOT_FOUND, INDEX_NOT_READY, BACKEND_UNAVAILABLE. Every hint says what to do next.
- Constrain inputs in the signature (`Annotated[..., Field(...)]`); every new tool gets annotations and tests for its error paths.

## Agent rules
- Never hard-code or commit an API key. The SDK reads `ANTHROPIC_API_KEY` from the environment; docs tell users to set it.
- Every system prompt starts with `ROLE: <NAME>` (test fakes dispatch on it).
- Agent hand-offs are Pydantic models via `LLM.structured()` (structured outputs: `output_config.format` + `strict_schema()`); never parse free text between agents.
- Never use `tool_choice` type `tool`/`any`: Sonnet 5.5 rejects it (400). The test fake asserts this.
- Agents reach data only through MCP (`Toolbox`), with the fewest tools they need.
- Every Claude call goes through `LLM.create()` so it's traced and priced. Update `PRICES` when models change.
- New agent behaviour needs an offline test in `tests/test_agents.py` (FakeClient).
- Optimisations go behind a `Features` switch (env var) so `rc bench --baseline` can measure before vs after. Never claim a
  saving without a bench result in `bench/results/`.
- Cost math must include cache writes (1.25x) and reads (0.1x Haiku, 0.05x Sonnet/Opus); `input_tokens` excludes cached tokens.

## Reliability rules
- Every pipeline stage goes through `run.stage(name, Type, compute)` so it is checkpointed and resumable.
- Never let a tool or server failure become a guess: MCP failures become BACKEND_UNAVAILABLE tool errors, and an
  answer without documents says the knowledge base is unavailable.
- A new failure mode gets a chaos test in `tests/test_chaos.py` stating the expected behaviour.

## Conventions
- Errors are part of the interface: raise `StoreError`/`EmbedderError`/`CorpusError` with one actionable sentence; the CLI prints it, no traceback.
- Keep tests offline (`RC_EMBEDDER=hash`, temp `RC_QDRANT_PATH`). Add a test for each new failure mode.
- Cross-platform: use `pathlib`, no shell-specific scripts without a PowerShell equivalent in the README.
