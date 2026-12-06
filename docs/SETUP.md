# Setup guide (macOS and Windows)

Everything you need to run Resilience Copilot on your own laptop, from a clean machine.
Commands are copy-paste safe: no inline comments (zsh on macOS breaks on them).

- [1. Prerequisites](#1-prerequisites)
- [2. Install on macOS](#2-install-on-macos)
- [3. Install on Windows](#3-install-on-windows)
- [4. First run (both platforms)](#4-first-run-both-platforms)
- [5. Verify it works](#5-verify-it-works)
- [6. Connect an MCP client](#6-connect-an-mcp-client)
- [7. Optional: Qdrant in Docker](#7-optional-qdrant-in-docker)
- [8. Configuration (environment variables)](#8-configuration-environment-variables)
- [9. Reset, update, uninstall](#9-reset-update-uninstall)
- [10. Troubleshooting](#10-troubleshooting)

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
| Claude API key *(milestone 3)* | agents calling Claude | console.anthropic.com | same |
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

## 5. Verify it works

| Check | Command | Expected |
|---|---|---|
| Setup | `uv run rc doctor` | five `[ok]` lines and `All good.` |
| Index | `uv run rc ingest --recreate` | `12 documents -> 77 chunks` and `Done: 77 chunks` |
| Search | `uv run rc compare "x509 handshake failure"` | `RB-001/Step 2: Check upstream TLS and auth errors` first in all three rows |
| Tests | `uv run pytest` | `21 passed` (offline; no model download needed) |
| MCP server | `npx @modelcontextprotocol/inspector uv run rc-mcp` | Inspector opens; *Tools* lists `search_knowledge_base`, `get_document`, `add_note` |

---

## 6. Connect an MCP client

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

## 7. Optional: Qdrant in Docker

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

## 8. Configuration (environment variables)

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

## 9. Reset, update, uninstall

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

## 10. Troubleshooting

Run `uv run rc doctor` first. It names the failing piece.

| Symptom | Cause and fix |
|---|---|
| `[FAIL] collection: Collection 'resilience_kb' does not exist` | The index hasn't been built yet, which is normal before the first ingest. Run `uv run rc ingest --recreate` and read its output. |
| `onnxruntime ... doesn't have a ... wheel for the current platform` | Python too new. The repo pins 3.13 via `.python-version`; run `uv python pin 3.13`, then `uv sync`. |
| `Could not load embedding model` | No access to Hugging Face (proxy/VPN/offline). Fix the network, or run `RC_EMBEDDER=hash` (low quality, offline). |
| `another rc process ... is using the embedded Qdrant folder` | Embedded Qdrant allows one process. Close the other one, or use [Docker](#7-optional-qdrant-in-docker). |
| macOS: `ModuleNotFoundError: No module named 'resilience_copilot'` | Python 3.13 skips `.pth` files that macOS flags as hidden. Run `chflags nohidden .venv/lib/python3.13/site-packages/*.pth`, or rebuild with `rm -rf .venv` then `uv sync`. |
| macOS zsh: `unknown revision or path` or odd errors mentioning `#` | A pasted command had a trailing `# comment`. zsh doesn't treat it as a comment; remove it, or run `setopt interactivecomments`. |
| Windows: `uv` not recognized | Open a new PowerShell window after installing uv. |
| Windows: `running scripts is disabled on this system` | Use the exact uv install command above (it includes `-ExecutionPolicy ByPass`). |
| MCP tool returns `BACKEND_UNAVAILABLE ... locked by another process` | `rc ingest` (or another `rc` command) is using embedded Qdrant at that moment. Retry when it finishes, or use [Docker](#7-optional-qdrant-in-docker). |
| MCP tool returns `INDEX_NOT_READY` | Run `uv run rc ingest --recreate`, then retry the tool. |
| Claude Desktop: server fails to start / `spawn uv ENOENT` | Desktop can't find `uv` on its PATH. Use the full path to `uv` in `command`. |
| MCP Inspector: `npx` not found | Install Node.js 18+ (see above) and open a new terminal. |
| Windows: first `uv sync` is slow | Antivirus scanning new files. It's a one-off; later runs are fast. |
