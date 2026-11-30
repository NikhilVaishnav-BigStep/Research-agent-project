"""Shared data models used by every module: Source, Claim, Section, Report.

Design rule: source IDs travel with the text from the start. A `Claim` cannot exist
without at least one source ID, and a `Report` rejects claims that cite a source it
does not hold. That makes "no citation, no claim" and "no fabricated sources"
structural guarantees rather than something added after writing.

    src = Source(url="https://example.com/ev", title="EV market 2026")
    claim = Claim(text="EV sales grew 40% in 2025.", source_ids=[src.id])
    section = Section(title="Market size", claims=[claim])
    report = Report(topic="EVs in India", sections=[section], sources={src.id: src})
    report.references()  # [src], in first-citation order
"""

import hashlib
import re
from datetime import datetime, timezone
from enum import Enum
from urllib.parse import urlsplit, urlunsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_serializer,
    field_validator,
    model_validator,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _unique(items: list[str]) -> list[str]:
    """De-duplicate while keeping first-seen order."""
    return list(dict.fromkeys(items))


def normalize_url(url: str) -> str:
    """Normalize a URL so trivially different forms of the same page get the same ID.

    Lower-cases scheme and host, drops the #fragment and any trailing slash on the path.
    """
    parts = urlsplit(str(url).strip())
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))


def make_source_id(url: str) -> str:
    """Deterministic, short source ID derived from the normalized URL (e.g. `src_1a2b3c4d5e`)."""
    digest = hashlib.sha1(normalize_url(url).encode("utf-8")).hexdigest()
    return f"src_{digest[:10]}"


def slugify(text: str) -> str:
    """Turn a title into a stable, URL-safe ID (e.g. "Market Size & Growth" -> "market-size-growth")."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Source(_Model):
    """A web page (or other document) the agent found and read."""

    id: str = Field(default="", description="Stable ID; derived from the URL when not given.")
    url: HttpUrl
    title: str = Field(min_length=1)
    snippet: str = Field(default="", description="Search-result snippet.")
    content: str = Field(default="", description="Extracted page text used for writing and verification.")
    retrieved_at: datetime = Field(default_factory=_utcnow)

    @field_serializer("url")
    def _url_as_str(self, url: HttpUrl) -> str:
        # model_dump() would otherwise keep a pydantic Url object, which LangGraph's
        # checkpoint serializer (msgpack) cannot encode.
        return str(url)

    @model_validator(mode="after")
    def _derive_id(self) -> "Source":
        if not self.id:
            self.id = make_source_id(str(self.url))
        return self

    @property
    def domain(self) -> str:
        """Host without a leading `www.`, useful for source-diversity metrics."""
        host = self.url.host or ""
        return host.removeprefix("www.")


class Claim(_Model):
    """One factual statement plus the IDs of the sources that support it."""

    text: str = Field(min_length=1)
    source_ids: list[str] = Field(min_length=1, description="No citation, no claim.")

    @field_validator("source_ids")
    @classmethod
    def _clean_source_ids(cls, ids: list[str]) -> list[str]:
        ids = _unique([i.strip() for i in ids if i.strip()])
        if not ids:
            raise ValueError("a claim must cite at least one source")
        return ids


class SectionStatus(str, Enum):
    PLANNED = "planned"  # in the outline, not written yet
    DRAFTED = "drafted"  # written from gathered sources
    VERIFIED = "verified"  # citations checked against sources


class Section(_Model):
    """A report section. Each one carries its own claims and sources so it can be rewritten on its own."""

    id: str = Field(default="", description="Stable ID; derived from the title when not given.")
    title: str = Field(min_length=1)
    description: str = Field(default="", description="What the section should cover (from the outline).")
    claims: list[Claim] = Field(default_factory=list)
    status: SectionStatus = SectionStatus.PLANNED

    @model_validator(mode="after")
    def _derive_id(self) -> "Section":
        if not self.id:
            self.id = slugify(self.title)
        if not self.id:
            raise ValueError("section id could not be derived from the title; pass one explicitly")
        return self

    @property
    def source_ids(self) -> list[str]:
        """IDs cited in this section, in first-citation order."""
        return _unique([sid for claim in self.claims for sid in claim.source_ids])


class Report(_Model):
    """The full research report: ordered sections plus every source they cite."""

    topic: str = Field(min_length=1)
    sections: list[Section] = Field(default_factory=list)
    sources: dict[str, Source] = Field(default_factory=dict, description="Keyed by Source.id.")
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @model_validator(mode="after")
    def _check_integrity(self) -> "Report":
        for key, source in self.sources.items():
            if key != source.id:
                raise ValueError(f"sources key {key!r} does not match source id {source.id!r}")
        section_ids = [s.id for s in self.sections]
        duplicates = {i for i in section_ids if section_ids.count(i) > 1}
        if duplicates:
            raise ValueError(f"duplicate section ids: {sorted(duplicates)}")
        for section in self.sections:
            self._check_citations(section)
        return self

    def _check_citations(self, section: Section) -> None:
        unknown = [sid for sid in section.source_ids if sid not in self.sources]
        if unknown:
            raise ValueError(f"section {section.id!r} cites unknown source ids: {unknown}")

    def add_source(self, source: Source) -> str:
        """Register a source (no-op if already present) and return its ID."""
        self.sources.setdefault(source.id, source)
        return source.id

    def get_section(self, section_id: str) -> Section:
        for section in self.sections:
            if section.id == section_id:
                return section
        raise KeyError(f"no section with id {section_id!r}")

    def replace_section(self, section: Section) -> None:
        """Swap in an updated version of one section, leaving the others untouched."""
        self._check_citations(section)
        for i, existing in enumerate(self.sections):
            if existing.id == section.id:
                self.sections[i] = section
                self.updated_at = _utcnow()
                return
        raise KeyError(f"no section with id {section.id!r}")

    @property
    def cited_source_ids(self) -> list[str]:
        """Every cited source ID across the report, in first-citation order."""
        return _unique([sid for section in self.sections for sid in section.source_ids])

    def references(self) -> list[Source]:
        """Sources actually cited in the report, in first-citation order (the reference list)."""
        return [self.sources[sid] for sid in self.cited_source_ids]
