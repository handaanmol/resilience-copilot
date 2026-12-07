# Code walkthrough: what happens, step by step

This guide follows the code **in the order it actually runs**, so you can read the repo top to bottom without getting lost.
Every step names the file and function that does it. If you only want to use the project, read [SETUP.md](SETUP.md).
To see one question's journey with real output, read [user-journey.md](user-journey.md).

**Before you start:** you need basic Python. Everything else (vectors, MCP, agents) is explained the first time it appears.

- [0. The map: four layers](#0-the-map-four-layers)
- [1. Settings: where every knob lives](#1-settings-where-every-knob-lives)
- [2. Ingest: turning documents into a searchable index](#2-ingest-turning-documents-into-a-searchable-index)
- [3. Search: answering a query from the index](#3-search-answering-a-query-from-the-index)
- [4. The MCP server: search as tools for any AI](#4-the-mcp-server-search-as-tools-for-any-ai)
- [5. The agents: one question, six agents](#5-the-agents-one-question-six-agents)
- [6. Reliability: what happens when things fail](#6-reliability-what-happens-when-things-fail)
- [7. Measuring: bench and evals](#7-measuring-bench-and-evals)
- [8. Claude Code configuration](#8-claude-code-configuration)
- [9. Tests: how each layer is checked](#9-tests-how-each-layer-is-checked)
- [10. How to change things safely](#10-how-to-change-things-safely)
- [Glossary](#glossary)

---

## 0. The map: four layers

```
Layer 4  Claude Code config     CLAUDE.md · .mcp.json · .claude/          (how Claude Code works in this repo)
Layer 3  Agents                 src/resilience_copilot/agents/            (Claude API: router → … → reviewer)
Layer 2  MCP server             src/resilience_copilot/mcp_server.py      (tools any AI client can call)
Layer 1  Retrieval              corpus · chunking · embeddings · sparse · store   (local; no API calls)
```

Each layer only calls the one below it. The agents never touch the database directly: they go through the MCP server,
exactly like Claude Code or MCP Inspector would.

**Every command enters through one function:** `cli.py → main()` parses the arguments and calls a `cmd_*` function.

| You type | Runs | Layer |
|---|---|---|
| `uv run rc ingest` | `cli.cmd_ingest` | 1 |
| `uv run rc search "…"` / `compare` / `trace` | `cli.cmd_search` / `cmd_compare` / `cmd_trace` | 1 |
| `uv run rc-mcp` | `mcp_server.main` | 2 |
| `uv run rc ask "…"` | `cli.cmd_ask` → `agents/pipeline.answer` | 3 |
| `uv run rc bench` / `rc eval` | `bench.py` / `evals.py` | 3 / 1 |
| `uv run rc doctor` / `rc runs` | `cli.cmd_doctor` / `cmd_runs` | all |

`rc` and `rc-mcp` exist because `pyproject.toml` declares them under `[project.scripts]`; `uv sync` installs them into `.venv`.

---

## 1. Settings: where every knob lives

**File:** `config.py`

- `get_settings()` reads `RC_*` environment variables and returns a frozen `Settings` object. Every variable has a default,
  so nothing needs configuring to run locally.
- `REPO_ROOT` is computed from the file's location, so paths such as `.data/qdrant` work from any working directory.
- There's no `.env` loading on purpose: explicit environment variables are easier to debug.

Agent-related switches (`RC_CACHE`, `RC_TRIM`, `RC_DOC_CACHE`, `RC_PLANNER`) are read separately by `agents/llm.py → Features.from_env()`.
The full table is in [SETUP.md](SETUP.md#9-configuration-environment-variables).

---

## 2. Ingest: turning documents into a searchable index

**Command:** `uv run rc ingest --recreate` → `cli.cmd_ingest`

### Step 2.1: load the documents
`corpus.py → load_corpus(corpus_dir)` finds every `.md` file under `data/corpus/` and calls `parse_document(path)` on each.

`parse_document` splits the file at its `---` lines into **YAML frontmatter** (id, type, title, services, severity, tags) and
the **markdown body**. It fails with a clear `CorpusError` if the frontmatter is missing, lacks `id`/`type`/`title`, or two
files share an id. The result is a `Document` dataclass.

### Step 2.2: split each document into chunks
`chunking.py → chunk_document(doc)`

1. `split_sections(body)` cuts the body at `##` headings. Each section ("Root cause", "Step 2: …") becomes one piece,
   because that's the unit an engineer would quote. The "Synthetic…" disclaimer line is dropped.
2. A section longer than ~350 tokens is split further by `_split_long()` on paragraph boundaries. A little overlap is
   carried into the next piece so a step list isn't cut mid-thought.
3. `contextual_header(doc, section)` builds three lines: `Postmortem INC-2026-021: <title>`, `Services: …`, `Section: …`.
4. Each piece becomes a `Chunk` with two texts:
   - `text`: the section text, which is what users and agents see;
   - `embed_text`: header + text, which is what gets embedded and keyword-indexed.

Why the header: on its own, "restart one region at a time" could belong to any document. With the header, the vector
"knows" it's about certificate rotation. Run `uv run rc chunks INC-2026-021` to see this. Result: 12 documents become 77 chunks.

### Step 2.3: turn each chunk into a meaning vector (dense embedding)
`embeddings.py → get_embedder()` returns one of two embedders:
- `FastEmbedEmbedder`: the `BAAI/bge-small-en-v1.5` model running locally on CPU. It turns text into **384 numbers**;
  texts with similar meaning get similar numbers. It downloads once (~67 MB) into `.data/models`.
- `HashEmbedder`: an offline stand-in for tests (`RC_EMBEDDER=hash`). It's deliberately low quality.

### Step 2.4: turn each chunk into keyword weights (sparse / BM25)
`sparse.py`
- `tokenize(text)` lowercases the text, drops stop words ("the", "is") and keeps compound tokens both whole and split
  (`payments-api` → `payments-api`, `payments`, `api`).
- `term_index(token)` maps each token to a stable number (CRC32), so tokens can be stored as a sparse vector.
- `doc_vector(text, avg_len)` computes BM25's term-frequency weight for each token. Long chunks are normalised so they
  don't win just by being long.
- The other half of BM25, "rare words count more" (IDF), is applied by Qdrant itself because the collection is created with
  `Modifier.IDF`.

Why both: dense vectors understand meaning but blur exact tokens like `x509` or `CrashLoopBackOff`. BM25 matches those exactly.

### Step 2.5: store everything in Qdrant
`store.py → Store`
- `Store.__init__` opens Qdrant. If `RC_QDRANT_URL` is set it connects to a server (`docker compose up -d`); otherwise it
  runs **embedded** inside the Python process, with data in `.data/qdrant`. Embedded mode allows one process at a time.
- `recreate()` creates the collection `resilience_kb` with **two named vectors per point**: `dense` (384 numbers, cosine
  distance) and `bm25` (sparse, IDF).
- `upsert(chunks)` embeds all chunks and writes one point per chunk, with both vectors plus a **payload**: doc_id, section,
  text, services, severity and so on. The point id is `uuid5(doc_id#chunk_index)`, so re-ingesting overwrites instead
  of duplicating.

---

## 3. Search: answering a query from the index

**Command:** `uv run rc search "card payments failing, processor returning 429"` → `cli.cmd_search` → `Store.search()`

`Store.search(query, k, mode, doc_type, service)`:
1. `_check_ready()` fails with a clear message if the collection is missing, or was built with a different embedder (wrong vector size).
2. The query gets **both** representations: `embedder.embed_query()` (bge adds its query prefix) and `sparse.query_vector()`.
3. Optional **filters** on the payload (`doc_type`, `services`) are added as a Qdrant `Filter`.
4. Then, by `mode`:
   - `dense`: nearest vectors by cosine similarity;
   - `sparse`: best BM25 scores;
   - `hybrid` (default): both searches run as **prefetches** (top `k×4` each), and Qdrant merges them with
     **Reciprocal Rank Fusion (RRF)**. Each chunk earns about `1/(1 + rank)` from each list, and the points are summed.
     RRF merges *positions*, because cosine scores and BM25 scores are on different scales.
5. Results come back as `Hit` objects: score, doc_id, section, text, services, severity.

Edge cases: an empty query raises `StoreError`. A query made only of stop words has no keywords, so it falls back to dense.

**See every step yourself:** `uv run rc trace "x509 handshake failure"` (`cli.cmd_trace`) prints the tokens, the vector,
both rankings, the fusion and the inside of the winning chunk.

---

## 4. The MCP server: search as tools for any AI

**File:** `mcp_server.py` · **Run:** `uv run rc-mcp` (normally started *by* a client, see below)

**MCP (Model Context Protocol)** is a standard way for AI apps to call tools. The client (Claude Code, MCP Inspector, our
agents) starts `rc-mcp` as a child process and they exchange JSON-RPC messages over stdin/stdout. Nothing listens on a
network port. Because stdout *is* the protocol, server code must never `print()`.

The server is built with the MCP Python SDK 2.x: `mcp = MCPServer(name=…, instructions=…)`. Decorators register what it exposes:

| Decorator | Name | What it does |
|---|---|---|
| `@mcp.tool` | `search_knowledge_base(query, doc_type, service, k)` | Calls `Store.search(mode="hybrid")` and returns a `SearchResult` (typed hits) |
| `@mcp.tool` | `get_document(doc_id)` | Reads the document from the corpus and returns a `DocumentOut`: sections, `related` ids (both directions) and notes |
| `@mcp.tool` | `add_note(doc_id, note, author)` | Appends one JSON line to `data/notes/notes.jsonl`; documents are never edited |
| `@mcp.resource("kb://services")` | `services_resource()` | The list of valid service names, as JSON |
| `@mcp.prompt` | `triage_incident(symptoms, service)` | A reusable prompt template (a slash command in Claude Code) |

How a tool call flows:
1. **Input validation happens before our code runs.** Parameters use `Annotated[..., Field(min_length=…, pattern=…)]` and
   `Literal[...]`. The SDK turns these into the JSON schema the AI sees, and rejects bad input automatically.
2. **Model-facing text** is the decorator's `description=`. The function's docstring is developer documentation only.
3. **Store access is serialised:** `_STORE_LOCK` makes concurrent calls take turns, because embedded Qdrant allows one
   client at a time. `_open_store()` opens the store per call and closes it after, so `rc ingest` can run while the server
   is idle. The embedding model is loaded once (`_embedder`, cached).
4. **Errors are written for the model:** `_fail(code, message, hint)` raises a `ToolError` whose text is JSON:
   `{"error_code": "NOT_FOUND", "message": "...", "hint": "Closest ids: ..."}`. The codes are `INVALID_INPUT`, `NOT_FOUND`,
   `INDEX_NOT_READY` and `BACKEND_UNAVAILABLE`. The AI reads the hint and can recover.

Try it by hand: `npx @modelcontextprotocol/inspector uv run rc-mcp` ([SETUP.md](SETUP.md#7-connect-an-mcp-client)).

---

## 5. The agents: one question, six agents

**Command:** `uv run rc ask "payments slow after the provider started struggling" --trace`
→ `cli.cmd_ask` → `agents/pipeline.answer()`

### 5.1 The building blocks (read these first)

**`agents/llm.py`: the only door to Claude.** Every Claude call goes through `LLM.create()`, which:
- calls `AsyncAnthropic.messages.create` (60 s timeout, 3 automatic retries for rate limits, 5xx and dropped connections);
- adds prompt caching (`cache_control`) only when the caller passes `cache=True`, which is the multi-turn retriever loop;
- records a `CallRecord` (tokens, cache writes and reads, latency, cost) in the `Tracer`;
- turns any API failure into one `AgentError` line naming the agent.

`LLM.structured(schema=…)` is how agents return **typed data**. It sends the Pydantic model as a JSON schema through
`output_config.format` (after `strict_schema()` inlines `$ref`s and sets `additionalProperties: false`), parses the reply,
and validates it. If validation fails, it sends the error back once so Claude can fix it.

**`agents/mcp_tools.py`: the agents' MCP client.** `Toolbox` opens an MCP session (`async with Toolbox() as tb`). It starts
`python -m resilience_copilot.mcp_server` over stdio, with a 30 s timeout per request.
- `for_claude(names)` converts MCP tool definitions into Claude tool definitions, giving each agent only the tools it needs.
- `call(name, args)` runs a tool and returns `(text, is_error)`. If the server itself fails (crash, timeout), it returns a
  `BACKEND_UNAVAILABLE` tool error instead of crashing, and sets `toolbox.unavailable`.
- `_shared_get_document()` fetches each document once per question. If two agents ask at the same moment, the second waits
  for the first fetch (`_inflight` futures) instead of fetching it again.

**`agents/roles.py`: the six agents.** Each has a system prompt starting `ROLE: <NAME>`, an output schema (Pydantic model)
and one function. **`agents/runs.py`: the run folder** saves each stage's output (checkpoints) and the audit log.

### 5.2 The flow, step by step

`answer()` creates a `Run` (folder `.data/runs/<run_id>/`), then runs `_pipeline()` under a deadline
(`asyncio.wait_for`, `RC_DEADLINE_S`, default 180 s). Each stage goes through `run.stage(name, Type, compute)`, which
**returns the saved checkpoint if it exists** (resume), otherwise runs `compute()` and saves the result.

| # | Stage (checkpoint file) | Function | Model | What happens |
|---|---|---|---|---|
| 1 | `route.json` | `roles.route` | Haiku | Classifies the question: `triage`, `lookup`, `history` or `out_of_scope` (the **routing** pattern). Out of scope gets a fixed reply and stops: 1 call, no tools. |
| 1b | `documents.json` | `pipeline._fetch` | (no model) | **Lookup only:** fetches the named document, then goes straight to step 6. |
| 2 | `plan.json` | `roles.plan` | Sonnet | The **orchestrator** splits the question into 1–3 distinct search angles in system terms (symptom / cause / fix). |
| 3 | `evidence.json` | `pipeline._retrieve_all` → `roles.retrieve` ×N | Haiku | **Parallel retrievers** (`asyncio.gather`). Each runs an agentic loop: see 5.3. If one fails, the others' evidence is kept and a warning is added (a *partial* answer). |
| 4 | `documents.json` | `fetch_docs` (inside `_pipeline`) | (no model) | Ranks documents by how many retrievers pointed at them (`_rank_doc_ids`, max 5), fetches them fully, and **follows `related` links** of postmortems (this is how the runbook with the fix arrives). No documents + server down → "knowledge base unavailable", and it stops without guessing. |
| 5 | `findings.json` | `roles.analyse` | Sonnet | Reads the full documents and returns typed `Findings`: similar incidents, runbook steps (each with doc + section), first checks, gaps, confidence. |
| 6 | `draft_N.json` / `review_N.json` | `pipeline._write_and_review` → `roles.write` + `roles.review` | Sonnet | **Evaluator-optimizer:** the writer drafts a 3-part answer with `[INC-…]`/`[RB-…]` citations; the reviewer checks it; issues go back to the writer, at most 2 revisions. |
| 7 | `trace.json` | `Run.finish` | (no model) | Audit log: status, every call, events, documents, final answer. Written even on failure. |

### 5.3 Inside one retriever (the agentic loop)
`roles.retrieve(llm, toolbox, question, angle, index)`:
1. Gives Claude two MCP tools (`search_knowledge_base`, `get_document`) plus a `submit_evidence` tool.
2. Loops up to 6 turns. Each turn calls `llm.create(..., cache=True)`:
   - If Claude calls a tool, we run it via `toolbox.call` and append the result as a `tool_result`, marked `is_error` if it failed.
   - `get_document` results are shrunk by `compact_document()` to headings + 280-character previews (the retriever only picks
     sections; the analyst reads full text later).
   - `assistant_content()` drops empty text blocks before echoing Claude's reply back, because the API rejects them.
3. Stops when Claude calls `submit_evidence` with a valid `Evidence` object. On the last turn it's asked to submit.

### 5.4 Inside the review
`roles.review()` first runs `check_citations()`, a free code check: every cited id must be a retrieved document, or an id
that a retrieved document names in its text (`referenced_ids`, e.g. RB-001 says "use RB-006"). Only if that passes does
Sonnet review grounding: claims, commands and numbers must match the material.

---

## 6. Reliability: what happens when things fail

| Failure | Where it's handled | Result |
|---|---|---|
| Claude API error / rate limit | SDK retries (3x) → `LLM.create` raises `AgentError` | One clear error naming the agent and the run to resume |
| Invalid model output | `LLM.structured` sends the error back once | Fixed, or a clear `AgentError` |
| MCP server down / slow | `Toolbox._call_mcp` → `BACKEND_UNAVAILABLE` tool error | Answer says the knowledge base is unavailable; no guessing |
| Bad tool input from the AI | MCP schema validation → tool error | The agent reads it and corrects itself |
| One retriever crashes | `_retrieve_all` with `return_exceptions=True` | Partial answer with a visible warning |
| Whole question too slow | `asyncio.wait_for` in `answer` | Error with `rc ask --resume <run_id>`; finished stages aren't paid for again |

Every one of these has a test in `tests/test_chaos.py`.

---

## 7. Measuring: bench and evals

- **`bench.py` (`rc bench`):** runs 3 fixed questions through the real agents and saves calls, tokens, cache use, cost, time
  and documents to `bench/results/<label>.json`. `--baseline` turns every optimisation off (`Features(cache=False, …)`), so before
  and after use the same code. `--compare A B` prints a markdown table.
- **`evals.py` (`rc eval`):** offline and free. For each golden question in `evals/golden.json` and each search mode, it
  collapses section hits into a document ranking (`_doc_ranking`) and scores it (`score`): hit@3, recall@5 and MRR.

---

## 8. Claude Code configuration

| File | Read by | Purpose |
|---|---|---|
| `CLAUDE.md` | Claude Code, at start | Project rules, stack, commands, conventions |
| `CLAUDE.local.md` (git-ignored) | Claude Code | Your personal notes; never committed |
| `.mcp.json` | Claude Code | Registers the `resilience-copilot` MCP server (`uv run rc-mcp`) |
| `.claude/settings.json` | Claude Code | Enables the server; auto-allows read-only tools; **asks** before `add_note`; wires the hooks |
| `.claude/agents/incident-triager.md` | Claude Code | A subagent with read-only MCP tools and a fixed 3-part answer format |
| `.claude/hooks/protect_postmortems.py` | PreToolUse hook | Exit code 2 blocks edits to `data/corpus/postmortems/` and tells Claude to use `add_note` |
| `.claude/hooks/check_docstrings.py` | PostToolUse hook | After a Python edit, reports missing docstrings back to Claude |

---

## 9. Tests: how each layer is checked

All tests run offline: no model download and no API key. Run them with `uv run pytest`.

| File | What it proves | Trick it uses |
|---|---|---|
| `test_retrieval.py` | Corpus, chunking, search modes, filters, edge cases | `HashEmbedder` + a temp Qdrant folder |
| `test_mcp_server.py` | Tool list and schemas, results, every error code, parallel calls | `mcp.Client(mcp)` connects in-process |
| `test_agents.py` | The full pipeline: routing, parallel retrievers, review loop, lookup, recovery, caching, shared docs | `FakeClient`: a scripted Claude that answers by `ROLE:` and **rejects what the real API rejects** |
| `test_chaos.py` | Each failure in section 6, plus checkpoints/resume and the audit log | Injected failures (a dead MCP client, slow or crashing fakes) |
| `test_evals.py` | Eval scoring and the golden set | |
| `test_docstrings.py` | Every module, class and function has a docstring | `ast` |

---

## 10. How to change things safely

- **Add a document:** drop a `.md` file with frontmatter into `data/corpus/runbooks/` or `postmortems/`, run
  `uv run rc ingest --recreate`, then `uv run rc eval` to check retrieval didn't get worse. Consider adding a golden question.
- **Add an MCP tool:** add a function with `@mcp.tool(title=…, description=…, annotations=…)`, constrain its parameters
  with `Annotated[..., Field(...)]`, fail with `_fail(...)`, and add tests for its error paths in `test_mcp_server.py`.
- **Change an agent:** edit its prompt or schema in `roles.py`. Add a `FakeClient` test in `test_agents.py`, and run `rc bench`
  before and after. Don't claim an improvement without a bench result.
- **Add a failure mode:** add a chaos test that states the expected behaviour first, then make it pass.
- **Keep docs current:** README, CLAUDE.md, SETUP.md, user-journey.md and this file change in the same commit as the code.

**Suggested reading order:** `chunking.py` → `sparse.py` → `store.py` → `mcp_server.py` → `agents/llm.py` → `agents/roles.py`
→ `agents/pipeline.py` → `agents/runs.py` → `tests/test_chaos.py`. Every function has a docstring with Args/Returns.

---

## Glossary

| Term | Meaning here |
|---|---|
| Chunk | One section of one document; the unit stored and returned |
| Embedding / dense vector | 384 numbers that capture what a text means |
| BM25 / sparse vector | Keyword weights; rare words count more |
| RRF | Reciprocal Rank Fusion: merges rankings by position |
| Payload | Labels stored with each chunk (doc_id, section, services…), usable as filters |
| MCP | Model Context Protocol: a standard way for AI apps to call tools; here over stdio |
| Tool / resource / prompt | MCP's three primitives: an action the AI chooses / context the app loads / a template the user invokes |
| Agentic loop | Claude calls tools, reads the results, decides the next step, until it submits |
| Structured output | The model's reply is constrained to a JSON schema and validated |
| Prompt caching | The API reuses an identical prompt prefix; writes cost 1.25×, reads 0.05–0.1× |
| Checkpoint | A stage's saved output, so a failed run can resume |
| Audit log | `trace.json`: everything a run did, written for every run |
