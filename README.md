# Resilience Copilot

**A local agentic AI pilot for on-call engineers: _"Have we seen this before, and what do I do now?"_**

Resilience Copilot answers reliability questions from runbooks and incident postmortems. It is built from the core
pieces of building with Claude (retrieval, an MCP server, multi-agent patterns, structured output, prompt caching,
evals and Claude Code configuration) and then broken on purpose with chaos tests, because that is how you find out
whether an agent is actually reliable.

- Runs on **macOS and Windows** (Linux too). One package manager: [`uv`](https://docs.astral.sh/uv/).
- **Local by default**: the vector database and the embedding model run on your laptop. The only external call is the Claude API (used by the agents; you bring your own key).
- **Synthetic data**: all runbooks and postmortems describe a fictional company, *Acme Pay*. They are modelled on well-known public failure patterns, and none of them is a real incident.

> **Status:** built in public, one milestone at a time. ✅ Retrieval, ✅ MCP server, ✅ multi-agent workflow, ✅ reliability (checkpoints, audit log, chaos tests, caching), ✅ evals and ✅ Claude Code config are done. See the [roadmap](#roadmap).

---

## Contents
- [How it works](#how-it-works)
- [Components](#components)
- [Quick start](#quick-start) · full guide: [docs/SETUP.md](docs/SETUP.md)
- [Commands](#commands)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)
- [Project layout](#project-layout)
- [Roadmap](#roadmap)

---

## How it works

> **New here?** [docs/user-journey.md](docs/user-journey.md) follows real questions through the system with real output. [docs/code-walkthrough.md](docs/code-walkthrough.md) walks through the code step by step, file by file and function by function, in the order it runs.

```mermaid
flowchart LR
    subgraph Ingest["rc ingest"]
        A[Markdown runbooks<br/>& postmortems] --> B[Heading-aware<br/>chunker]
        B --> C[Contextual header<br/>+ chunk text]
        C --> D[Dense embedding<br/>bge-small, local]
        C --> E[Sparse BM25<br/>term weights]
    end
    D --> Q[(Qdrant<br/>dense + bm25<br/>named vectors)]
    E --> Q
    subgraph Query["rc search"]
        U[Question] --> V[Dense query vector]
        U --> W[BM25 query vector]
        V --> Q
        W --> Q
        Q --> R[Reciprocal Rank Fusion] --> H[Top chunks<br/>with doc id, section, services]
    end
```

On top of this, a local **MCP server** (`rc-mcp`) exposes search as tools that any MCP client can call: Claude Code, Claude Desktop, MCP Inspector, and (next) our own agents.

```mermaid
flowchart LR
    C[MCP client<br/>Claude Code / Inspector / agent] -- stdio JSON-RPC --> S[rc-mcp server]
    S --> T1[search_knowledge_base]
    S --> T2[get_document]
    S --> T3[add_note]
    S --> R1[resource kb://services]
    S --> P1[prompt triage_incident]
    T1 --> Q[(Qdrant)]
    T2 --> F[data/corpus]
    T3 --> N[data/notes/notes.jsonl]
```

---

## Components

### 1. Corpus: `data/corpus/`
12 markdown documents (6 runbooks, 6 postmortems) for the fictional Acme Pay. Each starts with YAML frontmatter:

```yaml
---
id: INC-2026-021
type: postmortem            # or runbook
title: Retry storm amplifies card-processor slowdown into full outage
services: [payments-api, card-processor, checkout-web]
severity: SEV1
tags: [retries, retry-storm, backoff, circuit-breaker]
---
```
The incidents cover classic failure patterns: certificate expiry, retry storms, a global config push, database failover with stale DNS, a poison message in Kafka, and a DNS thundering herd. Runbooks link back to the incidents that shaped them, the way real runbooks should.

**Why synthetic?** Real public postmortems are copyrighted, and work data is off limits. Synthetic data you can share and extend freely. To add your own, drop a `.md` file with the same frontmatter into `data/corpus/` and re-run `rc ingest`.

### 2. Chunking: `chunking.py`
- **Split on `##` headings first.** Runbooks and postmortems are already structured ("Root cause", "Step 2"), and a section is the unit an engineer quotes.
- Sections longer than ~350 tokens are split on paragraph boundaries with ~50 tokens of overlap.
- **Contextual header.** Each chunk is embedded with a short header: document type, id, title, services and section. A chunk that only says "restart one region at a time" is useless unless you know it belongs to certificate rotation. The header is embedded, but only the text is shown.

Run `uv run rc chunks INC-2026-021` to see this.

### 3. Embeddings: `embeddings.py`
- **[fastembed](https://github.com/qdrant/fastembed) with `BAAI/bge-small-en-v1.5`** runs as ONNX on CPU and produces 384-dimension vectors. It is a ~67 MB download, cached once in `.data/models/`. No GPU or embedding API is needed.
- **`HashEmbedder`** is a deterministic, download-free stand-in for tests and CI (`RC_EMBEDDER=hash`). Its quality is deliberately low; it exists so tests never depend on a network.

### 4. Keyword search (BM25): `sparse.py`
On-call questions are full of exact tokens like `x509`, `INC-2026-021`, `CrashLoopBackOff` and `payments-api`. Embedding models blur these; keyword search matches them exactly. BM25 here is about 40 lines of Python: we store term frequencies with length normalisation, and Qdrant applies inverse document frequency itself (`Modifier.IDF`). There's no extra model.

### 5. Vector database: Qdrant, `store.py`
- One collection, **two named vectors per chunk**: `dense` (cosine) and `bm25` (sparse).
- **Hybrid search** runs both, then merges the rankings with **Reciprocal Rank Fusion** inside Qdrant.
- **Payload filters** (`--type runbook`, `--service ledger-db`) narrow the search the way a human would.
- **Two ways to run, same code:**
  - *Embedded* (default): Qdrant runs inside the Python process and stores data in `.data/qdrant/`. No Docker. One process at a time.
  - *Server*: `docker compose up -d`, then set `RC_QDRANT_URL`. Use it when the MCP server and CLI need to run together, or to view the dashboard at http://localhost:6333/dashboard.
- Re-ingesting is safe: point ids are deterministic, so documents are overwritten rather than duplicated.

**Why Qdrant over Chroma or pgvector?** Native hybrid search (dense + sparse in one query), payload filtering, and an embedded mode that matches the server API.

### 6. CLI: `cli.py`
`rc doctor`, `rc ingest`, `rc search`, `rc compare`, `rc chunks`. See [Commands](#commands). Errors are one actionable sentence, never a stack trace. That matters more once an agent, not a human, is reading them.

### 7. MCP server: `mcp_server.py`
A local [Model Context Protocol](https://modelcontextprotocol.io) server built with the **MCP Python SDK 2.x** (`MCPServer`). It speaks **stdio**: the client starts `uv run rc-mcp` as a child process and they exchange JSON-RPC over stdin/stdout. No network port.

| Kind | Name | What it does |
|---|---|---|
| Tool (read-only) | `search_knowledge_base(query, doc_type, service, k)` | Hybrid search; returns the best **sections** with doc ids |
| Tool (read-only) | `get_document(doc_id)` | Full runbook or postmortem, split into sections, with related docs and notes |
| Tool (writes) | `add_note(doc_id, note, author)` | Appends a note to `data/notes/notes.jsonl`; documents are never edited |
| Resource | `kb://services` | Valid service names, for the `service` filter |
| Prompt | `triage_incident(symptoms, service)` | Reusable "investigate this" template (a slash command in Claude Code) |

**Design choices:**
- **Typed, constrained inputs.** `query` is 3–500 characters, `k` is 1–10, `doc_id` must match `INC-YYYY-NNN` or `RB-NNN`, and `doc_type` is an enum. The schema the model sees already describes valid input, and bad input is rejected before our code runs.
- **Tool annotations** (`read_only_hint`, `destructive_hint`, …) tell clients which tools only read and which write.
- **Structured errors the model can recover from.** A failing tool returns `is_error: true` with JSON instead of a stack trace:
  ```json
  {"error_code": "NOT_FOUND", "message": "No document INC-2026-022.",
   "hint": "Closest ids: INC-2026-042, INC-2026-027, INC-2026-021. Use search_knowledge_base to find ids."}
  ```
  The codes are `INVALID_INPUT`, `NOT_FOUND`, `INDEX_NOT_READY` (hint: run `rc ingest`) and `BACKEND_UNAVAILABLE`.
- **Short-lived index access.** The embedded Qdrant folder is opened per call and closed right after, so `rc ingest` can run while the server is idle. The model is loaded once and cached.
- **Nothing printed to stdout**, because stdout is the protocol channel.

**Use it:**
- MCP Inspector (web UI to click through tools): `npx @modelcontextprotocol/inspector uv run rc-mcp`
- Claude Code: the repo ships `.mcp.json`; open Claude Code in the repo and approve the `resilience-copilot` server.
- Claude Desktop and other setups: see [docs/SETUP.md](docs/SETUP.md#7-connect-an-mcp-client).

### 8. Multi-agent workflow: `agents/`
`uv run rc ask "question" --trace` answers like a senior on-call engineer, in three parts: *have we seen this before*, *what to do now*, *check first*. Every claim cites an `INC-`/`RB-` id. The agents reach the knowledge base **only through the MCP server**, the same interface Claude Code uses.

```mermaid
flowchart TB
    Q[Question] --> R{Router<br/>Haiku}
    R -- out_of_scope --> X[Polite refusal<br/>no tools]
    R -- lookup --> L[get_document] --> W
    R -- triage / history --> O[Orchestrator<br/>Sonnet: 1-3 angles]
    O --> R1[Retriever 1<br/>Haiku + MCP tools]
    O --> R2[Retriever 2]
    O --> R3[Retriever 3]
    R1 & R2 & R3 --> D[Fetch docs<br/>+ follow related links]
    D --> A[Analyst<br/>Sonnet: findings JSON]
    A --> W[Writer<br/>Sonnet]
    W --> V{Reviewer<br/>citation check + Sonnet}
    V -- issues, max 2 rounds --> W
    V -- approved --> F[Answer + sources + cost]
```

| Pattern | Where | Use it when | Avoid when |
|---|---|---|---|
| **Routing** | Router (Haiku) | inputs differ in kind and need different handling, or none | every input needs the same treatment |
| **Orchestrator-workers** | Orchestrator, then retrievers, analyst, writer | subtasks depend on the question and can't be fixed in advance | the steps are fixed (a plain chain is cheaper) |
| **Parallelization** | Retrievers run concurrently | subtasks are independent; saves time and adds coverage | steps depend on each other |
| **Evaluator-optimizer** | Writer and reviewer | there's a clear quality bar and revising helps | quality can't be checked objectively |

**Details that matter:**
- **Model per job:** Haiku for cheap, fast routing and retrieval; Sonnet for planning, analysis, writing and review.
- **Typed hand-offs:** each agent returns a Pydantic model via **structured outputs** (`output_config.format` with a JSON schema), then Pydantic validation. Invalid output is sent back once with the error so Claude can correct it. (Forced tool calls were the first approach; Sonnet 5.5 rejects `tool_choice` type `tool`, so they're gone.)
- **The retriever is an agentic loop:** Claude chooses MCP tool calls (search, get_document), reads results and structured errors, and stops by calling `submit_evidence`. It's capped at 6 turns.
- **Grounding:** a code check rejects any cited id that wasn't retrieved, before the Sonnet reviewer runs (free, and can't be argued with). If it's still not approved after 2 revisions, the answer is flagged.
- **Following links** (`related`) brings in the runbook that search ranked low.
- **Least privilege:** retrievers get read-only tools; nothing in the pipeline calls `add_note`.
- **Costs are visible:** every run prints tokens and estimated cost; `--trace` shows each agent's calls.

### 9. Reliability and cost: measured, not guessed
Each optimisation is behind a switch, so `rc bench` measures **before vs after on the same code** (3 fixed questions, real API):

```bash
uv run rc bench --label baseline --baseline
uv run rc bench --label optimized
uv run rc bench --compare bench/results/baseline.json bench/results/optimized.json
```

| Switch (env var, default on) | What it does | Why |
|---|---|---|
| `RC_CACHE` | **Prompt caching** (automatic breakpoint) on **multi-turn retriever loops only** | loops re-send the same growing prefix; cached reads cost 0.05–0.1×. One-shot calls are *not* cached: a write costs 1.25× and is only worth it if read back |
| `RC_TRIM` | Retrievers see **document previews** (headings + 280 chars), not full text; the analyst still reads full documents | a retriever only decides *which* sections matter; full text bloated its context ~4× per question |
| `RC_DOC_CACHE` | **Shared documents**: each document fetched over MCP once per question, even when parallel agents ask at the same moment | 3 retrievers fetched the same 3 docs: 7 calls for 3 documents |
| `RC_PLANNER=v2` | Orchestrator plans **distinct, short** angles (symptom / cause / fix), 1 for narrow questions | v1 produced overlapping 30-word angles, so the retrievers duplicated work |

**What the first measurement showed:** the "optimized" run was **33% more expensive and 35% slower** than the baseline.

| Metric (3 questions) | baseline | optimized v1 | Change |
|---|---|---|---|
| Claude calls | 35 | 30 | -14% |
| Cost (USD) | $0.1534 | $0.2033 | **+33%** |
| Wall time (s) | 78.2 | 105.4 | **+35%** |
| MCP get_document calls | 16 | 7 | -56% |
| Approved answers | 3/3 | 2/3 | |

The audit log (`trace.json`) showed three causes:
1. **Caching one-shot calls.** The analyst, writer and reviewer wrote ~16k tokens to the cache that were never read: a pure 25% surcharge.
2. **A truncated analyst reply.** It hit its 2,500-token output limit, returned invalid JSON, and had to run twice.
3. **A conflict between the two review checks.** RB-001 says *"for config changes use RB-006"*. The code check rejected the citation because RB-006 hadn't been fetched; the reviewer then demanded it back. That made 3 writer rounds, and the answer still wasn't approved.

Fixes: cache only the multi-turn retriever loop; raise output limits; allow citing documents that a retrieved document names. **Re-run (v2):**

| Metric (3 questions) | baseline | optimized v2 | Change |
|---|---|---|---|
| Claude calls | 35 | 26 | **-26%** |
| Uncached input tokens | 129,555 | 26,060 | **-80%** |
| Cache-read tokens | 0 | 30,702 | |
| Output tokens | 16,336 | 11,476 | -30% |
| Cost (USD) | $0.1534 | $0.1224 | **-20%** |
| Wall time (s) | 78.2 | 62.4 | **-20%** |
| MCP get_document calls | 16 | 9 | -44% |
| Approved on first draft | 3/3 | 3/3 | |

The lesson: an optimisation is a hypothesis until it's measured. Raw data is in `bench/results/`.

### 10. Checkpoints and audit log: `agents/runs.py`
Every `rc ask` creates a run folder, `.data/runs/<run_id>/`:
- **Checkpoints:** each stage's typed output is saved as soon as it finishes (`route.json`, `plan.json`, `evidence.json`, `documents.json`, `findings.json`, `draft_N.json`, `review_N.json`). If a run fails or hits its deadline, `uv run rc ask --resume <run_id>` loads the finished stages and runs only the rest, so you don't pay for the retrievers twice.
- **Audit log:** `trace.json` is written for every run, including failed ones. It records the status (`ok` / `partial` / `failed` / `timeout`), every Claude call (tokens, cache use, cost, ms), every event (tool calls, review verdicts), the documents used and the final answer. `uv run rc runs` lists recent runs with status and cost.

### 11. Failure handling and chaos tests: `tests/test_chaos.py`
| Failure injected | What happens |
|---|---|
| MCP server down (broken pipe, timeout) | Tools return `BACKEND_UNAVAILABLE`, and the answer says the knowledge base is unavailable. **No model is asked to guess.** |
| Search finds nothing relevant | "I couldn't find anything relevant…"; no writer call, no invented citations |
| Agent sends invalid tool input | The schema error comes back as a tool error; the agent corrects itself and the run completes |
| One retriever crashes | The others' evidence is used; the answer is marked **Partial**, and the audit status is `partial` |
| Claude too slow | The overall deadline (`RC_DEADLINE_S`, default 180 s) stops the run; the error names the run; `--resume` finishes it without re-running completed stages |
| Malformed model output twice | One clear error naming the agent and the run to resume; audit status `failed` |

Limits: each Claude call has a 60 s timeout and 3 automatic retries (rate limits, 5xx, dropped connections). Each MCP request has a 30 s timeout (`RC_TOOL_TIMEOUT_S`). The retriever is capped at 6 turns, and the writer at 2 revisions.

### 12. Evals: `evals/`
`uv run rc eval` scores retrieval on 10 golden questions (`evals/golden.json`) for dense, sparse and hybrid search. It runs offline and costs nothing. Results on the real model (`bge-small`):

| mode | hit@3 | recall@5 | MRR |
|---|---|---|---|
| dense | 1.00 | 1.00 | **0.95** |
| sparse | 1.00 | 0.95 | 0.88 |
| hybrid | 1.00 | 1.00 | 0.88 |

All modes put a correct document in the top 3 for every question. **On this set, dense alone ranks the right document first more often than hybrid**, so hybrid isn't automatically better. That's why it's measured. The agents compensate by rewriting queries and following `related` links. Next steps: LLM-judged answer evals, and tuning the fusion weights against this set.

### 13. Claude Code configuration: `.claude/`, `CLAUDE.md`, `.mcp.json`
| File | What it configures |
|---|---|
| `CLAUDE.md` | Project memory: rules, stack, commands, documentation rule, MCP and agent rules. Put personal notes in a git-ignored `CLAUDE.local.md`. |
| `.mcp.json` | Registers the `resilience-copilot` MCP server (stdio, `uv run rc-mcp`) for everyone who opens the repo |
| `.claude/agents/incident-triager.md` | **Subagent** with read-only MCP tools and a fixed 3-part answer format; Claude delegates live-symptom questions to it |
| `.claude/hooks/protect_postmortems.py` | **PreToolUse hook**: blocks edits to `data/corpus/postmortems/` (historical records); Claude is told to use `add_note` instead |
| `.claude/hooks/check_docstrings.py` | **PostToolUse hook**: after any Python edit, reports missing docstrings back to Claude immediately |
| `.claude/settings.json` | Enables the MCP server, auto-allows the read-only tools and safe commands, **asks** before `add_note` (writes), and wires the hooks |

### 14. Tests: `tests/`
Offline pytest suite (**42 tests**, no API key needed): the hash embedder plus a temporary embedded Qdrant.
- `test_retrieval.py`: corpus validation, chunk sizes, exact-token search, hybrid retrieval, filters, failure modes.
- `test_mcp_server.py`: a real MCP `Client` connected to the server in-process. It checks the tool list and schemas, structured results, filters, and every error path (unknown service, too-short query, unknown doc id, bad id pattern, missing index), plus notes, the resource and the prompt, and that tool descriptions stay model-facing.
- `test_agents.py`: the whole agent workflow with a **scripted fake Claude** and the real MCP server. It covers routing (out of scope = 1 call, 0 tools), the full triage path with parallel retrievers, the review loop rejecting an invented citation, the lookup short path, recovery from a tool error, invalid structured output, API failure as one clear error, the caching switch, cache-aware cost math, and shared documents under concurrency (one MCP call per document) with trimmed previews.
- `test_chaos.py`: the 6 injected failures above, plus the audit log on every run.
- `test_evals.py`: scoring math, and the eval running end to end on the golden set.
- `test_docstrings.py`: every module, class and function has a docstring (the project's documentation rule, enforced).

---

## What each part practises

| Part | Skill area it practises | Where |
|---|---|---|
| Heading-aware chunking + contextual headers, local embeddings, hybrid BM25 + dense with RRF | Retrieval and context design | `chunking.py`, `sparse.py`, `store.py` |
| MCP server: typed/constrained tool schemas, tool annotations, structured errors with hints, resource + prompt | Tool and MCP design | `mcp_server.py` |
| Router, orchestrator-workers, parallel retrievers, writer and reviewer loop | Agentic patterns (routing, orchestration, parallelization, evaluator-optimizer) | `agents/` |
| Pydantic hand-offs via `output_config` JSON schema | Structured output | `agents/llm.py` |
| Automatic prompt caching, cache-aware cost math, trimmed context, shared documents, `rc bench` | Cost, latency and context management | `agents/llm.py`, `bench.py` |
| Timeouts, retries, deadlines, partial answers, checkpoints/resume, audit log, chaos tests | Reliability and error handling | `agents/pipeline.py`, `agents/runs.py`, `tests/test_chaos.py` |
| Golden questions, hit@3 / recall@5 / MRR, before/after | Evaluation | `evals/`, `evals.py` |
| `CLAUDE.md` (+ git-ignored `CLAUDE.local.md`), `.mcp.json`, subagent, hooks, permissions | Claude Code configuration | `CLAUDE.md`, `.mcp.json`, `.claude/` |

---

## Quick start

**Full step-by-step setup for macOS and Windows, with prerequisites, verification and troubleshooting: [docs/SETUP.md](docs/SETUP.md).**

The short version, if you already have `git` and [`uv`](https://docs.astral.sh/uv/) (Python is installed for you by uv):

```bash
git clone https://github.com/handaanmol/resilience-copilot.git
cd resilience-copilot
uv sync
uv run rc doctor
uv run rc ingest --recreate
uv run rc search "card payments failing, processor returning 429"
uv run rc trace "x509 handshake failure"
uv run rc ask "payments slow, card processor returning 429" --trace
```
`rc ask` needs a Claude API key: see [docs/SETUP.md](docs/SETUP.md#5-claude-api-key-for-the-agents).

---

## Commands

| Command | What it does |
|---|---|
| `uv run rc doctor` | Checks Python version, corpus, Qdrant, embedder and collection; prints `[ok]`/`[FAIL]` per item |
| `uv run rc ingest [--recreate]` | Load → chunk → embed → upsert into Qdrant. `--recreate` rebuilds the collection |
| `uv run rc search "q" [-k 5] [--mode hybrid\|dense\|sparse] [--type runbook\|postmortem] [--service NAME]` | Search, with snippets |
| `uv run rc compare "q"` | Same query in dense, sparse and hybrid mode side by side; the easiest way to *see* why hybrid wins |
| `uv run rc ask "q" [--trace]` | **Answer with the Claude agents** (needs `ANTHROPIC_API_KEY`); `--trace` shows agents, tool calls, tokens, cost |
| `uv run rc ask --resume RUN_ID` | Resume a failed or timed-out run from its checkpoints |
| `uv run rc runs` | List recent runs (audit logs) with status and cost |
| `uv run rc eval` | Retrieval quality on the golden questions (hit@3, recall@5, MRR), offline |
| `uv run rc bench [--label L] [--baseline]` | Measure calls, tokens, cache use, cost and time on 3 fixed questions (real API); `--compare A B` prints a before/after table |
| `uv run rc-mcp` | Start the MCP server on stdio (normally started *by* an MCP client, not by hand) |
| `npx @modelcontextprotocol/inspector uv run rc-mcp` | Open MCP Inspector against the server: list and call tools, read the resource, run the prompt |
| `uv run rc trace "q"` | **Learning tool:** every step for one query (tokens, vectors, dense/sparse rankings, RRF fusion, inside the winning chunk) |
| `uv run rc chunks [DOC_ID]` | Show how documents were chunked, and the exact text that gets embedded |

Try these two queries with `compare`:
- `"x509 handshake failure"`: exact tokens, so keyword (sparse) search shines.
- `"payments slow after the provider started struggling"`: no shared words with the docs, so meaning (dense) search shines.

---

## Configuration

All settings are environment variables. None are required.

| Variable | Default | Purpose |
|---|---|---|
| `RC_EMBEDDER` | `fastembed` | `hash` = offline embedder for tests/CI |
| `RC_DENSE_MODEL` | `BAAI/bge-small-en-v1.5` | Any fastembed text model |
| `RC_MODEL_CACHE` | `.data/models` | Where the model is downloaded |
| `RC_QDRANT_URL` | *(unset)* | e.g. `http://localhost:6333` to use the Docker server |
| `RC_QDRANT_PATH` | `.data/qdrant` | Folder for embedded Qdrant |
| `RC_COLLECTION` | `resilience_kb` | Collection name |
| `RC_CHUNK_TOKENS` / `RC_CHUNK_OVERLAP` | `350` / `50` | Chunk size and overlap |
| `RC_CORPUS_DIR` | `data/corpus` | Where documents are read from |

Setting a variable:
```bash
export RC_EMBEDDER=hash
```
```powershell
$env:RC_EMBEDDER = "hash"
```

**Qdrant in Docker** (both platforms):
```bash
docker compose up -d
export RC_QDRANT_URL=http://localhost:6333
uv run rc ingest --recreate
```

---

## Troubleshooting

Run `uv run rc doctor` first. It names the failing piece. Common issues and fixes for macOS and Windows: [docs/SETUP.md#11-troubleshooting](docs/SETUP.md#11-troubleshooting).

---

## Project layout

```
resilience-copilot/
├── CLAUDE.md                  # context for Claude Code (rules, stack, milestones)
│                              # tip: add a git-ignored CLAUDE.local.md for personal notes
├── README.md
├── pyproject.toml             # dependencies, `rc` entry point
├── .python-version            # 3.13
├── docker-compose.yml         # optional Qdrant server
├── .mcp.json                  # registers the MCP server for Claude Code
├── .claude/                   # subagent, hooks, settings for Claude Code
├── data/corpus/
│   ├── runbooks/              # RB-001 … RB-006
│   ├── postmortems/           # INC-2026-014 … INC-2026-042
│   └── notes/notes.jsonl      # notes added via the add_note tool (created on first use)
├── src/resilience_copilot/
│   ├── config.py              # settings from env vars
│   ├── corpus.py              # load + validate markdown/frontmatter
│   ├── chunking.py            # heading-aware chunks + contextual header
│   ├── embeddings.py          # fastembed or offline hash embedder
│   ├── sparse.py              # BM25 sparse vectors
│   ├── store.py               # Qdrant: hybrid search, filters, clear errors
│   ├── cli.py                 # `rc` command
│   ├── bench.py               # `rc bench`: before/after measurements
│   ├── evals.py               # `rc eval`: retrieval scores on the golden set
│   ├── mcp_server.py          # `rc-mcp`: MCP tools, resource, prompt, structured errors
│   └── agents/
│       ├── llm.py             # Claude client: models, prices, tracing, typed outputs
│       ├── mcp_tools.py       # MCP client: exposes rc-mcp tools to Claude
│       ├── roles.py           # router, orchestrator, retriever, analyst, writer, reviewer
│       └── pipeline.py        # wires them: answer(question)
├── bench/results/             # saved `rc bench` runs (JSON)
├── evals/                     # golden.json + results/
├── tests/                     # offline pytest suite (retrieval, MCP server, agents, docstrings)
└── docs/
    ├── BRIEF.md               # goals and decision log
    ├── SETUP.md               # install guide: prerequisites, macOS + Windows, troubleshooting
    ├── code-walkthrough.md    # the code, step by step, in the order it runs
    └── user-journey.md        # one question, step by step, with real output
```

---

## Roadmap

| # | Milestone | Status |
|---|---|---|
| 1 | Retrieval: corpus, chunking, local embeddings, Qdrant hybrid search, CLI | ✅ |
| 2 | Local **MCP server**: 3 tools, 1 resource, 1 prompt, structured errors, MCP Inspector, `.mcp.json` | ✅ |
| 3 | **Multi-agent workflow** on Claude: routing, orchestrator-workers, parallelization, evaluator-optimizer | ✅ |
| 4 | **Reliability**: structured output, prompt caching, context management, timeouts, deadlines, partial answers, checkpoints/resume, audit log, **chaos tests** | ✅ |
| 5 | **Evals**: golden questions, retrieval hit@3 / recall@5 / MRR (LLM-judged answer evals: next) | ✅ |
| 6 | **Claude Code** config: CLAUDE.md, subagent, hooks, permissions, `.mcp.json` | ✅ |
| 7 | Diagrams and **skill-mapping** table ✅ · demo GIF and LLM-judged evals | next |

---

## License
MIT. All data is synthetic and free to reuse.
