"""Load markdown runbooks and postmortems with YAML frontmatter."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

VALID_TYPES = {"runbook", "postmortem"}


@dataclass
class Document:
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
    pass


def parse_document(path: Path) -> Document:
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
    paths = sorted(corpus_dir.rglob("*.md"))
    if not paths:
        raise CorpusError(f"No markdown files found under {corpus_dir}")
    docs = [parse_document(p) for p in paths]
    ids = [d.id for d in docs]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise CorpusError(f"Duplicate document ids: {sorted(dupes)}")
    return docs
