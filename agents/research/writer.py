"""Writer node: draft each planned section from its read sources only (no citation, no claim).

For every section still `PLANNED`, the node gives the LLM (from `core.llm.get_llm()`)
the section's outline entry and the text of its *readable* sources (those listed in
`state["section_sources"]` whose `Source.content` is non-empty), each tagged with its
source ID. The system prompt is `prompts/writer.md`.

The LLM returns paragraphs with inline citation markers (`[S1]`, `[S1, S3]`) and a
list of gaps. Every paragraph is then checked, so the done-when holds by
construction, not by trusting the model:

* A paragraph containing a URL is dropped.
* Markers citing an ID that was not given for this section are removed.
* A paragraph left without any valid marker is dropped.
* Each kept paragraph becomes a `core.models.Claim` (text with its markers,
  `source_ids` = the IDs it cites), so the section can be turned into a `Report`.

Everything dropped, and every gap the LLM reports, is logged to `errors` as
`[<section id>] ...`. A section with no readable sources, a malformed LLM answer or
no surviving paragraph is left `PLANNED`, so running the node again retries it.
Sections that are already drafted or verified are never rewritten here.

Provider errors (and `ConfigError` for a missing key) are not caught: the run fails
loudly instead of producing a report with silently missing sections.
"""

import re
from collections.abc import Sequence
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

# "[S1]", "[S1, S3]", "[ S2 ]"
_MARKER = re.compile(r"\[\s*(S\d+(?:\s*,\s*S\d+)*)\s*\]")
_URL = re.compile(r"https?://|www\.", re.IGNORECASE)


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


def build_prompt(
    topic: str, section: Section, subtopics: Sequence[str], sources: Sequence[Source]
) -> str:
    """User message for one section. Fields are tagged so source text can't pose as instructions.
    URLs are deliberately left out: the model has nothing to copy them from."""
    subtopic_lines = "\n".join(f"- {s}" for s in subtopics) or "- (none listed)"
    source_blocks = "\n".join(
        f'<source id="{s.id}" title="{s.title}">\n{s.content.strip()}\n</source>' for s in sources
    )
    return (
        f"<topic>{topic}</topic>\n\n"
        f"<section>\ntitle: {section.title}\ndescription: {section.description}\n"
        f"subtopics:\n{subtopic_lines}\n</section>\n\n"
        f"<sources>\n{source_blocks}\n</sources>"
    )


def check_paragraph(text: str, allowed_ids: set[str]) -> tuple[Claim | None, str | None]:
    """Turn one drafted paragraph into a Claim, or explain why it is dropped.

    Returns `(claim, None)` for a kept paragraph (unknown markers removed) and
    `(None, reason)` for a dropped one.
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

    cleaned = " ".join(_MARKER.sub(keep_known, text).split())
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

            model = llm or get_llm()
            with ThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as pool:
                results = list(
                    pool.map(
                        lambda job: write_section(
                            model, state["topic"], job[0], subtopics.get(job[0].id, []), job[1]
                        ),
                        jobs,
                    )
                )
            for (section, _), (written, section_errors) in zip(jobs, results):
                errors.extend(section_errors)
                if written is not None:
                    drafted[section.id] = written

        update: dict[str, Any] = {}
        if drafted:
            update["sections"] = drafted
            update["version"] = 1  # drafted text is report content
        if errors:
            update["errors"] = errors
        return update

    return writer


writer = make_writer_node()
