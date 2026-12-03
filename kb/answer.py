"""Grounded answers from a report's knowledge base, with citations, or "I don't know" (T034).

    from kb.answer import answer_question

    answer = answer_question(thread_id, "How fast are EV sales growing?")
    answer.status       # "answered" | "not_found"
    answer.text         # "Sales grew 40% in 2025 [1]."  (plain text: renderers escape it)
    answer.citations    # [Citation(number=1, section_title="Market size", source_urls=[...], ...)]

Rules:

* Retrieval first (`kb.retriever.retrieve`: `RETRIEVER_K`, `RETRIEVER_MIN_SCORE`). When
  no chunk clears the threshold the answer is "I don't know" and the LLM is not called.
* The LLM (`get_llm(temperature=0)`, system prompt `prompts/answer.md`) sees only the
  question and the retrieved chunks, each as `<passage id="C1" section="...">`. Both are
  untrusted (the question from the user, the chunks from LLM-written report text), so
  they are escaped like the research prompts. The chunks' `[S#]` markers are removed:
  answers cite passages, and each passage maps to one section and its sources.
* No citation, no claim: every answer paragraph must cite at least one retrieved
  passage (`[C1]`, `[C1, C3]`). A paragraph without a valid marker, or with a URL, is
  dropped. If the model says the passages don't answer the question (`found=false`), or
  no paragraph survives, the answer is "I don't know".
* Markers are renumbered `[1]`, `[2]`... by first use. Each number is a `Citation`: the
  passage's section (id and title) and the sources its claims cite (ids and URLs).
  Citations are built from the retrieved chunks only, never from model text, so a
  source can't be invented.

`answer_from_chunks` does the answering step alone (for callers that retrieved already).
"""

import logging
import re
from collections.abc import Sequence
from functools import lru_cache
from typing import Any, Literal

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agents.research.prompting import escape_attr, escape_text, one_line
from agents.research.writer import URL_PATTERN, decode_entities
from core.citations import rewrite_citations, strip_citations
from core.config import PROJECT_ROOT
from kb.retriever import ScoredChunk, retrieve

logger = logging.getLogger(__name__)

PROMPT_PATH = PROJECT_ROOT / "prompts" / "answer.md"
NOT_FOUND = "I don't know: the report doesn't cover that."
_MALFORMED = "LLM returned"
_PASSAGE_ID = re.compile(r"\bC\d+\b")

AnswerStatus = Literal["answered", "not_found"]
# Why an answer is "I don't know": nothing retrieved above the threshold, the model said
# the passages don't answer the question, or none of its paragraphs cited a passage.
NotFoundReason = Literal["no_relevant_chunks", "not_in_passages", "no_cited_paragraph"]


class AnswerDraft(BaseModel):
    """The LLM's answer (structured output)."""

    found: bool = Field(description="True only if the passages answer the question, fully or in part.")
    paragraphs: list[str] = Field(
        default_factory=list,
        description="The answer paragraphs, each citing passages with markers such as [C1] or [C1, C3].",
    )


class AnswerError(Exception):
    """The LLM did not return a usable answer."""


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Citation(_Model):
    """What one citation number in the answer points to: a report section and its sources."""

    number: int = Field(ge=1)
    chunk_id: str
    section_id: str
    section_title: str
    source_ids: list[str]
    source_urls: list[str]


class Context(_Model):
    """A retrieved chunk the answer was given (for evaluation: faithfulness, context
    precision/recall). `text` is the chunk's text (title line included) without the claims'
    [S#] markers. Chat history doesn't store it (`kb.sessions`)."""

    chunk_id: str
    section_id: str
    score: float
    text: str = ""


class Answer(_Model):
    """A grounded answer, or "I don't know" (`status="not_found"`, `text=NOT_FOUND`)."""

    question: str
    status: AnswerStatus
    text: str = Field(description="Plain text with citation numbers such as [1] or [1, 2].")
    citations: list[Citation] = Field(default_factory=list)
    reason: NotFoundReason | None = None
    contexts: list[Context] = Field(default_factory=list)
    dropped: list[str] = Field(default_factory=list, description="Why answer paragraphs were dropped.")

    @property
    def answered(self) -> bool:
        return self.status == "answered"


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def passage_ids(chunks: Sequence[ScoredChunk]) -> list[str]:
    """`C1`, `C2`, ... for the retrieved chunks, in retrieval order."""
    return [f"C{n}" for n in range(1, len(chunks) + 1)]


def _body(hit: ScoredChunk) -> str:
    """The chunk's text without its title line and without the claims' [S#] markers."""
    chunk = hit.chunk
    body = chunk.text.removeprefix(chunk.section_title).strip()
    return strip_citations(body, chunk.source_ids)


def build_prompt(question: str, chunks: Sequence[ScoredChunk]) -> str:
    """User message: the question and the retrieved passages, tagged and escaped."""
    passages = "\n".join(
        f'<passage id="{pid}" section="{escape_attr(one_line(hit.chunk.section_title))}">'
        f"{escape_text(_body(hit))}</passage>"
        for pid, hit in zip(passage_ids(chunks), chunks, strict=True)
    )
    return f"<question>{escape_text(one_line(question))}</question>\n\n<passages>\n{passages}\n</passages>"


def _ask(llm: BaseChatModel, prompt: str, config: RunnableConfig | None) -> AnswerDraft:
    messages = [SystemMessage(load_system_prompt()), HumanMessage(prompt)]
    try:
        result = llm.with_structured_output(AnswerDraft).invoke(messages, config=config)
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise AnswerError(f"{_MALFORMED} no structured answer")
        return result if isinstance(result, AnswerDraft) else AnswerDraft.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise AnswerError(f"{_MALFORMED} a malformed answer: {exc}") from exc


def check_paragraph(text: str, allowed: set[str]) -> tuple[str | None, list[str], str | None]:
    """One answer paragraph -> (cleaned text, cited passage ids, None), or (None, [], reason).

    Complete HTML entities the model copied are decoded first; unknown markers are removed.
    """
    text, clean = decode_entities(text)
    text = one_line(text)
    if not text:
        return None, [], None
    if not clean:
        return None, [], "paragraph contains encoded markup"
    if URL_PATTERN.search(text):
        return None, [], "paragraph contains a URL"
    cited: list[str] = []

    def keep_known(ids: list[str]) -> list[str]:
        known = [i for i in ids if i in allowed]
        cited.extend(known)
        return known

    # Any `C<n>` counts as a passage id here, so a marker that also cites a passage we
    # didn't send (e.g. [C1, C9]) is still found; keep_known drops the unknown ids.
    ids = allowed | set(_PASSAGE_ID.findall(text))
    cleaned = rewrite_citations(text, keep_known, ids)
    if not cited:
        return None, [], "paragraph cites no retrieved passage"
    return cleaned, list(dict.fromkeys(cited)), None


def _not_found(question: str, reason: NotFoundReason, contexts: list[Context], dropped: list[str]) -> Answer:
    return Answer(
        question=question, status="not_found", text=NOT_FOUND, reason=reason, contexts=contexts, dropped=dropped
    )


def answer_from_chunks(
    question: str,
    chunks: Sequence[ScoredChunk],
    *,
    llm: BaseChatModel | None = None,
    config: RunnableConfig | None = None,
) -> Answer:
    """Answer `question` from `chunks` only (see module docstring).

    Raises:
        ValueError: Blank question.
        AnswerError: The LLM answer was malformed.
        ConfigError: No LLM given and the provider's key is missing.
        Provider errors propagate (the API maps them).
    """
    if not question.strip():
        raise ValueError("question must not be empty")
    contexts = [
        Context(
            chunk_id=h.chunk.id,
            section_id=h.chunk.section_id,
            score=h.score,
            text=strip_citations(h.chunk.text, h.chunk.source_ids),
        )
        for h in chunks
    ]
    if not chunks:
        return _not_found(question, "no_relevant_chunks", contexts, [])

    if llm is None:
        from core.llm import get_llm  # here so importing this module needs no API key

        llm = get_llm(temperature=0)
    draft = _ask(llm, build_prompt(question, chunks), config)
    if not draft.found:
        return _not_found(question, "not_in_passages", contexts, [])

    by_pid = dict(zip(passage_ids(chunks), chunks, strict=True))
    numbers: dict[str, int] = {}
    paragraphs: list[str] = []
    dropped: list[str] = []
    for raw in draft.paragraphs:
        text, cited, reason = check_paragraph(raw, set(by_pid))
        if text is None:
            if reason:
                dropped.append(reason)
            continue
        for pid in cited:
            numbers.setdefault(pid, len(numbers) + 1)
        paragraphs.append(rewrite_citations(text, lambda ids: [str(numbers[i]) for i in ids], set(by_pid)))
    if dropped:
        logger.info("Answer paragraphs dropped: %s", "; ".join(dropped))  # reasons only, no text
    if not paragraphs:
        return _not_found(question, "no_cited_paragraph", contexts, dropped)

    citations = [
        Citation(
            number=number,
            chunk_id=by_pid[pid].chunk.id,
            section_id=by_pid[pid].chunk.section_id,
            section_title=by_pid[pid].chunk.section_title,
            source_ids=list(by_pid[pid].chunk.source_ids),
            source_urls=list(by_pid[pid].chunk.source_urls),
        )
        for pid, number in numbers.items()
    ]
    return Answer(
        question=question,
        status="answered",
        text="\n\n".join(paragraphs),
        citations=citations,
        contexts=contexts,
        dropped=dropped,
    )


def answer_question(
    report_id: str,
    question: str,
    *,
    llm: BaseChatModel | None = None,
    k: int | None = None,
    min_score: float | None = None,
    config: RunnableConfig | None = None,
    **retrieve_kwargs: Any,
) -> Answer:
    """Retrieve the report's chunks for `question` and answer from them (or "I don't know").

    Args:
        report_id: The ingested report (`kb.store.ingest_report`).
        question: A standalone question (T035 rewrites follow-ups before calling this).
        llm: Chat model (default `get_llm(temperature=0)`, created only if needed).
        k, min_score: Retrieval limits (default `RETRIEVER_K`, `RETRIEVER_MIN_SCORE`).
        config: RunnableConfig for the LLM call (e.g. `core.tracing.run_config("chat", ...)`).
        **retrieve_kwargs: `embeddings`, `client`, `settings` for `kb.retriever.retrieve`.

    Raises:
        ValueError: Blank question.
        ReportNotIngestedError / EmbeddingsMismatchError: from retrieval.
        AnswerError: The LLM answer was malformed.
    """
    if not question.strip():
        raise ValueError("question must not be empty")
    hits = retrieve(report_id, question, k=k, min_score=min_score, **retrieve_kwargs)
    return answer_from_chunks(question, hits, llm=llm, config=config)


__all__ = [
    "NOT_FOUND",
    "Answer",
    "AnswerDraft",
    "AnswerError",
    "Citation",
    "Context",
    "answer_from_chunks",
    "answer_question",
    "build_prompt",
    "check_paragraph",
]
