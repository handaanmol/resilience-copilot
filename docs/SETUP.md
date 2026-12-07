# Setup guide (macOS and Windows)

Everything you need to run Resilience Copilot on your own laptop, from a clean machine.
Commands are copy-paste safe: no inline comments (zsh on macOS breaks on them).

- [1. Prerequisites](#1-prerequisites)
- [2. Install on macOS](#2-install-on-macos)
- [3. Install on Windows](#3-install-on-windows)
- [4. First run (both platforms)](#4-first-run-both-platforms)
- [5. Claude API key (for the agents)](#5-claude-api-key-for-the-agents)
- [6. Verify it works](#6-verify-it-works)
- [7. Connect an MCP client](#7-connect-an-mcp-client)
- [8. Optional: Qdrant in Docker](#8-optional-qdrant-in-docker)
- [9. Configuration (environment variables)](#9-configuration-environment-variables)
- [10. Reset, update, uninstall](#10-reset-update-uninstall)
- [11. Troubleshooting](#11-troubleshooting)

---

## 1. Prerequisites

| Requirement | Needed for | macOS | Windows |
|---|---|---|---|
| OS | everything | macOS 13+ (Apple Silicon or Intel) | Windows 10 / 11 (64-bit) |
| Disk / RAM | everything | ~1 GB free, 8 GB RAM | ~1 GB free, 8 GB RAM |
| Internet | first install + first model download (~67 MB) | ✓ | ✓ |
| **git** | getting the code | Xcode Command Line Tools | Git for Windows |
| **uv** | Python + all dependencies | installer script | installer script or winget |
| Python | — | **not needed**: `uv` installs Python 3.13 for you | same |
| Docker Desktop *(optional)* | running Qdrant as a server | Docker Desktop | Docker Desktop (WSL 2) |
| Node.js 18+ | MCP Inspector (`npx`), only to inspect the MCP server | `brew install node` or nodejs.org | `winget install OpenJS.NodeJS.LTS` |
| **Claude API key** | `rc ask` (the agents). Not needed for search, MCP server or tests | console.anthropic.com | same |
| Claude Code or Claude Desktop *(optional)* | using the MCP server from Claude | see the Claude docs | same |

> Items marked with a milestone are not needed yet. This guide is updated as each milestone lands.

---

## 2. Install on macOS

Open **Terminal** and run these one at a time.

**git** (skip if `git --version` already works):
```bash
xcode-select --install
```

**uv**:
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```
Then close and reopen Terminal, and check:
```bash
uv --version
```

**Get the code**:
```bash
git clone https://github.com/handaanmol/resilience-copilot.git
cd resilience-copilot
```

Continue with [4. First run](#4-first-run-both-platforms).

---

## 3. Install on Windows

Open **PowerShell** (not Command Prompt) and run these one at a time.

**git**:
```powershell
winget install --id Git.Git -e
```

**uv**:
```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```
Then **close and reopen PowerShell** (so `PATH` picks up uv), and check:
```powershell
uv --version
```

**Get the code**:
```powershell
git clone https://github.com/handaanmol/resilience-copilot.git
cd resilience-copilot
```

Continue with [4. First run](#4-first-run-both-platforms).

---

## 4. First run (both platforms)

The commands are identical in macOS Terminal and Windows PowerShell.

**Install Python 3.13 and all dependencies into `.venv`** (reads `.python-version` and `uv.lock`):
```bash
uv sync
```

**Check the setup** (prints `[ok]` / `[FAIL]` per item; the `collection` check fails until you ingest, which is expected):
```bash
uv run rc doctor
```

**Build the search index** (first run downloads the embedding model, ~67 MB, into `.data/models`):
```bash
uv run rc ingest --recreate
```

**Ask a question**:
```bash
uv run rc search "card payments failing, processor returning 429"
```

**See every step of retrieval for one question** (explained in [user-journey.md](user-journey.md)):
```bash
uv run rc trace "x509 handshake failure"
```

---

## 5. Claude API key (for the agents)

Only `rc ask` (the multi-agent workflow) calls Claude. Search, `rc trace`, the MCP server and all tests work without a key.

**Get a key.** Sign in at https://console.anthropic.com, go to **API Keys**, and create one. Consider setting a monthly spend limit
in the console. A triage question costs a few cents, and every `rc ask` run prints its estimated cost.

**Never put the key in this repo**: not in code, `.mcp.json`, README or commits. The app reads it from the
`ANTHROPIC_API_KEY` environment variable only.

### macOS
For the current Terminal window only:
```bash
export ANTHROPIC_API_KEY="paste-your-key-here"
```
To keep it across terminals, open your shell profile in an editor and add that same line at the end, then open a new Terminal.
(Using an editor keeps the key out of your shell history.)
```bash
open -e ~/.zshrc
```

### Windows (PowerShell)
For the current window only:
```powershell
$env:ANTHROPIC_API_KEY = "paste-your-key-here"
```
To keep it: **Start**, then *Edit environment variables for your account*, then **New**. Set the name to `ANTHROPIC_API_KEY` and the value to your key.
Then open a new PowerShell window.

### Check it
```bash
uv run rc ask "what does RB-005 say?"
```
You should get a short bulleted summary of the circuit-breaker runbook citing `[RB-005]`, followed by a line like
`[lookup | 1 draft(s) | 3 Claude calls | ... | ~$0.0xxx | ...]`. Then try the full multi-agent path with the trace:
```bash
uv run rc ask "payments slow, card processor returning 429" --trace
```

### Runs, audit log and resuming
Every `rc ask` prints a run id and saves `.data/runs/<run_id>/` (checkpoints + `trace.json` audit log).
List recent runs:
```bash
uv run rc runs
```
If a run fails or times out, the error prints the exact resume command, for example:
```bash
uv run rc ask --resume 20261206-214512-ab12cd
```
Finished stages are loaded from checkpoints; only the remaining ones call Claude.

### Measure cost and speed (optional)
`rc bench` runs 3 fixed questions through the agents and saves the numbers (~$0.10–0.20 per run):
```bash
uv run rc bench --label baseline --baseline
uv run rc bench --label optimized
uv run rc bench --compare bench/results/baseline.json bench/results/optimized.json
```

---

## 6. Verify it works

| Check | Command | Expected |
|---|---|---|
| Setup | `uv run rc doctor` | five `[ok]` lines and `All good.` |
| Index | `uv run rc ingest --recreate` | `12 documents -> 77 chunks` and `Done: 77 chunks` |
| Search | `uv run rc compare "x509 handshake failure"` | `RB-001/Step 2: Check upstream TLS and auth errors` first in all three rows |
| Tests | `uv run pytest` | `42 passed` (offline; no model download or API key needed) |
| Retrieval eval | `uv run rc eval` | a table with hit@3 / recall@5 / MRR for dense, sparse, hybrid |
| Agents | `uv run rc ask "what does RB-005 say?"` | a cited summary of RB-005 and a cost line (needs the API key) |
| MCP server | `npx @modelcontextprotocol/inspector uv run rc-mcp` | Inspector opens; *Tools* lists `search_knowledge_base`, `get_document`, `add_note` |

---

## 7. Connect an MCP client

The MCP server (`rc-mcp`) is started **by the client**, which talks to it over stdin/stdout. Build the index first (`uv run rc ingest --recreate`).

### MCP Inspector (see and click every tool)
Needs Node.js 18+. macOS:
```bash
brew install node
```
Windows:
```powershell
winget install OpenJS.NodeJS.LTS
```
Then, from the repo folder (both platforms):
```bash
npx @modelcontextprotocol/inspector uv run rc-mcp
```
A browser tab opens. Click **Connect**, then:
- **Tools**: pick `search_knowledge_base`, type a query, and press *Run Tool*. Try `doc_id = INC-2026-999` in `get_document` to see a structured error.
- **Resources**: `kb://services`
- **Prompts**: `triage_incident`

### Claude Code
The repo ships `.mcp.json`, so open Claude Code **in the repo folder** and approve the `resilience-copilot` server when asked. Check it with:
```bash
claude mcp list
```
Then ask, for example: *"Have we seen a retry storm before? Use the resilience-copilot tools."*

The repo also configures Claude Code for you (`.claude/`):
- **Subagent `incident-triager`**: Claude delegates live-symptom questions to it. Run `/agents` to see it.
- **Hooks**: edits to `data/corpus/postmortems/` are blocked (use `add_note`), and any Python edit is checked for docstrings.
  Hooks run `python3`; on Windows, if only `python` exists, edit the two commands in `.claude/settings.json`.
- **Permissions**: the read-only MCP tools are allowed; `add_note` asks first.

### Claude Desktop
Edit the config file and add the server with the **absolute path** to your clone (Desktop doesn't start in the repo folder).

macOS file: `~/Library/Application Support/Claude/claude_desktop_config.json`
```json
{
  "mcpServers": {
    "resilience-copilot": {
      "command": "uv",
      "args": ["run", "--directory", "/Users/YOU/path/to/resilience-copilot", "rc-mcp"]
    }
  }
}
```
Windows file: `%APPDATA%\Claude\claude_desktop_config.json`
```json
{
  "mcpServers": {
    "resilience-copilot": {
      "command": "uv",
      "args": ["run", "--directory", "C:\\Users\\YOU\\path\\to\\resilience-copilot", "rc-mcp"]
    }
  }
}
```
Restart Claude Desktop. If `uv` isn't found, put the full path to `uv` in `command` (macOS: run `which uv`; Windows: run `where.exe uv`).

---

## 8. Optional: Qdrant in Docker

By default Qdrant runs **embedded** inside the Python process (no Docker), storing data in `.data/qdrant`.
Embedded mode allows **one process at a time**. Use the Docker server when two things need the index at once
(for example the MCP server and `rc ingest`), or to see the Qdrant dashboard.

Start it:
```bash
docker compose up -d
```

Point the project at it. macOS:
```bash
export RC_QDRANT_URL=http://localhost:6333
```
Windows PowerShell:
```powershell
$env:RC_QDRANT_URL = "http://localhost:6333"
```

Build the index in the server, then open the dashboard at http://localhost:6333/dashboard:
```bash
uv run rc ingest --recreate
```

Stop it:
```bash
docker compose down
```

---

## 9. Configuration (environment variables)

None are required. Defaults work out of the box.

| Variable | Default | Purpose |
|---|---|---|
| `RC_EMBEDDER` | `fastembed` | `hash` = offline embedder (no download, low quality; used by tests) |
| `RC_DENSE_MODEL` | `BAAI/bge-small-en-v1.5` | any fastembed text model |
| `RC_MODEL_CACHE` | `.data/models` | where the model is stored |
| `RC_QDRANT_URL` | *(unset)* | use a Qdrant server, e.g. `http://localhost:6333` |
| `RC_QDRANT_PATH` | `.data/qdrant` | folder for embedded Qdrant |
| `RC_COLLECTION` | `resilience_kb` | collection name |
| `RC_CHUNK_TOKENS` / `RC_CHUNK_OVERLAP` | `350` / `50` | chunk size and overlap |
| `RC_CORPUS_DIR` | `data/corpus` | where documents are read from |
| `RC_NOTES_PATH` | `data/notes/notes.jsonl` | where `add_note` writes |
| `ANTHROPIC_API_KEY` | *(unset)* | your Claude API key, needed by `rc ask` / `rc bench` only. Never commit it. |
| `RC_DEADLINE_S` | `180` | time limit for one question (then: error + resumable checkpoints) |
| `RC_TOOL_TIMEOUT_S` | `30` | timeout for each MCP tool request |
| `RC_RUNS_DIR` | `.data/runs` | run folders (checkpoints + audit logs) |
| `RC_CACHE` / `RC_TRIM` / `RC_DOC_CACHE` | `1` | prompt caching / trimmed retriever context / shared documents (`0` disables, for benchmarking) |
| `RC_PLANNER` | `v2` | orchestrator prompt version (`v1` = original) |

**For the current terminal only.** macOS:
```bash
export RC_EMBEDDER=hash
```
Windows PowerShell:
```powershell
$env:RC_EMBEDDER = "hash"
```

**Permanently.** macOS (zsh):
```bash
echo 'export RC_EMBEDDER=hash' >> ~/.zshrc
```
Windows (takes effect in new PowerShell windows):
```powershell
setx RC_EMBEDDER hash
```

---

## 10. Reset, update, uninstall

**Rebuild the index from scratch.** macOS:
```bash
rm -rf .data/qdrant
uv run rc ingest --recreate
```
Windows:
```powershell
Remove-Item -Recurse -Force .data\qdrant
uv run rc ingest --recreate
```

**Rebuild the Python environment.** macOS:
```bash
rm -rf .venv
uv sync
```
Windows:
```powershell
Remove-Item -Recurse -Force .venv
uv sync
```

**Update to the latest code**:
```bash
git pull
uv sync
uv run rc ingest --recreate
```

**Uninstall**: delete the `resilience-copilot` folder. Everything (Python packages, model, index) lives inside it.
To remove uv itself, see the uv docs.

---

## 11. Troubleshooting

Run `uv run rc doctor` first. It names the failing piece.

| Symptom | Cause and fix |
|---|---|
| `[FAIL] collection: Collection 'resilience_kb' does not exist` | The index hasn't been built yet, which is normal before the first ingest. Run `uv run rc ingest --recreate` and read its output. |
| `onnxruntime ... doesn't have a ... wheel for the current platform` | Python too new. The repo pins 3.13 via `.python-version`; run `uv python pin 3.13`, then `uv sync`. |
| `Could not load embedding model` | No access to Hugging Face (proxy/VPN/offline). Fix the network, or run `RC_EMBEDDER=hash` (low quality, offline). |
| `another rc process ... is using the embedded Qdrant folder` | Embedded Qdrant allows one process. Close the other one, or use [Docker](#8-optional-qdrant-in-docker). |
| macOS: `ModuleNotFoundError: No module named 'resilience_copilot'` | Python 3.13 skips `.pth` files that macOS flags as hidden. Run `chflags nohidden .venv/lib/python3.13/site-packages/*.pth`, or rebuild with `rm -rf .venv` then `uv sync`. |
| macOS zsh: `unknown revision or path` or odd errors mentioning `#` | A pasted command had a trailing `# comment`. zsh doesn't treat it as a comment; remove it, or run `setopt interactivecomments`. |
| Windows: `uv` not recognized | Open a new PowerShell window after installing uv. |
| Windows: `running scripts is disabled on this system` | Use the exact uv install command above (it includes `-ExecutionPolicy ByPass`). |
| MCP tool returns `BACKEND_UNAVAILABLE ... locked by another process` | `rc ingest` (or another `rc` command) is using embedded Qdrant at that moment. Retry when it finishes, or use [Docker](#8-optional-qdrant-in-docker). |
| MCP tool returns `INDEX_NOT_READY` | Run `uv run rc ingest --recreate`, then retry the tool. |
| Claude Desktop: server fails to start / `spawn uv ENOENT` | Desktop can't find `uv` on its PATH. Use the full path to `uv` in `command`. |
| MCP Inspector: `npx` not found | Install Node.js 18+ (see above) and open a new terminal. |
| `rc ask`: `ANTHROPIC_API_KEY is not set` | Set the key ([section 5](#5-claude-api-key-for-the-agents)) in **this** terminal, or open a new terminal after setting it permanently. |
| `rc ask`: `AuthenticationError` / `invalid x-api-key` | The key is wrong or revoked. Create a new one in the console. |
| `rc ask`: `RateLimitError` / `overloaded` | The SDK already retried 3 times with backoff. Wait a minute and retry, or check your console limits. |
| `rc ask`: `NotFoundError` mentioning a model | The model id isn't available to your account. Model ids are in `src/resilience_copilot/agents/llm.py`. |
| `rc ask`: `Question timed out after 180s ... resume with: uv run rc ask --resume <id>` | Run the printed command. Finished stages are reused. Raise the limit with `RC_DEADLINE_S` if your network is slow. |
| Answer says `knowledge base is unavailable` | The MCP server couldn't be reached or timed out. Run `uv run rc doctor`, then retry. |
| Answer ends with `Partial answer: retriever ... failed` | One research worker failed; the answer uses the others. The details are in `.data/runs/<run_id>/trace.json`. |
| Windows: first `uv sync` is slow | Antivirus scanning new files. It's a one-off; later runs are fast. |
