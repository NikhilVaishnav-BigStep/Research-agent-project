"""Request and response bodies for the research API.

    from api.schemas import ResearchRequest, RunResponse

    ResearchRequest(topic="  EV two-wheelers in India  ").topic   # "EV two-wheelers in India"

Responses reuse the domain models (`Outline`, `Report`, `ErrorRecord`) so the API
returns exactly what the graph produced; `Report` re-checks citation integrity. The
outline-decision body is T017's `OutlineDecision` (agents/research/approval.py).

Every error response is an `ErrorResponse` (see api/errors.py), and a failed run's
`RunResponse.error` is the same `ErrorDetail`.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agents.analysis.state import OverallSentiment, Recommendations, SectionSentiment, SourceSentiment
from agents.research.state import ChangeRequest, ErrorRecord, Outline
from core.models import Report
from kb.answer import AnswerStatus, Citation, NotFoundReason

# awaiting_approval: paused after the planner (T017) until POST /research/{id}/outline.
RunStatus = Literal["awaiting_approval", "running", "completed", "failed"]

# Error codes of the common error format: HTTP errors (api/errors.py) and run errors
# (`RunResponse.error`: RUN_FAILED, RUN_STOPPED, INTEGRITY_FAILED).
ErrorCode = Literal[
    "VALIDATION_ERROR",
    "NOT_FOUND",
    "METHOD_NOT_ALLOWED",
    "RUN_CONFLICT",
    "TOO_MANY_RUNS",
    "PLANNER_ERROR",
    "PROVIDER_ERROR",
    "PROVIDER_RATE_LIMITED",
    "PROVIDER_AUTH_FAILED",
    "CONFIG_ERROR",
    "INTERNAL_ERROR",
    "HTTP_ERROR",
    "RUN_FAILED",
    "RUN_STOPPED",
    "INTEGRITY_FAILED",
    "NOT_INGESTED",
    "REINGEST_REQUIRED",
    "SESSION_CONFLICT",
    "ANSWER_ERROR",
    "ANALYSIS_ERROR",
    "NOT_ANALYSED",
]


class FieldError(BaseModel):
    """Where a request failed validation (pydantic's `loc`) and why (its `msg`).

    Pydantic's `input` is left out. Its own messages don't quote the value; validators on
    request bodies must not either.
    """

    loc: list[str | int]
    message: str


class ErrorDetail(BaseModel):
    """A machine-readable `code` plus a short message that is safe to show."""

    model_config = ConfigDict(frozen=True)

    code: ErrorCode
    message: str
    # Only on 422, and left out of the body otherwise.
    fields: list[FieldError] | None = Field(default=None, exclude_if=lambda v: v is None)


class ErrorResponse(BaseModel):
    """The body of every error response: `{"error": {"code": ..., "message": ...}}`."""

    error: ErrorDetail


class ResearchRequest(BaseModel):
    """Body of `POST /research`. The topic is stripped; blank or > 500 chars is a 422."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    # Capped to bound the token cost of one run.
    topic: str = Field(min_length=1, max_length=500)


class StartResponse(BaseModel):
    """Returned by `POST /research`: the planned outline, waiting for approval."""

    thread_id: str
    status: RunStatus
    outline: Outline


class DecisionResponse(BaseModel):
    """Returned by `POST /research/{thread_id}/outline` once the run resumes."""

    thread_id: str
    status: RunStatus


class RunResponse(BaseModel):
    """Returned by `GET /research/{thread_id}`: status, outline and (when built) the report."""

    thread_id: str
    status: RunStatus
    topic: str
    outline: Outline | None
    report: Report | None
    version: int
    errors: list[ErrorRecord]
    error: ErrorDetail | None = None


# --- Knowledge base and chat (T036) --------------------------------------------------


class IngestResponse(BaseModel):
    """Returned by `POST /kb/{thread_id}/ingest`: what was stored for the run's report."""

    report_id: str
    sections: int = Field(description="Verified sections ingested.")
    chunks: int
    embeddings: str = Field(description="The embeddings model the collection was built with.")


class ChatRequest(BaseModel):
    """Body of `POST /chat/{thread_id}`. Omit `session_id` to start a new conversation."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    question: str = Field(min_length=1, max_length=500)
    session_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="From an earlier reply, to ask a follow-up in the same conversation.",
    )


class ChatResponse(BaseModel):
    """Returned by `POST /chat/{thread_id}`: a grounded answer with citations, or "I don't know".

    `answer` is plain text with citation numbers ([1], [1, 2]); each number is described in
    `citations` (report section and sources). Clients must escape `answer` when rendering.
    """

    session_id: str
    question: str
    standalone_question: str = Field(description="The question that was searched (follow-ups are rewritten).")
    status: AnswerStatus
    answer: str
    citations: list[Citation]
    reason: NotFoundReason | None = None


# --- Analysis of a finished report (T030) -------------------------------------------


class AnalysisResponse(BaseModel):
    """Returned by `POST /analysis/{thread_id}` and `GET /analysis/{thread_id}`.

    `report` is the report that was analysed (verified sections only); every result points
    into it by section ID or source ID. `stale` is True when the run's report has changed
    since (e.g. after feedback): run the analysis again. Justifications and recommendation
    texts are LLM output in plain text: clients must escape them when rendering.
    """

    thread_id: str
    report: Report
    stale: bool = False
    section_sentiments: list[SectionSentiment] = Field(description="In report order.")
    overall_sentiment: OverallSentiment | None
    source_sentiments: list[SourceSentiment] = Field(description="Cited sources, in reference order.")
    recommendations: Recommendations | None
    errors: list[ErrorRecord]


# --- Feedback on a finished report (T020) -------------------------------------------


class FeedbackRequest(BaseModel):
    """Body of `POST /research/{thread_id}/feedback`: one change request.

    `section_id` (optional) fixes the target section; otherwise the router finds it
    from the instruction ("Make section 3 more detailed").
    """

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    instruction: str = Field(min_length=1, max_length=1000)
    section_id: str | None = Field(default=None, min_length=1, max_length=200)


class FeedbackResponse(BaseModel):
    """Returned by `POST /research/{thread_id}/feedback`: how the request was handled and
    the updated run (its `report` and `version`)."""

    thread_id: str
    change: ChangeRequest
    run: RunResponse

