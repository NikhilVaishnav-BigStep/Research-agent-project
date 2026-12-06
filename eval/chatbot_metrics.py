"""Chatbot metrics: RAGAS scores and "I don't know" accuracy (T042).

    import json
    from eval.chatbot_metrics import chatbot_metrics

    case = json.load(open("eval/test_set.json"))["topics"][0]
    ingest_report(report, thread_id)                       # the chatbot answers from this
    m = chatbot_metrics(thread_id, report, case["chat_qa"])
    m.ragas.faithfulness, m.ragas.answer_relevancy, m.ragas.context_precision, m.ragas.context_recall
    m.refusals.correct_refusal_rate, m.refusals.false_refusal_rate

Brief, Module 4 (chatbot quality): faithfulness, answer relevancy, context precision /
recall, and whether the bot says "I don't know" when it should.

How a run works:

1. **Questions** come from the test set's `chat_qa`: `answerable` ones a good report on
   the topic contains, and `unanswerable` ones the bot must decline.
2. **Reference answers.** The test set has none, and a given report may not cover every
   "answerable" question. So for each answerable question an LLM judge (prompt
   `prompts/reference_answer.md`) reads the *whole report* and either writes the answer
   the report supports or says it isn't covered. Covered questions are the ones the bot
   should answer; uncovered ones join the unanswerable ones as questions it should
   decline (counted apart as `not_in_report`).
3. **The chatbot** answers each question on its own (`kb.answer.answer_question`, no chat
   history), which records the answer and the retrieved chunks.
4. **"I don't know" accuracy:** `correct_refusal_rate` = declined / should decline;
   `false_refusal_rate` = declined / should answer. Each is None when its group is empty.
5. **RAGAS** (`ragas.evaluate`, the judge LLM and embeddings wrapped by RAGAS), on the
   questions the bot should answer:
   * `faithfulness` (claims in the answer backed by the retrieved chunks) and
     `answer_relevancy` (the answer addresses the question): only where the bot answered;
     a declined question has no answer to score (its miss is in `false_refusal_rate`).
   * `context_precision` (relevant chunks ranked high, against the reference) and
     `context_recall` (the reference is covered by the chunks): every question the bot
     should answer. Nothing retrieved scores 0 for both, without a RAGAS call.
   Each score is the mean over the questions it applies to; a sample RAGAS couldn't score
   (NaN: unparseable judge output or a RAGAS timeout) is left out and counted in
   `RagasScores.failed`.

Errors. A question whose reference or answer comes back malformed (`ChatbotMetricsError`,
`AnswerError`, or a clipped report the judge found no answer in) is marked `status="error"`, left out of every score and listed in
`ChatbotMetrics.errors`; the other questions still count. Provider errors (rate limit,
auth, network) propagate, from the chatbot, the judge and RAGAS alike: RAGAS would turn
them into NaN, so its LLM errors (a callback) and embeddings errors (`SymmetricEmbeddings`)
are recorded and, if any score is
missing, the first one is raised once `ragas.evaluate` returns. Scores are never silently
based on the survivors. RAGAS itself doesn't retry (`RAGAS_MAX_RETRIES = 0`): the SDKs do.

Answers are scored without their citation numbers, and contexts without the claims'
`[S#]` markers. The chatbot and the judge use `core.llm.get_llm(temperature=0)` unless
given (`judge_llm` can differ, so a model doesn't grade its own answers). The embeddings
are `kb.embeddings.get_embeddings()`; RAGAS gets them through `SymmetricEmbeddings`,
because answer relevancy compares the question (`embed_query`) with generated questions
(`embed_documents`), and bge adds its query instruction to the first only. The reference
judge gets the report clipped to `MAX_SECTION_CHARS` per section and `MAX_REPORT_CHARS`
in all, so one call fits free-tier limits; a question it finds no answer for in a clipped
report (a section shortened or left out) is an `error` (`ReportTooLongError`), not "not in the report". RAGAS's anonymous usage tracking is switched
off (`RAGAS_DO_NOT_TRACK=true`). Judging spends LLM quota: one reference call per
answerable question plus the RAGAS calls (several per sample).

RAGAS is an optional dependency (`uv sync --group eval`); it is imported only when the
RAGAS scores are computed.
"""

import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import lru_cache
from typing import Any, Literal

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.embeddings import Embeddings
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agents.research.prompting import escape_attr, escape_text, one_line
from core.citations import strip_citations
from core.config import PROJECT_ROOT
from core.models import Report
from kb.answer import Answer, AnswerError, answer_question

logger = logging.getLogger(__name__)

PROMPT_PATH = PROJECT_ROOT / "prompts" / "reference_answer.md"
# The reference judge's input: each section's text is clipped, and sections stop once
# the report reaches the total (about 5k tokens), so one call fits free-tier limits.
MAX_SECTION_CHARS = 3000
MAX_REPORT_CHARS = 20000
# Free-tier friendly defaults for RAGAS's own concurrency. RAGAS doesn't retry: the LLM
# SDKs already retry 429/5xx (LLM_MAX_RETRIES), and a second layer would multiply attempts.
RAGAS_MAX_WORKERS = 2
RAGAS_TIMEOUT_SECONDS = 180
RAGAS_MAX_RETRIES = 0
_NUMBER_MARKER = re.compile(r"\s*\[(\d+(?:\s*,\s*\d+)*)\]")

CaseKind = Literal["answerable", "unanswerable"]


class ChatbotMetricsError(Exception):
    """The judge LLM did not return a usable reference answer."""


class ReportTooLongError(ChatbotMetricsError):
    """The judge saw only part of a clipped report and found no answer there, so whether
    the report covers the question is unknown."""


class RagasNotInstalledError(ImportError):
    """RAGAS is an optional dependency: `uv sync --group eval`."""


class ReferenceJudgement(BaseModel):
    """The judge's reference answer for one question (structured output)."""

    covered: bool = Field(description="True only if the report answers the question, fully or in part.")
    answer: str = Field(default="", description="The answer the report supports; empty if not covered.")


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CaseResult(_Model):
    """One test question: what was expected, what the chatbot did, and its RAGAS scores."""

    question: str
    kind: CaseKind
    in_report: bool = Field(description="The judge found the answer in the report (always False if unanswerable).")
    reference: str | None = None
    status: Literal["answered", "not_found", "error"]
    answer: str
    contexts: list[str] = Field(default_factory=list)
    error: str | None = Field(default=None, description="Why the question couldn't be evaluated (status error).")
    faithfulness: float | None = None
    answer_relevancy: float | None = None
    context_precision: float | None = None
    context_recall: float | None = None

    @property
    def evaluated(self) -> bool:
        return self.status != "error"

    @property
    def should_answer(self) -> bool:
        return self.evaluated and self.kind == "answerable" and self.in_report

    @property
    def refused(self) -> bool:
        return self.status == "not_found"


class RefusalScores(_Model):
    """"I don't know" accuracy. Rates are None when their group is empty."""

    correct_refusal_rate: float | None
    false_refusal_rate: float | None
    should_refuse: int = Field(description="Unanswerable questions plus answerable ones the report doesn't cover.")
    should_answer: int
    not_in_report: int = Field(description="Answerable questions the judge found no answer for in the report.")
    answered_unanswerable: list[str] = Field(default_factory=list, description="Should have declined, answered.")
    refused_answerable: list[str] = Field(default_factory=list, description="Should have answered, declined.")


class RagasScores(_Model):
    """Mean RAGAS scores (0-1, None when nothing could be scored) and how many were scored."""

    faithfulness: float | None
    answer_relevancy: float | None
    context_precision: float | None
    context_recall: float | None
    scored: dict[str, int] = Field(default_factory=dict)
    failed: dict[str, int] = Field(
        default_factory=dict, description="Samples RAGAS returned NaN for (unparseable judge output, timeout)."
    )


class ChatbotMetrics(_Model):
    cases: list[CaseResult]
    refusals: RefusalScores
    ragas: RagasScores
    errors: list[str] = Field(default_factory=list, description="Questions left out: malformed reference or answer.")


# --- reference answers -----------------------------------------------------------------


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _clip_escaped(text: str, limit: int) -> str:
    """Clip already-escaped text without cutting an entity such as `&lt;` in half."""
    if len(text) <= limit:
        return text
    return re.sub(r"&[a-z]*$", "", text[: limit - 3]).rstrip() + "..."


def _report_text(report: Report) -> tuple[str, bool]:
    """(text, clipped): see `report_text`. `clipped` is True when the judge doesn't see the
    whole report: a section was shortened to MAX_SECTION_CHARS or left out."""
    topic = f"<topic>{escape_text(one_line(report.topic))}</topic>"
    parts = [topic]
    size = len(topic)
    clipped = False
    written = [section for section in report.sections if section.claims]
    for n, section in enumerate(written):
        text = escape_text("\n".join(one_line(strip_citations(c.text, c.source_ids)) for c in section.claims))
        shown = _clip_escaped(text, MAX_SECTION_CHARS)
        block = f'<section title="{escape_attr(one_line(section.title))}">\n{shown}\n</section>'
        if n and size + 1 + len(block) > MAX_REPORT_CHARS:
            logger.warning(
                "chatbot_metrics.report_clipped sections_left_out=%d max_chars=%d", len(written) - n, MAX_REPORT_CHARS
            )
            return "\n".join(parts), True
        if shown != text:
            clipped = True
            logger.warning("chatbot_metrics.section_clipped max_chars=%d", MAX_SECTION_CHARS)
        parts.append(block)
        size += 1 + len(block)
    return "\n".join(parts), clipped


def report_text(report: Report) -> str:
    """The report as tagged plain text (markers removed, escaped) for the reference judge:
    each section's escaped text clipped to MAX_SECTION_CHARS, and no more sections once the
    whole text (topic line and separators included) would pass MAX_REPORT_CHARS (logged).
    The first section is always kept."""
    return _report_text(report)[0]


def build_reference_prompt(question: str, report: Report) -> str:
    return _reference_prompt(question, _report_text(report)[0])


def _reference_prompt(question: str, text: str) -> str:
    return f"<question>{escape_text(one_line(question))}</question>\n\n<report>\n{text}\n</report>"


def reference_answer(llm: BaseChatModel, question: str, report: Report) -> str | None:
    """The answer the report supports, or None if the report doesn't cover it.

    Raises:
        ChatbotMetricsError: malformed judge output.
        ReportTooLongError: the report was clipped and the judge found no answer in the
            part it saw (later sections might hold it).
    """
    text, clipped = _report_text(report)
    messages = [SystemMessage(load_system_prompt()), HumanMessage(_reference_prompt(question, text))]
    try:
        result = llm.with_structured_output(ReferenceJudgement).invoke(messages)
        if result is None:
            raise ChatbotMetricsError("LLM returned no structured reference answer")
        judgement = result if isinstance(result, ReferenceJudgement) else ReferenceJudgement.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise ChatbotMetricsError(f"LLM returned a malformed reference answer: {exc}") from exc
    answer = one_line(judgement.answer)
    if judgement.covered and answer:
        return answer
    if clipped:
        raise ReportTooLongError("not in the part of the report the judge saw (report clipped)")
    return None


# --- running the chatbot -----------------------------------------------------------------


def _plain(answer: Answer) -> str:
    """Answer text without its citation numbers (RAGAS judges the statements). Only
    markers whose numbers are all the answer's citations go: "[2024]" stays."""
    numbers = {c.number for c in answer.citations}

    def drop(match: re.Match[str]) -> str:
        cited = {int(n) for n in match.group(1).split(",")}
        return "" if cited <= numbers else match.group(0)

    return _NUMBER_MARKER.sub(drop, answer.text).strip()


def _error_case(question: str, kind: CaseKind, reference: str | None, error: Exception) -> CaseResult:
    logger.warning("chatbot_metrics.question_failed kind=%s error=%s", kind, type(error).__name__)
    return CaseResult(
        question=question,
        kind=kind,
        in_report=reference is not None,
        reference=reference,
        status="error",
        answer="",
        error=f"{type(error).__name__}: {error}",
    )


def run_cases(
    report_id: str,
    report: Report,
    chat_qa: Mapping[str, Sequence[str]],
    *,
    llm: BaseChatModel,
    judge_llm: BaseChatModel | None = None,
    answer_fn: Callable[..., Answer] = answer_question,
    **answer_kwargs: Any,
) -> list[CaseResult]:
    """Ask the chatbot (`llm`) every test question and record the judge's reference and
    the chatbot's answer. `judge_llm` (default: `llm`) writes the references.

    A malformed reference or answer marks that question `status="error"` and the run goes
    on; provider errors propagate."""
    judge = judge_llm or llm
    cases: list[CaseResult] = []
    for kind in ("answerable", "unanswerable"):
        for question in chat_qa.get(kind, []):
            reference = None
            try:
                if kind == "answerable":
                    reference = reference_answer(judge, question, report)
                answer = answer_fn(report_id, question, llm=llm, **answer_kwargs)
            except (ChatbotMetricsError, AnswerError) as exc:
                cases.append(_error_case(question, kind, reference, exc))
                continue
            cases.append(
                CaseResult(
                    question=question,
                    kind=kind,
                    in_report=reference is not None,
                    reference=reference,
                    status=answer.status,
                    answer=_plain(answer) if answer.answered else answer.text,
                    contexts=[c.text for c in answer.contexts if c.text],
                )
            )
    return cases


# --- "I don't know" accuracy -------------------------------------------------------------


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def refusal_scores(cases: Iterable[CaseResult]) -> RefusalScores:
    """Rates over the evaluated questions (`status="error"` ones are left out)."""
    cases = [c for c in cases if c.evaluated]
    refuse = [c for c in cases if not c.should_answer]
    answer = [c for c in cases if c.should_answer]
    answered_wrongly = [c.question for c in refuse if not c.refused]
    refused_wrongly = [c.question for c in answer if c.refused]
    return RefusalScores(
        correct_refusal_rate=_rate(len(refuse) - len(answered_wrongly), len(refuse)),
        false_refusal_rate=_rate(len(refused_wrongly), len(answer)),
        should_refuse=len(refuse),
        should_answer=len(answer),
        not_in_report=sum(1 for c in cases if c.kind == "answerable" and not c.in_report),
        answered_unanswerable=answered_wrongly,
        refused_answerable=refused_wrongly,
    )


# --- RAGAS --------------------------------------------------------------------------------

ANSWER_METRICS = ("faithfulness", "answer_relevancy")
CONTEXT_METRICS = ("context_precision", "context_recall")


def _no_ragas_tracking() -> None:
    """RAGAS sends anonymous usage events to its servers unless RAGAS_DO_NOT_TRACK is
    true; keep them off (like Chroma's telemetry) unless someone sets it explicitly."""
    os.environ.setdefault("RAGAS_DO_NOT_TRACK", "true")


def _require_ragas() -> None:
    _no_ragas_tracking()
    try:
        import ragas  # noqa: F401  (lazy: RAGAS is heavy, optional and only needed here)
    except ImportError as exc:
        raise RagasNotInstalledError("RAGAS is not installed: run `uv sync --group eval`") from exc


def _ragas_metrics(names: Sequence[str]) -> list[Any]:
    _require_ragas()
    from ragas.metrics import (
        Faithfulness,
        LLMContextPrecisionWithReference,
        LLMContextRecall,
        ResponseRelevancy,
    )

    factories = {
        "faithfulness": Faithfulness,
        "answer_relevancy": ResponseRelevancy,
        "context_precision": LLMContextPrecisionWithReference,
        "context_recall": LLMContextRecall,
    }
    return [factories[name]() for name in names]


# RAGAS's own metric names, as they appear in EvaluationResult.scores.
_RAGAS_KEYS = {
    "faithfulness": "faithfulness",
    "answer_relevancy": "answer_relevancy",
    "context_precision": "llm_context_precision_with_reference",
    "context_recall": "context_recall",
}


class _LLMErrors(BaseCallbackHandler):
    """Records the errors of the LLM calls RAGAS makes (it turns them into NaN)."""

    def __init__(self) -> None:
        self.errors: list[Exception] = []

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        if isinstance(error, Exception):  # not a cancellation (RAGAS's own timeout)
            self.errors.append(error)


class SymmetricEmbeddings(Embeddings):
    """Embeds queries exactly like documents. RAGAS answer relevancy compares the question
    (`embed_query`) with questions generated from the answer (`embed_documents`); bge adds
    its retrieval instruction to queries only, which would skew that similarity low.

    Also records the provider errors of its calls in `errors`: embeddings fire no LangChain
    callbacks, and RAGAS would turn them into NaN like LLM errors."""

    def __init__(self, inner: Embeddings) -> None:
        self.inner = inner
        self.errors: list[Exception] = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        try:
            return self.inner.embed_documents(texts)
        except Exception as exc:
            self.errors.append(exc)
            raise

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


def _ragas_evaluate(samples: list[dict[str, Any]], names: Sequence[str], *, llm, embeddings, run_config) -> list[dict]:
    """Run `ragas.evaluate` on `samples` (dicts of SingleTurnSample fields); per-sample scores.

    If an LLM or embeddings call failed (rate limit, auth, network...) and a score is
    missing, the first such error is raised instead of returning NaN for it. An error that a retry recovered
    from (when `run_config` allows RAGAS retries) costs no score and isn't raised."""
    _require_ragas()
    from ragas import EvaluationDataset, SingleTurnSample, evaluate
    from ragas.llms import LangchainLLMWrapper

    # evaluate() wraps only real chat models; core.llm's FallbackLLM would reach RAGAS raw and
    # fail inside LangChain (every score NaN), so wrap explicitly.
    llm = LangchainLLMWrapper(llm)
    dataset = EvaluationDataset(samples=[SingleTurnSample(**sample) for sample in samples])
    llm_errors = _LLMErrors()
    embedding_errors = embeddings.errors if isinstance(embeddings, SymmetricEmbeddings) else []
    seen_embedding_errors = len(embedding_errors)
    result = evaluate(
        dataset,
        metrics=_ragas_metrics(names),
        llm=llm,
        embeddings=embeddings,
        run_config=run_config,
        show_progress=False,
        raise_exceptions=False,  # an unparseable answer is one NaN, not a failed run
        callbacks=[llm_errors],
    )
    rows = [{name: row.get(_RAGAS_KEYS[name]) for name in names} for row in result.scores]
    errors = llm_errors.errors + embedding_errors[seen_embedding_errors:]
    if errors:
        logger.warning("chatbot_metrics.ragas_provider_errors count=%d", len(errors))
        if any(_score(value) is None for row in rows for value in row.values()):
            raise errors[0]
    return rows


def _score(value: Any) -> float | None:
    """A RAGAS value as a float in [0, 1], or None for NaN / missing."""
    if value is None:
        return None
    value = float(value)
    return None if math.isnan(value) else value


def score_with_ragas(
    cases: list[CaseResult],
    *,
    llm: BaseChatModel,
    embeddings: Embeddings,
    evaluate_fn: Callable[..., list[dict]] = _ragas_evaluate,
    run_config: Any = None,
) -> list[CaseResult]:
    """`cases` with their RAGAS scores filled in (see the module docstring)."""
    embeddings = SymmetricEmbeddings(embeddings) if embeddings is not None else None
    config = run_config

    def evaluate(samples: list[dict[str, Any]], names: Sequence[str]) -> list[dict]:
        nonlocal config
        if config is None:  # built only when there is something to score (RAGAS is optional)
            _require_ragas()
            from ragas.run_config import RunConfig

            config = RunConfig(
                max_workers=RAGAS_MAX_WORKERS, timeout=RAGAS_TIMEOUT_SECONDS, max_retries=RAGAS_MAX_RETRIES
            )
        return evaluate_fn(samples, names, llm=llm, embeddings=embeddings, run_config=config)

    scores: dict[int, dict[str, float | None]] = {i: {} for i in range(len(cases))}

    answered = [i for i, c in enumerate(cases) if c.should_answer and not c.refused and c.contexts]
    if answered:
        samples = [
            {"user_input": cases[i].question, "response": cases[i].answer, "retrieved_contexts": cases[i].contexts}
            for i in answered
        ]
        rows = evaluate(samples, ANSWER_METRICS)
        for i, row in zip(answered, rows, strict=True):
            scores[i].update({name: _score(row.get(name)) for name in ANSWER_METRICS})

    to_answer = [i for i, c in enumerate(cases) if c.should_answer]
    with_contexts = [i for i in to_answer if cases[i].contexts]
    for i in to_answer:
        if not cases[i].contexts:  # nothing retrieved: no relevant chunk, nothing of the reference covered
            scores[i].update({"context_precision": 0.0, "context_recall": 0.0})
    if with_contexts:
        samples = [
            {
                "user_input": cases[i].question,
                "retrieved_contexts": cases[i].contexts,
                "reference": cases[i].reference,
            }
            for i in with_contexts
        ]
        rows = evaluate(samples, CONTEXT_METRICS)
        for i, row in zip(with_contexts, rows, strict=True):
            scores[i].update({name: _score(row.get(name)) for name in CONTEXT_METRICS})

    return [case.model_copy(update=scores[i]) for i, case in enumerate(cases)]


def ragas_scores(cases: Iterable[CaseResult]) -> RagasScores:
    """Means of the per-case scores; NaN samples are counted in `failed`, not averaged."""
    cases = list(cases)
    means: dict[str, float | None] = {}
    scored: dict[str, int] = {}
    failed: dict[str, int] = {}
    for name in (*ANSWER_METRICS, *CONTEXT_METRICS):
        applies = [
            c
            for c in cases
            if c.should_answer and (name in CONTEXT_METRICS or (not c.refused and c.contexts))
        ]
        values = [getattr(c, name) for c in applies if getattr(c, name) is not None]
        means[name] = sum(values) / len(values) if values else None
        scored[name] = len(values)
        failed[name] = len(applies) - len(values)
    return RagasScores(**means, scored=scored, failed=failed)


# --- all together -------------------------------------------------------------------------


def chatbot_metrics(
    report_id: str,
    report: Report,
    chat_qa: Mapping[str, Sequence[str]],
    *,
    llm: BaseChatModel | None = None,
    judge_llm: BaseChatModel | None = None,
    embeddings: Embeddings | None = None,
    evaluate_fn: Callable[..., list[dict]] = _ragas_evaluate,
    run_config: Any = None,
    **answer_kwargs: Any,
) -> ChatbotMetrics:
    """Chatbot metrics for one ingested report and its test questions.

    Args:
        report_id: The report as ingested (`kb.store.ingest_report`), e.g. the thread_id.
        report: The same report (for the reference answers).
        chat_qa: `{"answerable": [...], "unanswerable": [...]}` from `eval/test_set.json`.
        llm: The chatbot's model (default `get_llm(temperature=0)`).
        judge_llm: Model for the reference answers and RAGAS (default: `llm`). A
            different model avoids a model grading its own answers.
        embeddings: For RAGAS answer relevancy (default `get_embeddings()`).
        evaluate_fn, run_config: RAGAS hooks (tests pass a fake `evaluate_fn`).
        **answer_kwargs: `k`, `min_score`, `client`, `settings`... for `answer_question`.

    Raises:
        ReportNotIngestedError / EmbeddingsMismatchError: from retrieval.
        Provider errors (rate limit, auth, network): from the chatbot, the judge or RAGAS.
        RagasNotInstalledError: `uv sync --group eval` wasn't run.
    """
    if llm is None:
        from core.llm import get_llm

        llm = get_llm(temperature=0)
    if embeddings is None:
        from kb.embeddings import get_embeddings

        embeddings = get_embeddings()
    if "embeddings" not in answer_kwargs:
        answer_kwargs["embeddings"] = embeddings  # retrieval must use the ingest model
    judge = judge_llm or llm
    cases = run_cases(report_id, report, chat_qa, llm=llm, judge_llm=judge, **answer_kwargs)
    cases = score_with_ragas(cases, llm=judge, embeddings=embeddings, evaluate_fn=evaluate_fn, run_config=run_config)
    metrics = ChatbotMetrics(
        cases=cases,
        refusals=refusal_scores(cases),
        ragas=ragas_scores(cases),
        errors=[c.question for c in cases if not c.evaluated],
    )
    logger.info(
        "chatbot_metrics report_id=%s questions=%d errors=%d correct_refusal=%s false_refusal=%s",
        report_id,
        len(cases),
        len(metrics.errors),
        metrics.refusals.correct_refusal_rate,
        metrics.refusals.false_refusal_rate,
    )
    return metrics


__all__ = [
    "CaseResult",
    "ChatbotMetrics",
    "ChatbotMetricsError",
    "RagasNotInstalledError",
    "RagasScores",
    "RefusalScores",
    "ReportTooLongError",
    "SymmetricEmbeddings",
    "chatbot_metrics",
    "ragas_scores",
    "reference_answer",
    "refusal_scores",
    "run_cases",
    "score_with_ragas",
]
