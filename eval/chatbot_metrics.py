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
   (NaN) is left out and counted in `RagasScores.failed`.

Answers are scored without their citation numbers. The chatbot and the judge use
`core.llm.get_llm(temperature=0)` unless given (`judge_llm` can differ, so a model doesn't
grade its own answers), and the embeddings are `kb.embeddings.get_embeddings()`. RAGAS's
anonymous usage tracking is switched off (`RAGAS_DO_NOT_TRACK=true`). Judging spends LLM quota: one reference call per answerable question plus
the RAGAS calls (several per sample). A malformed reference answer raises
`ChatbotMetricsError`.
"""

import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import lru_cache
from typing import Any, Literal

from langchain_core.embeddings import Embeddings
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agents.research.prompting import escape_attr, escape_text, one_line
from core.citations import strip_citations
from core.config import PROJECT_ROOT
from core.models import Report
from kb.answer import Answer, answer_question

logger = logging.getLogger(__name__)

PROMPT_PATH = PROJECT_ROOT / "prompts" / "reference_answer.md"
# Free-tier friendly defaults for RAGAS's own concurrency and retries.
RAGAS_MAX_WORKERS = 2
RAGAS_TIMEOUT_SECONDS = 180
RAGAS_MAX_RETRIES = 3
_NUMBER_MARKER = re.compile(r"\s*\[\d+(?:\s*,\s*\d+)*\]")

CaseKind = Literal["answerable", "unanswerable"]


class ChatbotMetricsError(Exception):
    """The judge LLM did not return a usable reference answer."""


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
    status: Literal["answered", "not_found"]
    answer: str
    contexts: list[str] = Field(default_factory=list)
    faithfulness: float | None = None
    answer_relevancy: float | None = None
    context_precision: float | None = None
    context_recall: float | None = None

    @property
    def should_answer(self) -> bool:
        return self.kind == "answerable" and self.in_report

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
    failed: dict[str, int] = Field(default_factory=dict, description="Samples RAGAS returned NaN for.")


class ChatbotMetrics(_Model):
    cases: list[CaseResult]
    refusals: RefusalScores
    ragas: RagasScores


# --- reference answers -----------------------------------------------------------------


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def report_text(report: Report) -> str:
    """The report as tagged plain text (markers removed, escaped) for the reference judge."""
    sections = "\n".join(
        f'<section title="{escape_attr(one_line(section.title))}">\n'
        + "\n".join(escape_text(one_line(strip_citations(c.text, c.source_ids))) for c in section.claims)
        + "\n</section>"
        for section in report.sections
        if section.claims
    )
    return f"<topic>{escape_text(one_line(report.topic))}</topic>\n{sections}"


def build_reference_prompt(question: str, report: Report) -> str:
    return f"<question>{escape_text(one_line(question))}</question>\n\n<report>\n{report_text(report)}\n</report>"


def reference_answer(llm: BaseChatModel, question: str, report: Report) -> str | None:
    """The answer the whole report supports, or None if the report doesn't cover it.

    Raises:
        ChatbotMetricsError: malformed judge output.
    """
    messages = [SystemMessage(load_system_prompt()), HumanMessage(build_reference_prompt(question, report))]
    try:
        result = llm.with_structured_output(ReferenceJudgement).invoke(messages)
        if result is None:
            raise ChatbotMetricsError("LLM returned no structured reference answer")
        judgement = result if isinstance(result, ReferenceJudgement) else ReferenceJudgement.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise ChatbotMetricsError(f"LLM returned a malformed reference answer: {exc}") from exc
    answer = one_line(judgement.answer)
    return answer if judgement.covered and answer else None


# --- running the chatbot -----------------------------------------------------------------


def _plain(answer: Answer) -> str:
    """Answer text without citation numbers (RAGAS judges the statements)."""
    return _NUMBER_MARKER.sub("", answer.text).strip()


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
    the chatbot's answer. `judge_llm` (default: `llm`) writes the references."""
    judge = judge_llm or llm
    cases: list[CaseResult] = []
    for kind in ("answerable", "unanswerable"):
        for question in chat_qa.get(kind, []):
            reference = reference_answer(judge, question, report) if kind == "answerable" else None
            answer = answer_fn(report_id, question, llm=llm, **answer_kwargs)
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
    cases = list(cases)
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


def _ragas_metrics(names: Sequence[str]) -> list[Any]:
    _no_ragas_tracking()
    from ragas.metrics import (  # lazy: RAGAS is heavy and only needed here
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


def _ragas_evaluate(samples: list[dict[str, Any]], names: Sequence[str], *, llm, embeddings, run_config) -> list[dict]:
    """Run `ragas.evaluate` on `samples` (dicts of SingleTurnSample fields); per-sample scores."""
    _no_ragas_tracking()
    from ragas import EvaluationDataset, SingleTurnSample, evaluate

    dataset = EvaluationDataset(samples=[SingleTurnSample(**sample) for sample in samples])
    result = evaluate(
        dataset,
        metrics=_ragas_metrics(names),
        llm=llm,
        embeddings=embeddings,
        run_config=run_config,
        show_progress=False,
        raise_exceptions=False,
    )
    return [{name: row.get(_RAGAS_KEYS[name]) for name in names} for row in result.scores]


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
    if run_config is None:
        _no_ragas_tracking()
        from ragas.run_config import RunConfig

        run_config = RunConfig(
            max_workers=RAGAS_MAX_WORKERS, timeout=RAGAS_TIMEOUT_SECONDS, max_retries=RAGAS_MAX_RETRIES
        )
    scores: dict[int, dict[str, float | None]] = {i: {} for i in range(len(cases))}

    answered = [i for i, c in enumerate(cases) if c.should_answer and not c.refused and c.contexts]
    if answered:
        samples = [
            {"user_input": cases[i].question, "response": cases[i].answer, "retrieved_contexts": cases[i].contexts}
            for i in answered
        ]
        rows = evaluate_fn(samples, ANSWER_METRICS, llm=llm, embeddings=embeddings, run_config=run_config)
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
        rows = evaluate_fn(samples, CONTEXT_METRICS, llm=llm, embeddings=embeddings, run_config=run_config)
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
        ChatbotMetricsError: malformed reference answer.
        ReportNotIngestedError / EmbeddingsMismatchError: from retrieval.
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
    metrics = ChatbotMetrics(cases=cases, refusals=refusal_scores(cases), ragas=ragas_scores(cases))
    logger.info(
        "chatbot_metrics report_id=%s questions=%d correct_refusal=%s false_refusal=%s",
        report_id,
        len(cases),
        metrics.refusals.correct_refusal_rate,
        metrics.refusals.false_refusal_rate,
    )
    return metrics


__all__ = [
    "CaseResult",
    "ChatbotMetrics",
    "ChatbotMetricsError",
    "RagasScores",
    "RefusalScores",
    "chatbot_metrics",
    "ragas_scores",
    "reference_answer",
    "refusal_scores",
    "run_cases",
    "score_with_ragas",
]
