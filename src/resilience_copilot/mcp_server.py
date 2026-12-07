"""Local MCP server: exposes the knowledge base to any MCP client (Claude Code, MCP Inspector, our agents).

Run:  uv run rc-mcp   (stdio transport: the client starts this process and talks JSON-RPC over stdin/stdout)

Exposes:
    tools      search_knowledge_base, get_document (read-only), add_note (writes notes.jsonl)
    resource   kb://services  (valid service names)
    prompt     triage_incident (user-invoked template; a slash command in Claude Code)

Design rules:
- Tool `description=` (in the decorator) is what the MODEL reads; docstrings are developer documentation.
- Inputs are typed and constrained (lengths, patterns, enums) so the JSON schema states what is valid.
- Failures are structured tool errors (ToolError -> is_error=true) with JSON the model can act on:
  {"error_code": ..., "message": ..., "hint": ...}. The SDK prefixes "Error executing tool <name>: ".
- Embedded Qdrant is opened per call and closed right after, so `rc ingest` can run while the server is
  idle. The embedding model is loaded once and cached.
- Nothing may print to stdout: stdout IS the protocol channel.
"""

from __future__ import annotations

import difflib
import json
import os
import threading
import uuid
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .chunking import split_sections
from .config import REPO_ROOT, get_settings
from .corpus import CorpusError, Document, load_corpus
from .embeddings import EmbedderError, get_embedder
from .store import Store, StoreError

DOC_ID_PATTERN = r"^(INC-\d{4}-\d{3}|RB-\d{3})$"

mcp = MCPServer(
    name="resilience-copilot",
    version="0.2.0",
    instructions=(
        "Knowledge base of Acme Pay runbooks (RB-xxx: what to do) and incident postmortems "
        "(INC-yyyy-nnn: what happened before). Start with search_knowledge_base, then call get_document "
        "for the full text of the best hits. Always cite document ids in answers."
    ),
)


# ---------------------------------------------------------------- errors
class ErrorCode:
    """Error codes returned to the model inside tool errors.

    INVALID_INPUT: arguments passed the schema but are wrong (e.g. unknown service).
    NOT_FOUND: no document with that id; the hint lists the closest ids.
    INDEX_NOT_READY: the Qdrant collection is missing or built with another embedder.
    BACKEND_UNAVAILABLE: model, corpus or Qdrant can't be reached or is locked.
    """
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    INDEX_NOT_READY = "INDEX_NOT_READY"
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"


def _fail(code: str, message: str, hint: str) -> ToolError:
    """Build a ToolError whose message is JSON, so the model can parse it and act.

    Args:
        code: One of ErrorCode.
        message: What went wrong, one sentence.
        hint: What to do next, one sentence.

    Returns:
        A ToolError to `raise`.
    """
    return ToolError(json.dumps({"error_code": code, "message": message, "hint": hint}))


# ---------------------------------------------------------------- shared state
# Embedded Qdrant can be opened by only ONE client at a time, even inside one process. Parallel tool calls
# (e.g. three retriever agents searching at once) must take turns. Each search takes ~20 ms, so queueing is
# cheap; without this lock, concurrent calls failed with "already accessed by another instance".
_STORE_LOCK = threading.Lock()

@lru_cache(maxsize=4)
def _embedder(kind: str, model: str, cache: str):
    """Load the embedder once per process and reuse it (the model is the slow part).

    Args:
        kind: RC_EMBEDDER value.
        model: Dense model name.
        cache: Model cache folder.

    Returns:
        The cached Embedder.
    """
    return get_embedder(kind, model, cache)  # loaded once per process; it is the slow part


def _documents() -> dict[str, Document]:
    """Load all documents from the corpus, keyed by id.

    Returns:
        {doc_id: Document}.

    Raises:
        ToolError: BACKEND_UNAVAILABLE if the corpus can't be loaded.
    """
    try:
        return {d.id: d for d in load_corpus(get_settings().corpus_dir)}
    except CorpusError as e:
        raise _fail(ErrorCode.BACKEND_UNAVAILABLE, str(e), "Check RC_CORPUS_DIR points at data/corpus.")


def _notes_path() -> Path:
    """Where notes are stored: RC_NOTES_PATH, or data/notes/notes.jsonl in the repo.

    Returns:
        Path to the JSONL file (may not exist yet).
    """
    raw = os.environ.get("RC_NOTES_PATH")
    return Path(raw) if raw else REPO_ROOT / "data" / "notes" / "notes.jsonl"


def _open_store() -> Store:
    """Open a Store for one tool call, translating failures into tool errors.

    Returns:
        An open Store; the caller must close() it.

    Raises:
        ToolError: BACKEND_UNAVAILABLE if the model can't load, the embedded folder is locked, or the
            Qdrant server is unreachable.
    """
    s = get_settings()
    try:
        embedder = _embedder(s.embedder, s.dense_model, str(s.model_cache))
        return Store(s, embedder)
    except EmbedderError as e:
        raise _fail(ErrorCode.BACKEND_UNAVAILABLE, str(e), "Fix the network or set RC_EMBEDDER=hash.")
    except RuntimeError as e:
        if "already accessed by another instance" in str(e):
            raise _fail(
                ErrorCode.BACKEND_UNAVAILABLE,
                "The embedded Qdrant index is locked by another process (for example `rc ingest`).",
                "Retry in a few seconds, or run Qdrant in Docker (docs/SETUP.md, 'Optional: Qdrant in Docker').",
            )
        raise
    except Exception as e:  # e.g. Qdrant server (RC_QDRANT_URL) not reachable
        raise _fail(ErrorCode.BACKEND_UNAVAILABLE, f"Cannot open the vector store: {e}",
                    "If RC_QDRANT_URL is set, check `docker compose ps`.")


def _known_services() -> list[str]:
    """All service names mentioned in the corpus.

    Returns:
        Sorted list of service names.
    """
    return sorted({svc for d in _documents().values() for svc in d.services})


def _closest_ids(doc_id: str) -> list[str]:
    """Suggest existing ids that look like a mistyped one.

    Args:
        doc_id: The id the model asked for.

    Returns:
        Up to 3 similar ids, best first.
    """
    return difflib.get_close_matches(doc_id.upper(), list(_documents()), n=3, cutoff=0.5)


# ---------------------------------------------------------------- output models (become output schemas)
class Hit(BaseModel):
    """One matching section from search_knowledge_base."""
    doc_id: str
    doc_type: Literal["runbook", "postmortem"]
    title: str
    section: str
    services: list[str]
    severity: str | None
    score: float = Field(description="Fused rank score; compare within one result list only.")
    text: str


class SearchResult(BaseModel):
    """Result of search_knowledge_base: the query, applied filters, hits and optional guidance."""
    query: str
    filters: dict[str, str]
    results: list[Hit]
    note: str | None = Field(default=None, description="Guidance when results are empty or weak.")


class Section(BaseModel):
    """One section (heading + text) of a document."""
    heading: str
    text: str


class NoteOut(BaseModel):
    """A note attached to a document, as stored and returned."""
    note_id: str
    doc_id: str
    author: str
    created_at: str
    note: str


class DocumentOut(BaseModel):
    """Result of get_document: metadata, sections, related document ids and notes."""
    doc_id: str
    doc_type: Literal["runbook", "postmortem"]
    title: str
    services: list[str]
    severity: str | None
    date: str | None
    tags: list[str]
    related: list[str] = Field(description="Linked runbooks/incidents: follow these with get_document.")
    sections: list[Section]
    notes: list[NoteOut]


# ---------------------------------------------------------------- tools
@mcp.tool(
    title="Search runbooks and postmortems",
    description=(
        "Hybrid (meaning + keyword) search over Acme Pay runbooks and incident postmortems. "
        "Returns the best-matching SECTIONS (not whole documents), each with its doc_id. "
        "Use it first for any on-call question; then call get_document on the most relevant doc_ids."
    ),
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
def search_knowledge_base(
    query: Annotated[str, Field(min_length=3, max_length=500,
                                description="Symptoms, error messages or a question, in plain words. "
                                            "Exact error strings (e.g. 'x509', 'CrashLoopBackOff') help.")],
    doc_type: Annotated[Literal["any", "runbook", "postmortem"],
                        Field(description="'runbook' = what to do now; 'postmortem' = what happened before.")] = "any",
    service: Annotated[str | None, Field(description="Only documents about this service, e.g. 'payments-api'. "
                                                     "See resource kb://services for valid names.")] = None,
    k: Annotated[int, Field(ge=1, le=10, description="How many sections to return.")] = 5,
) -> SearchResult:
    """Tool: hybrid search over runbooks and postmortems.

    Args:
        query: 3-500 chars; symptoms, error strings or a question.
        doc_type: "any" (default), "runbook" or "postmortem".
        service: Optional service filter; must be a known service.
        k: 1-10 results (default 5).

    Returns:
        SearchResult with up to k hits (best first); `note` is set when there are no hits.

    Raises:
        ToolError: INVALID_INPUT (unknown service), INDEX_NOT_READY (no index), BACKEND_UNAVAILABLE.
    """
    if service is not None and service not in _known_services():
        raise _fail(ErrorCode.INVALID_INPUT, f"Unknown service '{service}'.",
                    f"Valid services: {', '.join(_known_services())}. Or omit 'service'.")
    with _STORE_LOCK:
        store = _open_store()
        try:
            hits = store.search(query, k=k, mode="hybrid",
                                doc_type=None if doc_type == "any" else doc_type, service=service)
        except StoreError as e:
            code = (ErrorCode.INDEX_NOT_READY if "does not exist" in str(e) or "dims" in str(e)
                    else ErrorCode.INVALID_INPUT)
            raise _fail(code, str(e), "Run `uv run rc ingest --recreate`, then retry."
                        if code == ErrorCode.INDEX_NOT_READY else "Rephrase the query.")
        finally:
            store.close()
    filters = {k_: v for k_, v in {"doc_type": doc_type, "service": service}.items() if v and v != "any"}
    note = None
    if not hits:
        note = "No matches. Try broader words, remove filters, or search for the error message itself."
    return SearchResult(
        query=query, filters=filters, note=note,
        results=[Hit(doc_id=h.doc_id, doc_type=h.doc_type, title=h.title, section=h.section,
                     services=h.services, severity=h.severity, score=round(h.score, 4), text=h.text) for h in hits],
    )


@mcp.tool(
    title="Get a full runbook or postmortem",
    description=(
        "Full text of one runbook or postmortem, split into sections, plus metadata, linked documents "
        "('related': follow them with get_document) and any notes. Use after search_knowledge_base "
        "when a hit looks relevant and you need the whole document."
    ),
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
def get_document(
    doc_id: Annotated[str, Field(pattern=DOC_ID_PATTERN,
                                 description="Document id: 'INC-YYYY-NNN' for incidents, 'RB-NNN' for runbooks.")],
) -> DocumentOut:
    """Tool: one full document, split into sections, with related ids and notes.

    `related` combines the document's own `related` frontmatter with reverse links (runbooks that list it).

    Args:
        doc_id: Must match INC-YYYY-NNN or RB-NNN (enforced by the schema).

    Returns:
        DocumentOut.

    Raises:
        ToolError: NOT_FOUND with the closest ids as a hint.
    """
    docs = _documents()
    doc = docs.get(doc_id)
    if doc is None:
        close = _closest_ids(doc_id)
        raise _fail(ErrorCode.NOT_FOUND, f"No document {doc_id}.",
                    (f"Closest ids: {', '.join(close)}. " if close else "") + "Use search_knowledge_base to find ids.")
    related = list(doc.meta.get("related", []) or [])
    # reverse links: runbooks that list this incident as related
    related += [d.id for d in docs.values() if doc.id in (d.meta.get("related") or []) and d.id not in related]
    return DocumentOut(
        doc_id=doc.id, doc_type=doc.type, title=doc.title, services=doc.services, severity=doc.severity,
        date=doc.date, tags=doc.tags, related=related,
        sections=[Section(heading=h, text=t) for h, t in split_sections(doc.body)],
        notes=[n for n in _read_notes() if n.doc_id == doc.id],
    )


@mcp.tool(
    title="Add a note to a document",
    description=(
        "Append a note to a runbook or postmortem (stored separately; documents are never edited). "
        "Use when you find something worth remembering: a step that was wrong, a new related incident, a fix."
    ),
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                idempotent_hint=False, open_world_hint=False),
)
def add_note(
    doc_id: Annotated[str, Field(pattern=DOC_ID_PATTERN, description="Document the note is about.")],
    note: Annotated[str, Field(min_length=1, max_length=2000,
                               description="The note: an observation, a correction, or a link to a new incident.")],
    author: Annotated[str, Field(min_length=1, max_length=64, description="Who wrote it, e.g. 'agent' or a name.")] = "agent",
) -> NoteOut:
    """Tool: append a note about a document to the notes JSONL file (documents are never edited).

    Args:
        doc_id: Existing document id.
        note: 1-2000 chars.
        author: Who wrote it (default "agent").

    Returns:
        The stored NoteOut (with generated note_id and UTC timestamp).

    Raises:
        ToolError: NOT_FOUND if the document doesn't exist (nothing is written).
    """
    if doc_id not in _documents():
        close = _closest_ids(doc_id)
        raise _fail(ErrorCode.NOT_FOUND, f"No document {doc_id}; note not saved.",
                    (f"Closest ids: {', '.join(close)}." if close else "Use search_knowledge_base to find ids."))
    out = NoteOut(note_id=uuid.uuid4().hex[:12], doc_id=doc_id, author=author,
                  created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), note=note.strip())
    path = _notes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(out.model_dump_json() + "\n")
    return out


def _read_notes() -> list[NoteOut]:
    """Read all notes from the JSONL file, skipping corrupt lines.

    Returns:
        Notes in file order; empty if the file doesn't exist.
    """
    path = _notes_path()
    if not path.exists():
        return []
    notes = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                notes.append(NoteOut.model_validate_json(line))
            except ValueError:
                continue  # one corrupt line must not break every get_document call
    return notes


# ---------------------------------------------------------------- resource
@mcp.resource("kb://services", name="services", title="Known services",
              description="Valid service names (for the 'service' filter) with how many documents mention each.",
              mime_type="application/json")
def services_resource() -> str:
    """Resource kb://services: valid service names with document counts.

    Returns:
        JSON string: {"services": [{"name": ..., "documents": n}, ...]}.
    """
    counts = Counter(svc for d in _documents().values() for svc in d.services)
    return json.dumps({"services": [{"name": n, "documents": c} for n, c in sorted(counts.items())]}, indent=2)


# ---------------------------------------------------------------- prompt
@mcp.prompt(
    title="Triage an incident",
    description="Investigate live symptoms: find similar past incidents and the runbook steps to follow now.",
)
def triage_incident(symptoms: str, service: str = "") -> str:
    """Prompt template: investigate live symptoms with the tools and answer in three parts.

    Args:
        symptoms: What the user sees (errors, alerts, behaviour).
        service: Optional service name to focus on.

    Returns:
        The prompt text sent to the model as a user message.
    """
    scope = f" on {service}" if service else ""
    return (
        f"I'm on call. Symptoms{scope}: {symptoms}\n\n"
        "1. Use search_knowledge_base with the symptoms (and exact error strings if any).\n"
        "2. Call get_document for the most relevant postmortem and runbook.\n"
        "3. Answer in three parts: (a) have we seen this before? cite INC ids; "
        "(b) what to do now: numbered runbook steps, cite RB ids; (c) what to check first.\n"
        "If nothing matches, say so plainly. Do not invent steps."
    )


def main() -> None:
    """Entry point for `rc-mcp`: run the server on stdio until the client disconnects."""
    mcp.run()  # stdio


if __name__ == "__main__":
    main()
