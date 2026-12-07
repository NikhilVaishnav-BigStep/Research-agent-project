"""One error format for every error the API returns.

Every non-2xx response has this body (`fields` only for 422):

    {"error": {"code": "VALIDATION_ERROR",
               "message": "The request is invalid; see fields.",
               "fields": [{"loc": ["body", "topic"], "message": "String should have at least 1 character"}]}}

| Status | `code`                  | When |
|--------|-------------------------|------|
| 404    | `NOT_FOUND`             | Unknown `thread_id` or route |
| 404    | `NOT_ANALYSED`          | `GET /analysis/{id}` for a run that hasn't been analysed yet (`POST /analysis/{id}` first) |
| 405    | `METHOD_NOT_ALLOWED`    | Wrong HTTP method for the route |
| 409    | `RUN_CONFLICT`          | Outline decision for a run that is not waiting for one; ingesting or analysing a run that hasn't completed or has no verified section; feedback for a run that isn't completed (or is already executing); analysing a run that is already being analysed |
| 409    | `NOT_INGESTED`          | Chat about a run whose report isn't in the knowledge base yet (`POST /kb/{id}/ingest` first) |
| 409    | `REINGEST_REQUIRED`     | The report's knowledge base was built with another embeddings model |
| 409    | `SESSION_CONFLICT`      | The chat `session_id` belongs to another report |
| 422    | `VALIDATION_ERROR`      | Invalid body or path; `fields` says where |
| 429    | `TOO_MANY_RUNS`         | `MAX_ACTIVE_RUNS` runs (or `MAX_ACTIVE_ANALYSES` analyses) are executing |
| 500    | `INTERNAL_ERROR`        | A bug; the traceback is in the server log |
| 502    | `PLANNER_ERROR`         | The LLM never returned a usable outline |
| 502    | `ANSWER_ERROR`          | The chat LLM never returned a usable answer |
| 502    | `ANALYSIS_ERROR`        | The analysis LLM never returned recommendations traceable to report sections |
| 502    | `PROVIDER_ERROR`        | The LLM provider failed (network, 5xx...) |
| 503    | `PROVIDER_RATE_LIMITED` | The LLM provider still answered 429 after the SDK's backoff; see `Retry-After` |
| 503    | `PROVIDER_AUTH_FAILED`  | The LLM provider refused the key or account (401/403); retrying won't help |
| 503    | `CONFIG_ERROR`          | A required setting (e.g. an API key) is missing |
| other  | `HTTP_ERROR`            | Any other HTTP error raised by the framework itself (none expected today) |

Provider errors are classified while a run starts (`POST /research`, the planner), while
a change request runs (`POST /research/{id}/feedback`, which also rolls the run back to
its previous report), in the knowledge-base routes (`POST /kb/{id}/ingest`:
embeddings; `POST /chat/{id}`: LLM and embeddings) and while an analysis runs
(`POST /analysis/{id}`, which keeps the previous analysis on failure). Research nodes after the planner
run in the background: a failure there ends the run with `RunResponse.error`
`RUN_FAILED`, whatever the cause.

Messages are fixed text (or our own exception messages): provider exceptions can carry
URLs, response bodies or LLM output, so their details go to the server log only. 422
`fields` carry pydantic's `loc` and `msg` but not its `input`; pydantic's own messages
don't quote the value, and request-body validators must not either.

    from api.errors import install_error_handlers
    install_error_handlers(app)
"""

import math

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from agents.analysis.recommendations import RecommendationsError
from agents.research.planner import PlannerError
from api.analysis import AnalysisNotFoundError
from api.runs import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitedError,
    RunConflictError,
    RunNotFoundError,
    TooManyRunsError,
)
from api.schemas import ErrorCode, ErrorDetail, ErrorResponse, FieldError
from core.config import ConfigError
from kb.answer import AnswerError
from kb.sessions import SessionConflictError
from kb.store import EmbeddingsMismatchError, ReportNotIngestedError

PLANNER_ERROR = "The planner could not produce a usable outline. Try again or rephrase the topic."
PROVIDER_ERROR = "The LLM provider failed or is unavailable. Try again later."
PROVIDER_RATE_LIMITED = "The LLM provider is rate-limiting requests. Try again after the Retry-After delay."
PROVIDER_AUTH = (
    "The LLM provider rejected the request (401/403). Check the API key and the account's access to the model."
)
TOO_MANY_RUNS = "Too many research runs in progress. Try again later."
NOT_FOUND = "research run not found"
VALIDATION_ERROR = "The request is invalid; see fields."
INTERNAL_ERROR = "Internal server error; details are in the server log."
NOT_INGESTED = "This report isn't in the knowledge base yet. Ingest it first with POST /kb/{thread_id}/ingest."
REINGEST_REQUIRED = (
    "This report's knowledge base was built with another embeddings model. Ingest the report again."
)
SESSION_CONFLICT = "This chat session belongs to another report. Omit session_id to start a new session."
ANSWER_ERROR = "The LLM did not return a usable answer. Try again."
ANALYSIS_ERROR = "The analysis model did not return usable recommendations. Try again."
NOT_ANALYSED = "This run hasn't been analysed yet. Run the analysis with POST /analysis/{thread_id}."

# Retry-After when the provider gave none: free-tier LLM limits are per minute.
DEFAULT_RETRY_AFTER_SECONDS = 60

# Codes for Starlette's own HTTP errors (unknown route, wrong method...).
_HTTP_CODES: dict[int, ErrorCode] = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}


def error_responses(*statuses: int) -> dict[int | str, dict]:
    """`responses=` for a route: documents the common error body for `statuses` in OpenAPI."""
    return {status: {"model": ErrorResponse} for status in statuses}


# The errors each route can actually return. 422 is listed on every route with parameters
# because FastAPI documents its own 422 body there otherwise.
START_ERRORS = error_responses(422, 429, 500, 502, 503)  # POST /research
DECIDE_ERRORS = error_responses(404, 409, 422, 429, 500)  # POST /research/{id}/outline
GET_ERRORS = error_responses(404, 422, 500)  # GET /research/{id}
INGEST_ERRORS = error_responses(404, 409, 422, 500, 502, 503)  # POST /kb/{id}/ingest
CHAT_ERRORS = error_responses(404, 409, 422, 500, 502, 503)  # POST /chat/{id}
FEEDBACK_ERRORS = error_responses(404, 409, 422, 429, 500, 502, 503)  # POST /research/{id}/feedback
ANALYSE_ERRORS = error_responses(404, 409, 422, 429, 500, 502, 503)  # POST /analysis/{id}
ANALYSIS_GET_ERRORS = error_responses(404, 422, 500)  # GET /analysis/{id}


def error_response(
    status_code: int,
    code: ErrorCode,
    message: str,
    *,
    fields: list[FieldError] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """A JSONResponse with the common error body."""
    body = ErrorResponse(error=ErrorDetail(code=code, message=message, fields=fields))
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(mode="json"),
        headers=headers,
    )


def install_error_handlers(app: FastAPI) -> None:
    """Register handlers so every error response uses the common format."""

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [FieldError(loc=list(err["loc"]), message=err["msg"]) for err in exc.errors()]
        return error_response(422, "VALIDATION_ERROR", VALIDATION_ERROR, fields=fields)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, "HTTP_ERROR")
        message = exc.detail if isinstance(exc.detail, str) else "HTTP error"
        return error_response(exc.status_code, code, message, headers=exc.headers)

    @app.exception_handler(RunNotFoundError)
    async def _not_found(request: Request, exc: RunNotFoundError) -> JSONResponse:
        return error_response(404, "NOT_FOUND", NOT_FOUND)

    @app.exception_handler(AnalysisNotFoundError)
    async def _not_analysed(request: Request, exc: AnalysisNotFoundError) -> JSONResponse:
        return error_response(404, "NOT_ANALYSED", NOT_ANALYSED)

    @app.exception_handler(RunConflictError)
    async def _conflict(request: Request, exc: RunConflictError) -> JSONResponse:
        return error_response(409, "RUN_CONFLICT", str(exc))  # our own fixed messages

    @app.exception_handler(ReportNotIngestedError)
    async def _not_ingested(request: Request, exc: ReportNotIngestedError) -> JSONResponse:
        return error_response(409, "NOT_INGESTED", NOT_INGESTED)

    @app.exception_handler(EmbeddingsMismatchError)
    async def _reingest(request: Request, exc: EmbeddingsMismatchError) -> JSONResponse:
        return error_response(409, "REINGEST_REQUIRED", REINGEST_REQUIRED)

    @app.exception_handler(SessionConflictError)
    async def _session_conflict(request: Request, exc: SessionConflictError) -> JSONResponse:
        return error_response(409, "SESSION_CONFLICT", SESSION_CONFLICT)

    @app.exception_handler(AnswerError)
    async def _answer_error(request: Request, exc: AnswerError) -> JSONResponse:
        # Fixed text: the exception can quote malformed LLM output.
        return error_response(502, "ANSWER_ERROR", ANSWER_ERROR)

    @app.exception_handler(RecommendationsError)
    async def _analysis_error(request: Request, exc: RecommendationsError) -> JSONResponse:
        # Fixed text: model output and parser errors can contain report content.
        return error_response(502, "ANALYSIS_ERROR", ANALYSIS_ERROR)

    @app.exception_handler(TooManyRunsError)
    async def _too_many_runs(request: Request, exc: TooManyRunsError) -> JSONResponse:
        return error_response(429, "TOO_MANY_RUNS", TOO_MANY_RUNS)

    @app.exception_handler(PlannerError)
    async def _planner_error(request: Request, exc: PlannerError) -> JSONResponse:
        # Fixed text: the exception can quote the topic and malformed LLM output.
        return error_response(502, "PLANNER_ERROR", PLANNER_ERROR)

    # Registered for ProviderError; its subclasses get their own status below.
    @app.exception_handler(ProviderError)
    async def _provider_error(request: Request, exc: ProviderError) -> JSONResponse:
        if isinstance(exc, ProviderAuthError):
            return error_response(503, "PROVIDER_AUTH_FAILED", PROVIDER_AUTH)
        if isinstance(exc, ProviderRateLimitedError):
            wait = exc.retry_after if exc.retry_after is not None else DEFAULT_RETRY_AFTER_SECONDS
            headers = {"Retry-After": str(max(1, math.ceil(wait)))}
            return error_response(503, "PROVIDER_RATE_LIMITED", PROVIDER_RATE_LIMITED, headers=headers)
        return error_response(502, "PROVIDER_ERROR", PROVIDER_ERROR)

    @app.exception_handler(ConfigError)
    async def _config_error(request: Request, exc: ConfigError) -> JSONResponse:
        # Safe to return: it names the missing env var, never a value.
        return error_response(503, "CONFIG_ERROR", str(exc))

    @app.exception_handler(Exception)
    async def _internal(request: Request, exc: Exception) -> JSONResponse:
        # Starlette still logs the traceback (and re-raises after sending this response).
        return error_response(500, "INTERNAL_ERROR", INTERNAL_ERROR)
