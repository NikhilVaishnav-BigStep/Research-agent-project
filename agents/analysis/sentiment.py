"""Sentiment node (T027): per-section sentiment from an LLM, then an overall label.

For every written report section without a sentiment yet, or whose text changed
since its sentiment was computed (`SectionSentiment.text_hash` differs from
`section_hash(section)`, e.g. after a section edit on the same thread), the node asks the LLM
(`core.llm.get_llm(temperature=0)`, system prompt `prompts/sentiment_section.md`)
for a label (`positive` / `neutral` / `negative`) and a short justification, one call
per section, sections in parallel. The section's claims are sent as plain text
(citation markers stripped), tagged and escaped like the research prompts, so report
text cannot pose as instructions.

Sentiments of sections no longer written in the report are deleted (`None` through
`merge_by_id`), and so is the old sentiment of an edited section whose re-analysis fails.

Once every written section has a current sentiment, one more call
(`prompts/sentiment_overall.md`) reads the topic and each section's title, label and
justification and returns the overall label with a justification. The LLM weighs
sections by how central they are, instead of a plain majority vote.

Results: `section_sentiments[section_id]` (`SectionSentiment`) and
`overall_sentiment` (`OverallSentiment`). Labels are validated by the models;
justifications are collapsed to one line and capped at MAX_JUSTIFICATION_CHARS.

Failures:

* A malformed answer (invalid label, blank justification, no structured output) or a
  provider error for one section is logged to `errors` as `[<section id>] ...` and
  that section is skipped; the next run retries only the missing sections.
* The overall label is only computed when every written section has a current
  sentiment, so it never describes part of the report. It is recomputed whenever a
  section was (re-)analysed or removed. While sections are missing it is None (logged;
  an existing overall is cleared when sections changed, since it is stale); a failed
  overall call is logged too and retried on the next run.
* If every section call fails, the first error is raised, so the run fails loudly.
* Programming errors always propagate. `ConfigError` (missing key) is raised before any call.
"""

import logging
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables.config import ContextThreadPoolExecutor
from pydantic import BaseModel, Field, ValidationError

from agents.analysis.state import (
    AnalysisState,
    OverallSentiment,
    SectionSentiment,
    SentimentLabel,
    section_hash,
    section_text,
)
from agents.research.prompting import escape_attr, escape_text, one_line
from agents.research.state import ErrorRecord
from core.config import PROJECT_ROOT
from core.models import Section

logger = logging.getLogger(__name__)

NODE_NAME = "sentiment"
SECTION_PROMPT_PATH = PROJECT_ROOT / "prompts" / "sentiment_section.md"
OVERALL_PROMPT_PATH = PROJECT_ROOT / "prompts" / "sentiment_overall.md"
MAX_WORKERS = 2  # sections analysed in parallel; kept low for free-tier rate limits
MAX_JUSTIFICATION_CHARS = 400
# Same as the research nodes: exceptions that mean a bug in our code, never a failed LLM call.
_BUG_TYPES = (AttributeError, TypeError, NameError, LookupError, AssertionError, ImportError)
_MALFORMED = "LLM returned"


class SentimentVerdict(BaseModel):
    """The LLM's sentiment verdict (for one section, or for the whole report)."""

    label: SentimentLabel = Field(description='"positive", "neutral" or "negative".')
    justification: str = Field(description="One or two short sentences naming the facts that decide the label.")


class SentimentError(Exception):
    """The LLM did not return a usable verdict."""


@lru_cache
def _load(path_name: str) -> str:
    return (PROJECT_ROOT / "prompts" / path_name).read_text(encoding="utf-8").strip()


def section_system_prompt() -> str:
    return _load(SECTION_PROMPT_PATH.name)


def overall_system_prompt() -> str:
    return _load(OVERALL_PROMPT_PATH.name)


def build_section_prompt(topic: str, section: Section) -> str:
    return (
        f"<topic>{escape_text(one_line(topic))}</topic>\n\n"
        f"<section>\ntitle: {escape_text(one_line(section.title))}\n\n"
        f"{escape_text(section_text(section))}\n</section>"
    )


def build_overall_prompt(topic: str, rows: Sequence[tuple[Section, SectionSentiment]]) -> str:
    lines = "\n".join(
        f'<section title="{escape_attr(one_line(section.title))}" label="{s.label}">'
        f"{escape_text(s.justification)}</section>"
        for section, s in rows
    )
    return f"<topic>{escape_text(one_line(topic))}</topic>\n\n<sections>\n{lines}\n</sections>"


def _clean(justification: str) -> str:
    text = one_line(justification)
    if len(text) > MAX_JUSTIFICATION_CHARS:
        text = text[: MAX_JUSTIFICATION_CHARS - 3].rstrip() + "..."
    return text


def _ask(llm: BaseChatModel, system: str, prompt: str) -> SentimentVerdict:
    try:
        result = llm.with_structured_output(SentimentVerdict).invoke(
            [SystemMessage(system), HumanMessage(prompt)]
        )
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise SentimentError(f"{_MALFORMED} no structured verdict")
        verdict = result if isinstance(result, SentimentVerdict) else SentimentVerdict.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise SentimentError(f"{_MALFORMED} a malformed verdict: {exc}") from exc
    if not _clean(verdict.justification):
        raise SentimentError(f"{_MALFORMED} a verdict without a justification")
    return verdict


def analyse_section(llm: BaseChatModel, topic: str, section: Section) -> SectionSentiment:
    """Sentiment of one section. Raises SentimentError (malformed) or provider errors."""
    verdict = _ask(llm, section_system_prompt(), build_section_prompt(topic, section))
    return SectionSentiment(
        section_id=section.id,
        label=verdict.label,
        justification=_clean(verdict.justification),
        text_hash=section_hash(section),
    )


def analyse_overall(
    llm: BaseChatModel, topic: str, rows: Sequence[tuple[Section, SectionSentiment]]
) -> OverallSentiment:
    """Overall sentiment from the per-section results. Raises like `analyse_section`."""
    verdict = _ask(llm, overall_system_prompt(), build_overall_prompt(topic, rows))
    return OverallSentiment(label=verdict.label, justification=_clean(verdict.justification))


def make_sentiment_node(llm: BaseChatModel | None = None, *, max_workers: int = MAX_WORKERS):
    """Sentiment node bound to `llm`.

    The default is `get_llm(temperature=0)`, created only when something needs analysing.
    """
    if max_workers < 1:
        raise ValueError("max_workers must be at least 1")

    def sentiment(state: AnalysisState) -> dict[str, Any]:
        report = state["report"]
        known = dict(state.get("section_sentiments") or {})
        written = [s for s in report.sections if s.claims]
        # Still valid: written sections whose text is unchanged since they were analysed.
        current = {s.id: known[s.id] for s in written if s.id in known and known[s.id].text_hash == section_hash(s)}
        jobs = [s for s in written if s.id not in current]  # new or edited
        stale = [sid for sid in known if sid not in current]  # edited or no longer written
        if not jobs and not stale and state.get("overall_sentiment") is not None:
            return {}

        model = llm
        if model is None:
            from core.llm import get_llm  # here so importing this module needs no API key

            model = get_llm(temperature=0)

        errors: list[ErrorRecord] = []

        def log(section_id: str | None, message: str) -> None:
            prefix = f"[{section_id}] " if section_id else ""
            errors.append(ErrorRecord(node=NODE_NAME, message=f"{prefix}{message}"))

        def run(section: Section):
            try:
                return analyse_section(model, report.topic, section)
            except _BUG_TYPES:
                raise  # a bug in our code, not a failed LLM call
            except SentimentError as exc:
                return exc
            except Exception as exc:  # provider error for this section only
                logger.warning("Sentiment LLM call failed for %s", section.id, exc_info=True)
                return exc

        new: dict[str, SectionSentiment] = {}
        if jobs:
            # ContextThreadPoolExecutor keeps the LLM calls in the run's LangSmith trace.
            with ContextThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as pool:
                results = list(pool.map(run, jobs))
            failures = [r for r in results if isinstance(r, Exception)]
            if len(failures) == len(jobs):
                raise failures[0]  # nothing could be analysed: fail loudly
            for section, result in zip(jobs, results, strict=True):
                if isinstance(result, SentimentError):
                    log(section.id, f"{result}; section skipped")
                elif isinstance(result, Exception):
                    log(section.id, f"LLM call failed ({type(result).__name__}: {result}); section skipped")
                else:
                    new[section.id] = result

        update: dict[str, Any] = {}
        # None deletes stale entries (merge_by_id); re-analysed ones replace them.
        changes: dict[str, SectionSentiment | None] = {**dict.fromkeys(stale), **new}
        if changes:
            update["section_sentiments"] = changes
        everything = {**current, **new}
        missing = [s.id for s in written if s.id not in everything]
        if missing:
            log(None, f"overall sentiment waits for {len(missing)} section(s): {', '.join(missing)}")
            if changes and state.get("overall_sentiment") is not None:
                update["overall_sentiment"] = None  # it describes the report before these changes
        else:
            rows = [(s, everything[s.id]) for s in written]
            try:
                update["overall_sentiment"] = analyse_overall(model, report.topic, rows)
            except _BUG_TYPES:
                raise
            except Exception as exc:  # malformed or provider error: retried on the next run
                logger.warning("Overall sentiment LLM call failed", exc_info=True)
                log(None, f"overall sentiment failed ({type(exc).__name__}: {exc})")
        if errors:
            update["errors"] = errors
        return update

    return sentiment


sentiment = make_sentiment_node()
