# Resilience Copilot

**A local agentic AI pilot for on-call engineers: _"Have we seen this before, and what do I do now?"_**

Resilience Copilot answers reliability questions from runbooks and incident postmortems. It is built from the core
pieces of building with Claude (retrieval, an MCP server, multi-agent patterns, structured output, prompt caching,
evals and Claude Code configuration) and then broken on purpose with chaos tests, because that is how you find out
whether an agent is actually reliable.

- Runs on **macOS and Windows** (Linux too). One package manager: [`uv`](https://docs.astral.sh/uv/).
- **Local by default**: the vector database and the embedding model run on your laptop. The only external call is the Claude API (used by the agents; you bring your own key).
- **Synthetic data**: all runbooks and postmortems describe a fictional company, *Acme Pay*. They are modelled on well-known public failure patterns, and none of them is a real incident.

> **Status:** built in public, one milestone at a time. ✅ Milestone 1 (retrieval), ✅ 2 (MCP server) and ✅ 3 (multi-agent workflow) are done. See the [roadmap](#roadmap).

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

> **New here?** Read [docs/user-journey.md](docs/user-journey.md): two real questions followed step by step through the pipeline, with real output.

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

### 9. Tests: `tests/`
Offline pytest suite (29 tests, no API key needed): the hash embedder plus a temporary embedded Qdrant.
- `test_retrieval.py`: corpus validation, chunk sizes, exact-token search, hybrid retrieval, filters, failure modes.
- `test_mcp_server.py`: a real MCP `Client` connected to the server in-process. It checks the tool list and schemas, structured results, filters, and every error path (unknown service, too-short query, unknown doc id, bad id pattern, missing index), plus notes, the resource and the prompt, and that tool descriptions stay model-facing.
- `test_agents.py`: the whole agent workflow with a **scripted fake Claude** and the real MCP server. It covers routing (out of scope = 1 call, 0 tools), the full triage path with parallel retrievers, the review loop rejecting an invented citation, the lookup short path, recovery from a tool error, invalid structured output, and API failure as one clear error.
- `test_docstrings.py`: every module, class and function has a docstring (the project's documentation rule, enforced).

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
│   ├── mcp_server.py          # `rc-mcp`: MCP tools, resource, prompt, structured errors
│   └── agents/
│       ├── llm.py             # Claude client: models, prices, tracing, typed outputs
│       ├── mcp_tools.py       # MCP client: exposes rc-mcp tools to Claude
│       ├── roles.py           # router, orchestrator, retriever, analyst, writer, reviewer
│       └── pipeline.py        # wires them: answer(question)
├── tests/                     # offline pytest suite (retrieval + MCP server)
└── docs/
    ├── BRIEF.md               # goals and decision log
    ├── SETUP.md               # install guide: prerequisites, macOS + Windows, troubleshooting
    └── user-journey.md        # one question, step by step, with real output
```

---

## Roadmap

| # | Milestone | Status |
|---|---|---|
| 1 | Retrieval: corpus, chunking, local embeddings, Qdrant hybrid search, CLI | ✅ |
| 2 | Local **MCP server**: 3 tools, 1 resource, 1 prompt, structured errors, MCP Inspector, `.mcp.json` | ✅ |
| 3 | **Multi-agent workflow** on Claude: routing, orchestrator-workers, parallelization, evaluator-optimizer | ✅ |
| 4 | **Reliability**: structured output, prompt caching, context management, retries/timeouts, **chaos tests** | ⏳ next |
| 5 | **Evals**: golden question set, before/after a prompt change | |
| 6 | **Claude Code** config: CLAUDE.md, subagent, hook, `.mcp.json` | |
| 7 | Architecture diagram, demo GIF, **skill-mapping** table | |

---

## License
MIT. All data is synthetic and free to reuse.
