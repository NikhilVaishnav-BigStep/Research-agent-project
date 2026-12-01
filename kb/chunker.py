"""Split a report into chunks for the knowledge base, keeping where each came from (T032).

    from kb.chunker import chunk_report

    chunks = chunk_report(report)                 # list[Chunk], in report order
    chunks[0].section_id, chunks[0].section_title, chunks[0].source_urls
    documents = [c.to_document() for c in chunks]  # LangChain Documents for a vector store

Rules:

* A chunk never crosses sections. Its id is `<section_id>#<n>`, so when a section is
  edited only that section's chunks need replacing (`chunk_section`).
* Claims (the writer's paragraphs) are kept whole and packed in order until the body
  reaches `max_chars`. A longer claim is split at sentence ends (at word boundaries as
  a last resort); every piece keeps the claim's sources.
* A chunk's sources are exactly those its claims cite, not the whole section's, so the
  chatbot can name the right source. The inline `[S1]` markers stay in the text too.
* The text starts with the section title, so a question that names the section finds it.
* Sections without claims give no chunks; a citation of a source the report doesn't
  hold is an error (sources are never invented here).

The default of 1200 characters (about 300 tokens) keeps title + body well inside
bge-small's 512-token input.
"""

import json
import re
import textwrap
from collections.abc import Iterable, Mapping

from langchain_core.documents import Document
from pydantic import BaseModel, ConfigDict, Field

from core.models import Report, Section, Source

DEFAULT_MAX_CHARS = 1200
MIN_MAX_CHARS = 100

# A sentence ends at . ! or ? (plus any citation markers right after it) before whitespace.
# Abbreviations ("e.g.") split too early, which is harmless: sentences are packed again.
_SENTENCE_END = re.compile(r"[.!?]+(?:\s*\[[^\[\]]*\])*(?=\s)")


class Chunk(BaseModel):
    """One piece of a section, with the metadata the chatbot needs to cite it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(description="`<section_id>#<chunk_index>`: stable across re-ingestion.")
    text: str = Field(min_length=1, description="Section title, a blank line, then the claims.")
    section_id: str
    section_title: str
    chunk_index: int = Field(ge=0, description="Position within its section, from 0.")
    source_ids: list[str] = Field(min_length=1, description="Sources the chunk's claims cite.")
    source_urls: list[str] = Field(min_length=1, description="Their URLs, in the same order.")

    def to_document(self) -> Document:
        """A LangChain Document with flat metadata (str/int only), which every vector
        store accepts; the lists are JSON strings. `Chunk.from_document` reverses it."""
        return Document(
            id=self.id,
            page_content=self.text,
            metadata={
                "chunk_id": self.id,
                "section_id": self.section_id,
                "section_title": self.section_title,
                "chunk_index": self.chunk_index,
                "source_ids": json.dumps(self.source_ids),
                "source_urls": json.dumps(self.source_urls),
            },
        )

    @classmethod
    def from_document(cls, document: Document) -> "Chunk":
        """Rebuild the chunk from a Document made by `to_document` (e.g. a retrieval hit)."""
        meta = document.metadata
        return cls(
            id=meta["chunk_id"],
            text=document.page_content,
            section_id=meta["section_id"],
            section_title=meta["section_title"],
            chunk_index=meta["chunk_index"],
            source_ids=json.loads(meta["source_ids"]),
            source_urls=json.loads(meta["source_urls"]),
        )


def split_sentences(text: str) -> list[str]:
    """Split at sentence ends, keeping each sentence's citation markers with it."""
    sentences, start = [], 0
    for match in _SENTENCE_END.finditer(text):
        sentences.append(text[start : match.end()].strip())
        start = match.end()
    sentences.append(text[start:].strip())
    return [s for s in sentences if s]


def _pack(pieces: Iterable[str], max_chars: int, sep: str) -> list[str]:
    """Join pieces in order into groups of at most `max_chars` (a longer piece stays alone)."""
    groups: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(sep) + len(piece) > max_chars:
            groups.append(current)
            current = piece
        else:
            current = f"{current}{sep}{piece}" if current else piece
    if current:
        groups.append(current)
    return groups


def _split_long(text: str, max_chars: int) -> list[str]:
    """Pieces of at most `max_chars`: whole sentences where possible, else word-wrapped."""
    parts: list[str] = []
    for sentence in split_sentences(text):
        if len(sentence) <= max_chars:
            parts.append(sentence)
        else:
            parts.extend(textwrap.wrap(sentence, max_chars, break_long_words=True, break_on_hyphens=False))
    return _pack(parts, max_chars, " ")


def chunk_section(
    section: Section, sources: Mapping[str, Source], *, max_chars: int = DEFAULT_MAX_CHARS
) -> list[Chunk]:
    """Chunks for one section, in claim order.

    Args:
        section: The section; its claims are the text.
        sources: Sources by ID (e.g. `report.sources`); every cited ID must be here.
        max_chars: Most characters in a chunk's body (the title line comes on top).

    Raises:
        ValueError: `max_chars` is below 100, or a claim cites an unknown source.
    """
    if max_chars < MIN_MAX_CHARS:
        raise ValueError(f"max_chars must be >= {MIN_MAX_CHARS}, got {max_chars}")
    unknown = [sid for sid in section.source_ids if sid not in sources]
    if unknown:
        raise ValueError(f"section {section.id!r} cites unknown source ids: {unknown}")

    # Units: (text, source_ids), each at most max_chars.
    units: list[tuple[str, list[str]]] = []
    for claim in section.claims:
        pieces = [claim.text] if len(claim.text) <= max_chars else _split_long(claim.text, max_chars)
        units.extend((piece, claim.source_ids) for piece in pieces)

    # Pack units into bodies, tracking which units each body holds.
    bodies: list[list[tuple[str, list[str]]]] = []
    size = 0
    for unit in units:
        added = len(unit[0]) + (2 if bodies and bodies[-1] else 0)
        if not bodies or size + added > max_chars:
            bodies.append([unit])
            size = len(unit[0])
        else:
            bodies[-1].append(unit)
            size += added

    chunks = []
    for index, body in enumerate(bodies):
        source_ids = list(dict.fromkeys(sid for _, ids in body for sid in ids))
        chunks.append(
            Chunk(
                id=f"{section.id}#{index}",
                text=section.title + "\n\n" + "\n\n".join(text for text, _ in body),
                section_id=section.id,
                section_title=section.title,
                chunk_index=index,
                source_ids=source_ids,
                source_urls=[str(sources[sid].url) for sid in source_ids],
            )
        )
    return chunks


def chunk_report(report: Report, *, max_chars: int = DEFAULT_MAX_CHARS) -> list[Chunk]:
    """Chunks for every section of `report`, in report order. See `chunk_section`."""
    return [
        chunk
        for section in report.sections
        for chunk in chunk_section(section, report.sources, max_chars=max_chars)
    ]


__all__ = ["DEFAULT_MAX_CHARS", "Chunk", "chunk_report", "chunk_section", "split_sentences"]
