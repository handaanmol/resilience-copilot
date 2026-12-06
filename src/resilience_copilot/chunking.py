"""Split documents into retrievable chunks, one per section, each with a context header.

Why this shape:
- Runbooks and postmortems are already structured by headings ("Root cause", "Step 2"). A section is the
  unit a human would quote, so we split on `##` headings first.
- Only sections longer than `max_tokens` are split further, on paragraph boundaries, with a small overlap
  so a step list is not cut mid-thought.
- Each chunk is embedded with a short contextual header (doc type, id, title, services, section). A chunk
  that just says "Restart one region at a time" is useless without knowing it belongs to RB-003; the
  header fixes that. The header is embedded, but only the section text is shown to users and agents.

Input:  Document objects (corpus.py).
Output: Chunk objects ready for embeddings.py / sparse.py / store.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .corpus import Document

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_DISCLAIMER = re.compile(r"^>\s*Synthetic (postmortem|runbook)", re.IGNORECASE)


def estimate_tokens(text: str) -> int:
    """Estimate how many tokens a text uses (about 1.3 tokens per English word).

    Good enough for sizing chunks; not used for billing or model limits.

    Args:
        text: Any text.

    Returns:
        Estimated token count (at least 1).
    """
    return int(len(text.split()) * 1.3) + 1


@dataclass
class Chunk:
    """One retrievable piece of a document: a section, or part of a long section.

    Attributes:
        doc_id, doc_type, title: Copied from the parent Document.
        section: Heading of the section this chunk came from.
        chunk_index: Position of the chunk within its document (0-based).
        text: The section text shown to users and agents.
        embed_text: Context header + text; this is what gets embedded and keyword-indexed.
        services, severity, date, tags: Copied from the Document; stored as filterable payload.
        source_path: File name of the source document.
    """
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
        """Stable key "DOC_ID#INDEX", used to derive a deterministic Qdrant point id.

        Returns:
            e.g. "INC-2026-021#3". Re-ingesting the same chunk overwrites instead of duplicating.
        """
        return f"{self.doc_id}#{self.chunk_index}"


def split_sections(body: str) -> list[tuple[str, str]]:
    """Split a markdown body into (heading, text) sections on level-1/2 headings.

    The `#` title line is skipped (text under it becomes "Overview"), the "Synthetic ..." disclaimer is
    dropped, and deeper headings (###) stay inside their parent section.

    Args:
        body: Markdown body without frontmatter.

    Returns:
        List of (section_title, section_text) in document order; empty sections are omitted.
    """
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
    """Split one long section into pieces of at most ~max_tokens, on paragraph boundaries.

    A single paragraph longer than the limit is cut into fixed word windows. Trailing paragraphs of one piece
    are repeated at the start of the next, up to `overlap_tokens`, so context isn't lost at the cut.

    Args:
        text: Section text.
        max_tokens: Target maximum size per piece.
        overlap_tokens: Maximum size of the carried-over overlap.

    Returns:
        The pieces, in order.
    """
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
    """Build the header prepended to every chunk before embedding.

    Args:
        doc: The parent document.
        section: Section heading.

    Returns:
        Three lines: "<Type> <id>: <title>", "Services: ...", "Section: ...".
    """
    services = ", ".join(doc.services) or "n/a"
    return f"{doc.type.title()} {doc.id}: {doc.title}\nServices: {services}\nSection: {section}"


def chunk_document(doc: Document, max_tokens: int = 350, overlap_tokens: int = 50) -> list[Chunk]:
    """Turn one document into chunks.

    Args:
        doc: Document to split.
        max_tokens: Sections longer than this are split further (default 350).
        overlap_tokens: Overlap between split pieces (default 50).

    Returns:
        Chunks in document order, with `chunk_index` numbered from 0.
    """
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
