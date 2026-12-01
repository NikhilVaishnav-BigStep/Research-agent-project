"""Writer node: draft each planned section from its read sources only (no citation, no claim).

For every section still `PLANNED`, the node gives the LLM (from `core.llm.get_llm()`)
the section's outline entry and the text of its *readable* sources (those listed in
`state["section_sources"]` whose `Source.content` is non-empty), each tagged with its
source ID (at most MAX_SOURCES_PER_PROMPT of them, in search order, to bound the
prompt size). The system prompt is `prompts/writer.md`. `<` and `>` in every prompt
field (and `"` in attributes) are escaped, so fetched page text cannot close a tag
and pose as instructions or as another source; `&` and `'` are left as they are so
the model never sees entities like `&amp;` it could copy. Single-line fields (topic,
title, description, subtopics) have their newlines collapsed so they can't forge a
`title:` line. As a safety net, complete HTML entities in the model's paragraphs and
gaps are decoded (repeatedly, so double-encoding is caught) before they are checked;
a paragraph still holding encoded markup after that is dropped. Claim text is plain
text and may contain `<` or `>`: whatever renders it (API/UI) must escape it.

The LLM returns paragraphs with inline citation markers (`[S1]`, `[S1, S3]`) and a
list of gaps. Every paragraph is then checked in code:

* A paragraph containing a URL is dropped (`http(s)://...`, `www....` or a bare
  `domain.tld/path`; a bare name like "Amazon.com" without a path is allowed). The
  bare-domain rule can over-match prose shaped like a path, e.g. "Node.js/Express";
  such a paragraph is dropped and logged.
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
`[<section id>] ...`. On a retry, gap and drop lines already in the log are not
added again, but a failed LLM attempt (malformed answer or provider error) is
logged every time, so the log shows each failed retry. A section with no readable
sources, a malformed or failed LLM answer, or no surviving paragraph is left
`PLANNED`, so running the node again retries it; later steps must treat a
`PLANNED` section as unwritten, not as an empty finished one. Sections that are
already drafted or verified are never rewritten here.

Sections are drafted in parallel with LangChain's `ContextThreadPoolExecutor`, which
copies the caller's context into each worker, so the LLM calls stay inside the run's
callbacks and LangSmith trace (T043 system metrics count their calls and tokens).

Failures: `ConfigError` (missing key) is raised before any LLM call. If the LLM call
fails for some sections but not all, the drafted sections are kept and the failures
are logged (with a traceback in the module logger); if it fails for every section,
the first error is raised, so the run fails loudly instead of producing an empty
report. Programming errors (`AttributeError`, `TypeError`, `LookupError`, ...) are
never treated as a failed LLM call: they always propagate.
"""

import html
import logging
import re
from collections.abc import Iterable, Sequence
from functools import lru_cache
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
# Copies the caller's context into each worker thread, so LLM calls made there stay in
# the run's callbacks / LangSmith trace (a plain ThreadPoolExecutor would drop them).
from langchain_core.runnables.config import ContextThreadPoolExecutor
from pydantic import BaseModel, Field, ValidationError

from agents.research.state import ErrorRecord, ResearchState
from core.config import PROJECT_ROOT
from core.models import Claim, Section, SectionStatus, Source

logger = logging.getLogger(__name__)

NODE_NAME = "writer"
PROMPT_PATH = PROJECT_ROOT / "prompts" / "writer.md"
MAX_WORKERS = 2  # sections drafted in parallel; kept low for free-tier rate limits
# Sources given to the LLM per section, in search order. With the reader's 6,000-char
# cap this bounds a prompt at ~36k chars (~9k tokens); search can return up to 20.
MAX_SOURCES_PER_PROMPT = 6
# Exceptions that mean a bug in our code, not a failed LLM call: always re-raised. A few
# library config/misuse errors subclass these (e.g. urllib3's ProxySchemeUnknown is an
# AssertionError, google.auth's InvalidType a TypeError); they propagate on purpose.
_BUG_TYPES = (AttributeError, TypeError, NameError, LookupError, AssertionError, ImportError)
# A complete HTML entity (`&amp;`, `&#39;`, `&#x27;`). Legacy forms without `;` are not
# decoded, so ordinary text like "Tom&notes" or "R&D" is left alone.
_ENTITY = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
_MAX_DECODE_PASSES = 5
# Log lines for a failed LLM attempt; these are logged on every retry, never de-duplicated.
_CALL_FAILED = "LLM call failed"
_MALFORMED = "LLM returned"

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


def _decode_entity(match: re.Match[str]) -> str:
    return html.unescape(match.group())


def decode_entities(text: str) -> tuple[str, bool]:
    """Decode complete HTML entities the model may have copied, repeatedly, so
    double-encoded text (`&amp;#91;`) is decoded too. Returns the text and whether it
    is clean: False if decodable entities still remain after MAX passes."""
    for _ in range(_MAX_DECODE_PASSES):
        decoded = _ENTITY.sub(_decode_entity, text)
        if decoded == text:
            return text, True
        text = decoded
    return text, _ENTITY.sub(_decode_entity, text) == text


def _one_line(text: str) -> str:
    """Collapse whitespace so a field can't start a new `title:`-style line in the prompt."""
    return " ".join(text.split())


def _esc(text: str) -> str:
    """Escape untrusted text so it can't open or close a prompt tag. Only `<` and `>`:
    escaping `&` or `'` would show the model entities (`&amp;`) it might copy."""
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _esc_attr(text: str) -> str:
    """Like `_esc`, plus `"` so the text can't end a quoted attribute."""
    return _esc(text).replace('"', "&quot;")


def build_prompt(
    topic: str, section: Section, subtopics: Sequence[str], sources: Sequence[Source]
) -> str:
    """User message for one section. Fields are tagged and escaped so source text can't
    pose as instructions or as another source. URLs are deliberately left out: the
    model has nothing to copy them from."""
    subtopic_lines = "\n".join(f"- {_esc(_one_line(s))}" for s in subtopics) or "- (none listed)"
    source_blocks = "\n".join(
        f'<source id="{_esc_attr(s.id)}" title="{_esc_attr(s.title)}">\n'
        f"{_esc(s.content.strip())}\n</source>"
        for s in sources
    )
    return (
        f"<topic>{_esc(_one_line(topic))}</topic>\n\n"
        f"<section>\ntitle: {_esc(_one_line(section.title))}\n"
        f"description: {_esc(_one_line(section.description))}\n"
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
    `(None, reason)` for a dropped one. `Claim` de-duplicates repeated ids. Complete
    HTML entities the model copied (`R&amp;D`, `India&#x27;s`, or double-encoded
    `&amp;#91;`) are decoded first, so the URL and marker checks see the real text.
    """
    text, clean = decode_entities(text)
    text = _one_line(text)
    if not text:
        return None, None
    if not clean:
        return None, "paragraph contains encoded markup; dropped"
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
            raise WriterError(f"{_MALFORMED} no structured draft")
        return result if isinstance(result, SectionDraft) else SectionDraft.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise WriterError(f"{_MALFORMED} a malformed draft: {exc}") from exc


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
        gap = _one_line(decode_entities(gap)[0])
        if gap:
            log(f"gap: {gap}")

    if not claims:
        log("no cited paragraphs; section left unwritten")
        return None, errors
    return section.model_copy(update={"claims": claims, "status": SectionStatus.DRAFTED}), errors


def _is_attempt_failure(entry: ErrorRecord) -> bool:
    """A failed LLM attempt: `[<section id>] LLM call failed ...` / `... LLM returned ...`."""
    detail = entry.message.split("] ", 1)[-1]
    return detail.startswith((_CALL_FAILED, _MALFORMED))


def _new_entries(state: ResearchState, errors: list[ErrorRecord]) -> list[ErrorRecord]:
    """Drop gap/drop lines already in the log from an earlier run, so a section that
    stays planned doesn't add them on every retry. Failed LLM attempts are always
    kept, so the log shows that a retry failed again. Repeats within this run are
    kept too (two dropped paragraphs are two entries)."""
    seen = {(e.node, e.message) for e in state.get("errors") or []}
    return [e for e in errors if _is_attempt_failure(e) or (e.node, e.message) not in seen]


def make_writer_node(
    llm: BaseChatModel | None = None,
    *,
    max_workers: int = MAX_WORKERS,
    max_sources: int = MAX_SOURCES_PER_PROMPT,
):
    """Writer node bound to `llm`.

    The default is `get_llm()`, created only when a section actually needs writing.
    """
    if max_workers < 1 or max_sources < 1:
        raise ValueError("max_workers and max_sources must be at least 1")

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
            jobs.append((section, sources[:max_sources]))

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
                except _BUG_TYPES:
                    raise  # a bug in our code, not a failed LLM call
                except Exception as exc:  # provider error for this section only; see below
                    logger.warning("Writer LLM call failed for %s", section.id, exc_info=True)
                    return exc

            with ContextThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as pool:
                results = list(pool.map(run, jobs))

            failures = [r for r in results if isinstance(r, Exception)]
            if len(failures) == len(jobs):
                raise failures[0]  # nothing could be written: fail loudly
            for (section, _), result in zip(jobs, results, strict=True):
                if isinstance(result, Exception):
                    message = (
                        f"[{section.id}] {_CALL_FAILED} ({type(result).__name__}: {result});"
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
