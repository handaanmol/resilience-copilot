# Resilience Copilot

**A local agentic AI pilot for on-call engineers: _"Have we seen this before, and what do I do now?"_**

Resilience Copilot answers reliability questions from runbooks and incident postmortems. It is built from the core
pieces of building with Claude (retrieval, an MCP server, multi-agent patterns, structured output, prompt caching,
evals and Claude Code configuration) and then broken on purpose with chaos tests, because that is how you find out
whether an agent is actually reliable.

- Runs on **macOS and Windows** (Linux too). One package manager: [`uv`](https://docs.astral.sh/uv/).
- **Local by default**: the vector database and the embedding model run on your laptop. The only external call is the Claude API (from milestone 3).
- **Synthetic data**: all runbooks and postmortems describe a fictional company, *Acme Pay*. They are modelled on well-known public failure patterns, and none of them is a real incident.

> **Status:** built in public, one milestone at a time. ✅ Milestone 1 (retrieval) is done. See the [roadmap](#roadmap).

---

## Contents
- [How it works](#how-it-works)
- [Components](#components)
- [Quick start (macOS / Windows)](#quick-start)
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

Coming next: an **MCP server** exposes this search as tools, and a **multi-agent workflow** on Claude uses those tools to answer and cite.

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

### 7. Tests: `tests/`
Offline pytest suite: the hash embedder plus a temporary embedded Qdrant. It covers corpus validation, chunk sizes, exact-token search, hybrid retrieval, filters and failure modes (empty query, stop-word-only query).

---

## Quick start

### Prerequisites
| | macOS | Windows |
|---|---|---|
| **uv** (installs Python for you) | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 \| iex"` |
| **git** | `xcode-select --install` | [git-scm.com](https://git-scm.com/download/win) |
| Docker *(optional)* | Docker Desktop | Docker Desktop |

You do **not** need to install Python yourself. `uv` reads `.python-version` and fetches Python 3.13.

### Run it
The commands are the same on macOS (Terminal) and Windows (PowerShell). `uv sync` creates `.venv` with Python 3.13 and all dependencies; `rc doctor` checks the setup; the first `rc ingest` downloads the embedding model (~67 MB).

```bash
git clone https://github.com/handaanmol/resilience-copilot.git
cd resilience-copilot
uv sync
uv run rc doctor
uv run rc ingest --recreate
uv run rc search "card payments failing, processor returning 429"
uv run rc compare "x509 handshake failure"
uv run pytest
```

Expected output of `rc ingest`:
```
-> 12 documents -> 77 chunks
...
Done: 77 chunks in ~5s
```

---

## Commands

| Command | What it does |
|---|---|
| `uv run rc doctor` | Checks Python version, corpus, Qdrant, embedder and collection; prints `[ok]`/`[FAIL]` per item |
| `uv run rc ingest [--recreate]` | Load → chunk → embed → upsert into Qdrant. `--recreate` rebuilds the collection |
| `uv run rc search "q" [-k 5] [--mode hybrid\|dense\|sparse] [--type runbook\|postmortem] [--service NAME]` | Search, with snippets |
| `uv run rc compare "q"` | Same query in dense, sparse and hybrid mode side by side; the easiest way to *see* why hybrid wins |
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

Run `uv run rc doctor` first. It names the failing piece.

| Symptom | Cause and fix |
|---|---|
| `Collection 'resilience_kb' does not exist` | The index hasn't been built (or ingest failed). Run `uv run rc ingest --recreate` and read its output. |
| `onnxruntime ... doesn't have a ... wheel for the current platform` | Python too new. The repo pins 3.13 via `.python-version`; make sure you didn't override it (`uv python pin 3.13`). |
| `Could not load embedding model` | No access to Hugging Face (proxy or offline). Fix the network, or use `RC_EMBEDDER=hash` for a low-quality offline run. |
| `another rc process ... is using the embedded Qdrant folder` | Embedded Qdrant allows one process. Close the other one, or use the Docker server. |
| Windows: `uv` not found after install | Open a new PowerShell window so `PATH` refreshes. |
| macOS: `ModuleNotFoundError: No module named 'resilience_copilot'` | Python 3.13 skips `.pth` files that macOS marks as hidden, so the editable install is ignored. Run `chflags nohidden .venv/lib/python3.13/site-packages/*.pth`, or rebuild: `rm -rf .venv && uv sync`. |
| zsh: `unknown revision or path` / errors on `#` | zsh treats `#` in typed commands as text. Don't paste trailing comments, or run `setopt interactivecomments`. |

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
├── data/corpus/
│   ├── runbooks/              # RB-001 … RB-006
│   └── postmortems/           # INC-2026-014 … INC-2026-042
├── src/resilience_copilot/
│   ├── config.py              # settings from env vars
│   ├── corpus.py              # load + validate markdown/frontmatter
│   ├── chunking.py            # heading-aware chunks + contextual header
│   ├── embeddings.py          # fastembed or offline hash embedder
│   ├── sparse.py              # BM25 sparse vectors
│   ├── store.py               # Qdrant: hybrid search, filters, clear errors
│   └── cli.py                 # `rc` command
├── tests/                     # offline pytest suite
└── docs/
    ├── BRIEF.md               # goals and decision log
    └── user-journey.md        # one question, step by step, with real output
```

---

## Roadmap

| # | Milestone | Status |
|---|---|---|
| 1 | Retrieval: corpus, chunking, local embeddings, Qdrant hybrid search, CLI | ✅ |
| 2 | Local **MCP server** (`search_runbooks`, `get_incident`, `add_note`), MCP Inspector, `.mcp.json` | ⏳ next |
| 3 | **Multi-agent workflow** on Claude: router, orchestrator-workers, evaluator-optimizer | |
| 4 | **Reliability**: structured output, prompt caching, context management, retries/timeouts, **chaos tests** | |
| 5 | **Evals**: golden question set, before/after a prompt change | |
| 6 | **Claude Code** config: CLAUDE.md, subagent, hook, `.mcp.json` | |
| 7 | Architecture diagram, demo GIF, **skill-mapping** table | |

---

## License
MIT. All data is synthetic and free to reuse.
