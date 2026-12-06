"""Heading-aware chunking.

Why this shape (article note):
- Runbooks and postmortems are already structured by headings ("Root cause", "Step 2").
  A section is the unit a human would quote, so we split on `##` headings first.
- Only sections longer than `max_tokens` are split further, on paragraph boundaries,
  with a small overlap so a step list is not cut mid-thought.
- Each chunk is embedded with a short *contextual header* (doc type, id, title, services,
  section). A chunk that just says "Restart one region at a time" is useless without
  knowing it belongs to RB-003 certificate rotation; the header fixes that.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .corpus import Document

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_DISCLAIMER = re.compile(r"^>\s*Synthetic (postmortem|runbook)", re.IGNORECASE)


def estimate_tokens(text: str) -> int:
    """Cheap estimate (~1.3 tokens per English word). Good enough for chunk sizing."""
    return int(len(text.split()) * 1.3) + 1


@dataclass
class Chunk:
    doc_id: str
    doc_type: str
    title: str
    section: str
    chunk_index: int
    text: str  # what we show and give to the model
    embed_text: str  # header + text: what we embed
    services: list[str]
    severity: str | None
    date: str | None
    tags: list[str]
    source_path: str

    @property
    def point_key(self) -> str:
        return f"{self.doc_id}#{self.chunk_index}"


def split_sections(body: str) -> list[tuple[str, str]]:
    """Return (section_title, section_text) pairs, split on level-1/2 headings.
    Deeper headings stay inside their parent section."""
    sections: list[tuple[str, list[str]]] = [("Overview", [])]
    for line in body.splitlines():
        if _DISCLAIMER.match(line.strip()):
            continue
        m = _HEADING.match(line)
        if m and len(m.group(1)) <= 2:
            if len(m.group(1)) == 1:  # document title: content under it is the overview
                continue
            sections.append((m.group(2).strip(), []))
        else:
            sections[-1][1].append(line)
    out = []
    for title, lines in sections:
        text = "\n".join(lines).strip()
        if text:
            out.append((title, text))
    return out


def _split_long(text: str, max_tokens: int, overlap_tokens: int) -> list[str]:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    # A single giant paragraph: fall back to a word window.
    expanded: list[str] = []
    for p in paras:
        if estimate_tokens(p) <= max_tokens:
            expanded.append(p)
            continue
        words = p.split()
        step = max(1, int(max_tokens / 1.3))
        expanded.extend(" ".join(words[i : i + step]) for i in range(0, len(words), step))

    pieces: list[str] = []
    current: list[str] = []
    for p in expanded:
        if current and estimate_tokens("\n\n".join(current + [p])) > max_tokens:
            pieces.append("\n\n".join(current))
            # carry trailing paragraphs as overlap
            carry: list[str] = []
            for prev in reversed(current):
                if estimate_tokens("\n\n".join([prev] + carry)) > overlap_tokens:
                    break
                carry.insert(0, prev)
            current = carry
        current.append(p)
    if current:
        pieces.append("\n\n".join(current))
    return pieces


def contextual_header(doc: Document, section: str) -> str:
    services = ", ".join(doc.services) or "n/a"
    return f"{doc.type.title()} {doc.id}: {doc.title}\nServices: {services}\nSection: {section}"


def chunk_document(doc: Document, max_tokens: int = 350, overlap_tokens: int = 50) -> list[Chunk]:
    chunks: list[Chunk] = []
    for section, text in split_sections(doc.body):
        parts = [text] if estimate_tokens(text) <= max_tokens else _split_long(text, max_tokens, overlap_tokens)
        for part in parts:
            chunks.append(
                Chunk(
                    doc_id=doc.id,
                    doc_type=doc.type,
                    title=doc.title,
                    section=section,
                    chunk_index=len(chunks),
                    text=part,
                    embed_text=f"{contextual_header(doc, section)}\n\n{part}",
                    services=doc.services,
                    severity=doc.severity,
                    date=doc.date,
                    tags=doc.tags,
                    source_path=str(doc.path.name),
                )
            )
    return chunks
