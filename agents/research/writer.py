"""Writer node: draft each planned section from its read sources only (no citation, no claim).

For every section still `PLANNED`, the node gives the LLM (from `core.llm.get_llm()`)
the section's outline entry and the text of its *readable* sources (those listed in
`state["section_sources"]` whose `Source.content` is non-empty), each tagged with its
source ID. The system prompt is `prompts/writer.md`. All prompt fields are
HTML-escaped, so fetched page text cannot close a tag and pose as instructions or
as another source.

The LLM returns paragraphs with inline citation markers (`[S1]`, `[S1, S3]`) and a
list of gaps. Every paragraph is then checked in code:

* A paragraph containing a URL is dropped (`http(s)://...`, `www....` or a bare
  `domain.tld/path`; a bare name like "Amazon.com" without a path is allowed).
* Markers citing an ID that was not given for this section are removed. Markers are
  matched against the section's actual source IDs, so any ID format works.
* A paragraph left without any valid marker is dropped.
* Each kept paragraph becomes a `core.models.Claim` (text with its markers,
  `source_ids` = the IDs it cites), so the section can be turned into a `Report`.

What this guarantees is **structural**: every kept paragraph cites at least one
source that was actually given for its section, and contains no URL. It does
**not** check that the cited source supports the text; that is the verify step
(T014). A marker covers its whole paragraph.

Everything dropped, and every gap the LLM reports, is logged to `errors` as
`[<section id>] ...` (an entry already in the log is not added again on a retry).
A section with no readable sources, a malformed or failed LLM answer, or no
surviving paragraph is left `PLANNED`, so running the node again retries it.
Sections that are already drafted or verified are never rewritten here.

Failures: `ConfigError` (missing key) is raised before any LLM call. If the LLM call
fails for some sections but not all, the drafted sections are kept and the failures
are logged; if it fails for every section, the first error is raised, so the run
fails loudly instead of producing an empty report.
"""

import html
import re
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from agents.research.state import ErrorRecord, ResearchState
from core.config import PROJECT_ROOT
from core.models import Claim, Section, SectionStatus, Source

NODE_NAME = "writer"
PROMPT_PATH = PROJECT_ROOT / "prompts" / "writer.md"
MAX_WORKERS = 4  # sections drafted in parallel

# Marker ids the model might write even when they were not given to it, so they
# can be recognised and stripped: the search node's short ids and core's src_ ids.
_GENERIC_ID = r"S\d+|src_[0-9a-f]+"
# A URL: scheme, "www.", or a bare domain followed by a path ("example.com/report").
_URL = re.compile(r"https?://|www\.|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}/", re.IGNORECASE)


class SectionDraft(BaseModel):
    """One drafted report section."""

    paragraphs: list[str] = Field(
        description=(
            "2-4 paragraphs, each ending with inline citation markers such as [S1] or [S1, S3]."
        )
    )
    gaps: list[str] = Field(
        default_factory=list,
        description="Parts of the section the sources do not support, as short phrases.",
    )


class WriterError(Exception):
    """The LLM did not return a usable draft for a section."""


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def readable_sources(state: ResearchState, section_id: str) -> list[Source]:
    """The section's sources that have text to write from, in search order."""
    entry = (state.get("section_sources") or {}).get(section_id)
    sources = state.get("sources") or {}
    if entry is None:
        return []
    found = (sources.get(source_id) for source_id in dict.fromkeys(entry.source_ids))
    return [s for s in found if s is not None and s.content.strip()]


def _esc(text: str) -> str:
    """Escape untrusted text for the tagged prompt (`<`, `>`, `&`, quotes)."""
    return html.escape(text, quote=True)


def build_prompt(
    topic: str, section: Section, subtopics: Sequence[str], sources: Sequence[Source]
) -> str:
    """User message for one section. Fields are tagged and escaped so source text can't
    pose as instructions or as another source. URLs are deliberately left out: the
    model has nothing to copy them from."""
    subtopic_lines = "\n".join(f"- {_esc(s)}" for s in subtopics) or "- (none listed)"
    source_blocks = "\n".join(
        f'<source id="{_esc(s.id)}" title="{_esc(s.title)}">\n{_esc(s.content.strip())}\n</source>'
        for s in sources
    )
    return (
        f"<topic>{_esc(topic)}</topic>\n\n"
        f"<section>\ntitle: {_esc(section.title)}\ndescription: {_esc(section.description)}\n"
        f"subtopics:\n{subtopic_lines}\n</section>\n\n"
        f"<sources>\n{source_blocks}\n</sources>"
    )


def _marker_pattern(allowed_ids: Iterable[str]) -> re.Pattern[str]:
    """`[ID]` / `[ID, ID]` markers, where an ID is one of `allowed_ids` or a generic id."""
    alternatives = [re.escape(i) for i in sorted(allowed_ids, key=len, reverse=True)]
    token = "(?:" + "|".join([*alternatives, _GENERIC_ID]) + ")"
    return re.compile(rf"\[\s*({token}(?:\s*,\s*{token})*)\s*\]")


def check_paragraph(text: str, allowed_ids: set[str]) -> tuple[Claim | None, str | None]:
    """Turn one drafted paragraph into a Claim, or explain why it is dropped.

    Returns `(claim, None)` for a kept paragraph (unknown markers removed) and
    `(None, reason)` for a dropped one. `Claim` de-duplicates repeated ids.
    """
    text = " ".join(text.split())
    if not text:
        return None, None
    if _URL.search(text):
        return None, "paragraph contains a URL; dropped"

    cited: list[str] = []
    unknown: list[str] = []

    def keep_known(match: re.Match[str]) -> str:
        ids = [i.strip() for i in match.group(1).split(",")]
        known = [i for i in ids if i in allowed_ids]
        unknown.extend(i for i in ids if i not in allowed_ids)
        cited.extend(known)
        return f"[{', '.join(known)}]" if known else ""

    cleaned = " ".join(_marker_pattern(allowed_ids).sub(keep_known, text).split())
    cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned)  # tidy space left by a removed marker
    if not cited:
        why = f"cites unknown source(s) {sorted(set(unknown))}" if unknown else "has no citation"
        return None, f"paragraph {why}; dropped"
    return Claim(text=cleaned, source_ids=cited), None


def _draft(llm: BaseChatModel, prompt: str) -> SectionDraft:
    messages = [SystemMessage(load_system_prompt()), HumanMessage(prompt)]
    try:
        result = llm.with_structured_output(SectionDraft).invoke(messages)
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise WriterError("LLM returned no structured draft")
        return result if isinstance(result, SectionDraft) else SectionDraft.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise WriterError(f"LLM returned a malformed draft: {exc}") from exc


def write_section(
    llm: BaseChatModel,
    topic: str,
    section: Section,
    subtopics: Sequence[str],
    sources: Sequence[Source],
) -> tuple[Section | None, list[ErrorRecord]]:
    """Draft one section.

    Returns the drafted section (or None to leave it planned) and the log entries.
    Provider errors propagate to the caller.
    """
    errors: list[ErrorRecord] = []

    def log(message: str) -> None:
        errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section.id}] {message}"))

    try:
        draft = _draft(llm, build_prompt(topic, section, subtopics, sources))
    except WriterError as exc:
        log(str(exc))
        return None, errors

    allowed = {s.id for s in sources}
    claims: list[Claim] = []
    for paragraph in draft.paragraphs:
        claim, reason = check_paragraph(paragraph, allowed)
        if claim is not None:
            claims.append(claim)
        elif reason:
            log(reason)
    for gap in draft.gaps:
        if gap.strip():
            log(f"gap: {' '.join(gap.split())}")

    if not claims:
        log("no cited paragraphs; section left unwritten")
        return None, errors
    return section.model_copy(update={"claims": claims, "status": SectionStatus.DRAFTED}), errors


def _new_entries(state: ResearchState, errors: list[ErrorRecord]) -> list[ErrorRecord]:
    """Drop entries already in the log from an earlier run, so a section that stays
    planned doesn't add the same lines on every retry. Repeats within this run are
    kept (two dropped paragraphs are two entries)."""
    seen = {(e.node, e.message) for e in state.get("errors") or []}
    return [e for e in errors if (e.node, e.message) not in seen]


def make_writer_node(llm: BaseChatModel | None = None, *, max_workers: int = MAX_WORKERS):
    """Writer node bound to `llm`.

    The default is `get_llm()`, created only when a section actually needs writing.
    """
    if max_workers < 1:
        raise ValueError("max_workers must be at least 1")

    def writer(state: ResearchState) -> dict[str, Any]:
        outline = state.get("outline")
        subtopics = {s.id: s.subtopics for s in outline.sections} if outline else {}
        errors: list[ErrorRecord] = []
        jobs: list[tuple[Section, list[Source]]] = []
        for section in state["sections"].values():
            if section.status != SectionStatus.PLANNED:
                continue
            sources = readable_sources(state, section.id)
            if not sources:
                message = f"[{section.id}] no readable sources; section left unwritten"
                errors.append(ErrorRecord(node=NODE_NAME, message=message))
                continue
            jobs.append((section, sources))

        drafted: dict[str, Section] = {}
        if jobs:
            from core.llm import get_llm  # here so importing this module needs no API key

            model = llm if llm is not None else get_llm()

            def run(job: tuple[Section, list[Source]]):
                section, sources = job
                try:
                    return write_section(
                        model, state["topic"], section, subtopics.get(section.id, []), sources
                    )
                except Exception as exc:  # provider error for this section only; see below
                    return exc

            with ThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as pool:
                results = list(pool.map(run, jobs))

            failures = [r for r in results if isinstance(r, Exception)]
            if len(failures) == len(jobs):
                raise failures[0]  # nothing could be written: fail loudly
            for (section, _), result in zip(jobs, results, strict=True):
                if isinstance(result, Exception):
                    message = (
                        f"[{section.id}] LLM call failed ({type(result).__name__}: {result});"
                        " section left unwritten"
                    )
                    errors.append(ErrorRecord(node=NODE_NAME, message=message))
                    continue
                written, section_errors = result
                errors.extend(section_errors)
                if written is not None:
                    drafted[section.id] = written

        update: dict[str, Any] = {}
        if drafted:
            update["sections"] = drafted
            update["version"] = 1  # drafted text is report content
        fresh = _new_entries(state, errors)
        if fresh:
            update["errors"] = fresh
        return update

    return writer


writer = make_writer_node()
