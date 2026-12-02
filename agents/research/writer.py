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
already drafted or verified are not drafted again.

Verify loop (T015): when verify rejects claims, the gate in agents/research/rewrite.py
queues a pending `RewriteRequest` in `state["rewrites"]` and routes back here. For
such a section the writer does not draft from scratch: `rewrite_section` sends the
rejected claims with verify's reasons (prompt `prompts/rewrite.md`), plus the claims
verify kept, and adds the corrected paragraphs that pass the same checks as a first
draft (and don't repeat a kept or rejected paragraph) after the kept claims. The section goes back to `DRAFTED` for verify to check
again; if nothing usable comes back, it is left as verify left it (the rejected
claims stay dropped). Every request is marked handled (`pending=False`), whatever
the outcome. A failed rewrite never fails the run. A pass with queued rewrites does
only those: `PLANNED` sections without a request are drafted on the next run.

Change flows (T019): while the section-level update subgraph applies an add_subtopic
or expand_section change (`state["pending_change"]`), a target still holding exactly
its claims from before the change gets `extend_section` instead of a draft: new
paragraphs (prompt `prompts/extend.md`, sources the kept claims don't cite first)
appended after the kept ones, with the same checks. A malformed or empty extension
leaves the section as it was; a provider error fails the update, which resumes from
`pending_change` like any T018 update.

Sections are drafted in parallel with LangChain's `ContextThreadPoolExecutor`, which
copies the caller's context into each worker, so the LLM calls stay inside the run's
callbacks and LangSmith trace (T043 system metrics count their calls and tokens).

Failures: `ConfigError` (missing key) is raised before any LLM call. If the LLM call
fails for some sections but not all, the drafted sections are kept and the failures
are logged (with a traceback in the module logger); if it fails for every section on
a drafting pass, the first error is raised, so the run fails loudly instead of
producing an empty report. A rewrite pass (verify loop) never raises for a failed
call: the report already has its verified sections. Programming errors (`AttributeError`, `TypeError`, `LookupError`, ...) are
never treated as a failed LLM call: they always propagate.
"""

import html
import logging
import re
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
# Copies the caller's context into each worker thread, so LLM calls made there stay in
# the run's callbacks / LangSmith trace (a plain ThreadPoolExecutor would drop them).
from langchain_core.runnables.config import ContextThreadPoolExecutor
from pydantic import BaseModel, Field, ValidationError

from agents.research.prompting import escape_attr as _esc_attr
from agents.research.prompting import escape_text as _esc
from agents.research.prompting import one_line as _one_line
from agents.research import change_flows
from agents.research.state import (
    ChangeRequest,
    ClaimVerification,
    ErrorRecord,
    ResearchState,
    RewriteRequest,
)
from core.citations import rewrite_citations, strip_citations
from core.config import PROJECT_ROOT
from core.models import Claim, Section, SectionStatus, Source

logger = logging.getLogger(__name__)

NODE_NAME = "writer"
PROMPT_PATH = PROJECT_ROOT / "prompts" / "writer.md"
REWRITE_PROMPT_PATH = PROJECT_ROOT / "prompts" / "rewrite.md"
EXTEND_PROMPT_PATH = PROJECT_ROOT / "prompts" / "extend.md"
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

# A URL: scheme, "www.", or a bare domain followed by a path ("example.com/report").
URL_PATTERN = re.compile(r"https?://|www\.|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}/", re.IGNORECASE)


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


class RewriteDraft(BaseModel):
    """Corrected versions of the paragraphs verify rejected in one section (T015)."""

    paragraphs: list[str] = Field(
        default_factory=list,
        description=(
            "One corrected paragraph per rejected paragraph that the passages support, each"
            " with inline citation markers such as [S1] or [S1, S3]. Empty if none is supported."
        ),
    )
    gaps: list[str] = Field(
        default_factory=list,
        description="Rejected statements the passages do not support, as short phrases.",
    )


class ExtendDraft(BaseModel):
    """New paragraphs for a section, for an add-subtopic or expand change (T019)."""

    paragraphs: list[str] = Field(
        default_factory=list,
        description=(
            "1-3 new paragraphs, each with inline citation markers such as [S1] or [S1, S3]."
            " Empty if the passages support nothing new."
        ),
    )
    gaps: list[str] = Field(
        default_factory=list,
        description="What the change asked for that the passages do not support, as short phrases.",
    )


class WriterError(Exception):
    """The LLM did not return a usable draft for a section."""


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


@lru_cache
def load_rewrite_prompt() -> str:
    return REWRITE_PROMPT_PATH.read_text(encoding="utf-8").strip()


@lru_cache
def load_extend_prompt() -> str:
    return EXTEND_PROMPT_PATH.read_text(encoding="utf-8").strip()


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


def build_rewrite_prompt(
    topic: str,
    section: Section,
    subtopics: Sequence[str],
    sources: Sequence[Source],
    rejected: Sequence[ClaimVerification],
) -> str:
    """User message for rewriting a section's rejected claims (T015): the writer's
    prompt plus the claims verify kept (`<kept>`, not to be repeated) and the rejected
    ones with verify's reason and unsupported statements (`<rejected>`). Claim texts
    and reasons are model output, so they are escaped like page text."""
    kept = "\n".join(f"- {_esc(_one_line(c.text))}" for c in section.claims) or "- (none)"
    blocks = []
    for number, claim in enumerate(rejected, start=1):
        parts = "\n".join(f"- {_esc(_one_line(p))}" for p in claim.unsupported_parts) or "- (not given)"
        blocks.append(
            f'<paragraph number="{number}" verdict="{_esc_attr(claim.label)}">\n'
            f"text: {_esc(_one_line(claim.text))}\n"
            f"reason: {_esc(_one_line(claim.reason))}\n"
            f"unsupported statements:\n{parts}\n</paragraph>"
        )
    return (
        build_prompt(topic, section, subtopics, sources)
        + f"\n\n<kept>\n{kept}\n</kept>\n\n<rejected>\n"
        + "\n".join(blocks)
        + "\n</rejected>"
    )


def build_extend_prompt(
    topic: str,
    section: Section,
    subtopics: Sequence[str],
    sources: Sequence[Source],
    change: ChangeRequest,
) -> str:
    """User message for an add-subtopic / expand change (T019): the writer's prompt plus
    the section's current paragraphs (`<kept>`) and the change (`<change>`), escaped."""
    kept = "\n".join(f"- {_esc(_one_line(c.text))}" for c in section.claims) or "- (none)"
    if change.change_type == "add_subtopic":
        detail = f"subtopic: {_esc(_one_line(change.subtopic))}"
    else:
        detail = f"request: {_esc(_one_line(change.instruction))}"
    return (
        build_prompt(topic, section, subtopics, sources)
        + f"\n\n<kept>\n{kept}\n</kept>\n\n"
        + f'<change type="{_esc_attr(change.change_type)}">\n{detail}\n</change>'
    )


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
    if URL_PATTERN.search(text):
        return None, "paragraph contains a URL; dropped"

    cited: list[str] = []
    unknown: list[str] = []

    def keep_known(ids: list[str]) -> list[str]:
        # Markers citing ids from other sections (or generic ids never given) are removed.
        known = [i for i in ids if i in allowed_ids]
        unknown.extend(i for i in ids if i not in allowed_ids)
        cited.extend(known)
        return known

    cleaned = rewrite_citations(text, keep_known, allowed_ids)
    if not cited:
        why = f"cites unknown source(s) {sorted(set(unknown))}" if unknown else "has no citation"
        return None, f"paragraph {why}; dropped"
    return Claim(text=cleaned, source_ids=cited), None


def _draft(
    llm: BaseChatModel,
    prompt: str,
    *,
    system: str | None = None,
    schema: type[SectionDraft] | type[RewriteDraft] | type[ExtendDraft] = SectionDraft,
) -> SectionDraft | RewriteDraft | ExtendDraft:
    messages = [SystemMessage(system or load_system_prompt()), HumanMessage(prompt)]
    try:
        result = llm.with_structured_output(schema).invoke(messages)
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise WriterError(f"{_MALFORMED} no structured draft")
        return result if isinstance(result, schema) else schema.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise WriterError(f"{_MALFORMED} a malformed draft: {exc}") from exc


def _check_draft(
    draft: SectionDraft | RewriteDraft | ExtendDraft, sources: Sequence[Source], log: Callable[[str], None]
) -> list[Claim]:
    """The draft's paragraphs that pass `check_paragraph`; drops and gaps are logged."""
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
    return claims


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

    claims = _check_draft(draft, sources, log)
    if not claims:
        log("no cited paragraphs; section left unwritten")
        return None, errors
    return section.model_copy(update={"claims": claims, "status": SectionStatus.DRAFTED}), errors


def _plain(text: str) -> str:
    """Claim text without citation markers, whitespace-collapsed and case-folded."""
    return _one_line(strip_citations(text)).casefold()


def rewrite_section(
    llm: BaseChatModel,
    topic: str,
    section: Section,
    subtopics: Sequence[str],
    sources: Sequence[Source],
    request: RewriteRequest,
) -> tuple[Section | None, list[ErrorRecord]]:
    """Rewrite the claims verify rejected in one section (T015 verify loop).

    The LLM gets the section's readable sources, the claims verify kept and the
    rejected ones with verify's reasons, and returns corrected paragraphs. These go
    through the same checks as a first draft (`check_paragraph`). The kept claims plus
    the new ones become the section's claims and it goes back to `DRAFTED`, so verify
    checks it again. Returns None (section unchanged, the rejected claims stay
    dropped) if no corrected paragraph survives. Provider errors propagate.
    """
    errors: list[ErrorRecord] = []

    def log(message: str) -> None:
        errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section.id}] {message}"))

    count = len(request.rejected)
    log(f"rewriting {count} rejected claim(s) (attempt {request.attempt})")
    prompt = build_rewrite_prompt(topic, section, subtopics, sources, request.rejected)
    try:
        draft = _draft(llm, prompt, system=load_rewrite_prompt(), schema=RewriteDraft)
    except WriterError as exc:
        log(f"{exc}; {count} rejected claim(s) stay dropped")
        return None, errors

    # Compared without markers or case, so a re-cited copy still counts as a repeat.
    kept_texts = {_plain(claim.text) for claim in section.claims}
    rejected_texts = {_plain(claim.text) for claim in request.rejected}
    new_claims = []
    for claim in _check_draft(draft, sources, log):
        text = _plain(claim.text)
        if text in kept_texts:
            log("rewritten paragraph repeats a kept one; dropped")
        elif text in rejected_texts:
            log("rewritten paragraph repeats a rejected one unchanged; dropped")
        else:
            kept_texts.add(text)
            new_claims.append(claim)
    if not new_claims:
        log(f"rewrite gave no cited paragraph; {count} rejected claim(s) stay dropped")
        return None, errors
    claims = [*section.claims, *new_claims]
    return section.model_copy(update={"claims": claims, "status": SectionStatus.DRAFTED}), errors


def extend_section(
    llm: BaseChatModel,
    topic: str,
    section: Section,
    subtopics: Sequence[str],
    sources: Sequence[Source],
    change: ChangeRequest,
) -> tuple[Section | None, list[ErrorRecord]]:
    """Add paragraphs to a section for an add_subtopic / expand_section change (T019).

    The section's current claims stay first and are not rewritten; the new paragraphs
    (prompt `prompts/extend.md`) go through the same checks as a first draft and must
    not repeat a kept one. The section goes to `DRAFTED` so verify checks the new
    paragraphs (it trusts the kept ones). Returns None (section unchanged) if no new
    paragraph survives. Provider errors propagate.
    """
    errors: list[ErrorRecord] = []

    def log(message: str) -> None:
        errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section.id}] {message}"))

    prompt = build_extend_prompt(topic, section, subtopics, sources, change)
    try:
        draft = _draft(llm, prompt, system=load_extend_prompt(), schema=ExtendDraft)
    except WriterError as exc:
        log(f"{exc}; section kept as it was")
        return None, errors

    kept_texts = {_plain(claim.text) for claim in section.claims}
    new_claims = []
    for claim in _check_draft(draft, sources, log):
        text = _plain(claim.text)
        if text in kept_texts:
            log("new paragraph repeats a kept one; dropped")
        else:
            kept_texts.add(text)
            new_claims.append(claim)
    if not new_claims:
        log(f"{change.change_type} gave no cited paragraph; section kept as it was")
        return None, errors
    claims = [*section.claims, *new_claims]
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


def _outcome(request: RewriteRequest | None, append: bool) -> str:
    """What a job that could not run leaves behind, for the log."""
    if append:
        return "section kept as it was"
    if request is not None:
        return f"{len(request.rejected)} rejected claim(s) stay dropped"
    return "section left unwritten"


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
        sections = state["sections"]
        # Rewrite requests from the verify loop (T015) that the writer hasn't handled yet.
        requests = {
            sid: request
            for sid, request in (state.get("rewrites") or {}).items()
            if request.pending and sid in sections
        }
        # An add-subtopic / expand change (T019) the update subgraph is applying.
        change = state.get("pending_change")
        errors: list[ErrorRecord] = []
        jobs: list[tuple[Section, list[Source], RewriteRequest | None, bool]] = []
        for section in sections.values():
            request = requests.get(section.id)
            # A verify-loop pass (rewrites queued) only rewrites; fresh drafts wait for the
            # next run, so the loop can't start new first rounds (T015).
            append = request is None and not requests and change_flows.is_append_job(change, section)
            if request is None and not append and (requests or section.status != SectionStatus.PLANNED):
                continue
            sources = readable_sources(state, section.id)
            if append:
                sources = change_flows.order_for_append(sources, section.claims)
            if not sources:
                message = f"[{section.id}] no readable sources; {_outcome(request, append)}"
                errors.append(ErrorRecord(node=NODE_NAME, message=message))
                continue
            jobs.append((section, sources[:max_sources], request, append))

        written_sections: dict[str, Section] = {}
        if jobs:
            from core.llm import get_llm  # here so importing this module needs no API key

            model = llm if llm is not None else get_llm()

            def run(job: tuple[Section, list[Source], RewriteRequest | None, bool]):
                section, sources, request, append = job
                topics = subtopics.get(section.id, [])
                try:
                    if append:
                        return extend_section(model, state["topic"], section, topics, sources, change)
                    if request is None:
                        return write_section(model, state["topic"], section, topics, sources)
                    return rewrite_section(model, state["topic"], section, topics, sources, request)
                except _BUG_TYPES:
                    raise  # a bug in our code, not a failed LLM call
                except Exception as exc:  # provider error for this section only; see below
                    logger.warning("Writer LLM call failed for %s", section.id, exc_info=True)
                    return exc

            with ContextThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as pool:
                results = list(pool.map(run, jobs))

            # A provider error in a change flow (T019) fails the update, which then resumes
            # from `pending_change` (T018). Otherwise only first drafts can fail the run:
            # a failed rewrite leaves the verified claims in place, a usable report.
            for (*_, append), result in zip(jobs, results, strict=True):
                if append and isinstance(result, Exception):
                    raise result
            drafts_only = not requests and not any(append for *_, append in jobs)
            if drafts_only and all(isinstance(r, Exception) for r in results):
                raise results[0]  # nothing could be written: fail loudly
            for (section, _, request, append), result in zip(jobs, results, strict=True):
                if isinstance(result, Exception):
                    message = (
                        f"[{section.id}] {_CALL_FAILED} ({type(result).__name__}: {result});"
                        f" {_outcome(request, append)}"
                    )
                    errors.append(ErrorRecord(node=NODE_NAME, message=message))
                    continue
                written, section_errors = result
                errors.extend(section_errors)
                if written is not None:
                    written_sections[section.id] = written

        update: dict[str, Any] = {}
        if written_sections:
            update["sections"] = written_sections
            update["version"] = 1  # drafted or rewritten text is report content
        if requests:
            # Handled, whatever the outcome; the gate never re-queues past MAX_REWRITES.
            update["rewrites"] = {
                sid: request.model_copy(update={"pending": False}) for sid, request in requests.items()
            }
        fresh = _new_entries(state, errors)
        if fresh:
            update["errors"] = fresh
        return update

    return writer


writer = make_writer_node()
