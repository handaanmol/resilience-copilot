"""Load and validate the knowledge base: markdown files with YAML frontmatter.

Each file in data/corpus/ starts with frontmatter such as:

    ---
    id: INC-2026-021
    type: postmortem
    title: Retry storm amplifies card-processor slowdown into full outage
    services: [payments-api, card-processor]
    ---

Input:  a folder of .md files.
Output: a list of Document objects (frontmatter fields + markdown body).
Used by: chunking.py (via cli ingest), mcp_server.py (get_document, services).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

VALID_TYPES = {"runbook", "postmortem"}


@dataclass
class Document:
    """One runbook or postmortem, as loaded from disk.

    Attributes:
        id: Unique document id, e.g. "INC-2026-021" or "RB-005".
        type: "runbook" or "postmortem".
        title: Human-readable title.
        body: Markdown body (everything after the frontmatter).
        path: File the document was read from.
        services: Services the document is about.
        severity: e.g. "SEV1" (postmortems) or "SEV1-SEV3" (runbooks), if given.
        date: Incident date, or last-reviewed date for runbooks, as a string.
        tags: Free-form keywords.
        meta: The full frontmatter (e.g. `related`, `owner`), for fields not promoted above.
    """
    id: str
    type: str  # "runbook" | "postmortem"
    title: str
    body: str
    path: Path
    services: list[str] = field(default_factory=list)
    severity: str | None = None
    date: str | None = None
    tags: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)


class CorpusError(ValueError):
    """Raised when a document is malformed or the corpus is empty/inconsistent. Message says which file and why."""
    pass


def parse_document(path: Path) -> Document:
    """Parse one markdown file into a Document.

    Args:
        path: Path to a .md file that starts with YAML frontmatter.

    Returns:
        The parsed Document.

    Raises:
        CorpusError: If frontmatter is missing, lacks id/type/title, or `type` is not runbook/postmortem.
    """
    raw = path.read_text(encoding="utf-8")
    if not raw.startswith("---"):
        raise CorpusError(f"{path.name}: missing YAML frontmatter")
    _, fm, body = raw.split("---", 2)
    meta = yaml.safe_load(fm) or {}
    for key in ("id", "type", "title"):
        if key not in meta:
            raise CorpusError(f"{path.name}: frontmatter is missing '{key}'")
    if meta["type"] not in VALID_TYPES:
        raise CorpusError(f"{path.name}: type must be one of {sorted(VALID_TYPES)}")
    date = meta.get("date") or meta.get("last_reviewed")
    return Document(
        id=str(meta["id"]),
        type=meta["type"],
        title=str(meta["title"]),
        body=body.strip(),
        path=path,
        services=[str(s) for s in meta.get("services", [])],
        severity=str(meta["severity"]) if meta.get("severity") else None,
        date=str(date) if date else None,
        tags=[str(t) for t in meta.get("tags", [])],
        meta={k: (str(v) if not isinstance(v, (list, int, float)) else v) for k, v in meta.items()},
    )


def load_corpus(corpus_dir: Path) -> list[Document]:
    """Load every .md file under a folder (recursively) and check ids are unique.

    Args:
        corpus_dir: Root folder, normally data/corpus.

    Returns:
        Documents sorted by file path.

    Raises:
        CorpusError: If no files are found, a file is invalid, or two files share an id.
    """
    paths = sorted(corpus_dir.rglob("*.md"))
    if not paths:
        raise CorpusError(f"No markdown files found under {corpus_dir}")
    docs = [parse_document(p) for p in paths]
    ids = [d.id for d in docs]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise CorpusError(f"Duplicate document ids: {sorted(dupes)}")
    return docs
