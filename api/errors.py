"""One error format for every error the API returns.

Every non-2xx response has this body (`fields` only for 422):

    {"error": {"code": "VALIDATION_ERROR",
               "message": "The request is invalid; see fields.",
               "fields": [{"loc": ["body", "topic"], "message": "String should have at least 1 character"}]}}

| Status | `code`                  | When |
|--------|-------------------------|------|
| 404    | `NOT_FOUND`             | Unknown `thread_id` or route |
| 405    | `METHOD_NOT_ALLOWED`    | Wrong HTTP method for the route |
| 409    | `RUN_CONFLICT`          | Outline decision for a run that is not waiting for one |
| 422    | `VALIDATION_ERROR`      | Invalid body or path; `fields` says where |
| 429    | `TOO_MANY_RUNS`         | `MAX_ACTIVE_RUNS` runs are executing |
| 500    | `INTERNAL_ERROR`        | A bug; the traceback is in the server log |
| 502    | `PLANNER_ERROR`         | The LLM never returned a usable outline |
| 502    | `PROVIDER_ERROR`        | The LLM provider failed (network, auth, 5xx...) |
| 503    | `PROVIDER_RATE_LIMITED` | The LLM provider still answered 429 after the SDK's backoff; see `Retry-After` |
| 503    | `CONFIG_ERROR`          | A required setting (e.g. an API key) is missing |

Messages are fixed text (or our own exception messages): provider exceptions can carry
URLs, response bodies or LLM output, so their details go to the server log only. 422
`fields` carry pydantic's location and message, never the submitted input.

    from api.errors import install_error_handlers
    install_error_handlers(app)
"""

import math

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from agents.research.planner import PlannerError
from api.runs import (
    ProviderError,
    ProviderRateLimitedError,
    RunConflictError,
    RunNotFoundError,
    TooManyRunsError,
)
from api.schemas import ErrorCode, ErrorDetail, ErrorResponse, FieldError
from core.config import ConfigError

PLANNER_ERROR = "The planner could not produce a usable outline. Try again or rephrase the topic."
PROVIDER_ERROR = "The LLM provider failed or is unavailable. Try again later."
PROVIDER_RATE_LIMITED = "The LLM provider is rate-limiting requests. Try again after the Retry-After delay."
TOO_MANY_RUNS = "Too many research runs in progress. Try again later."
NOT_FOUND = "research run not found"
VALIDATION_ERROR = "The request is invalid; see fields."
INTERNAL_ERROR = "Internal server error; details are in the server log."

# Retry-After when the provider gave none: free-tier LLM limits are per minute.
DEFAULT_RETRY_AFTER_SECONDS = 60

# Codes for Starlette's own HTTP errors (unknown route, wrong method...).
_HTTP_CODES: dict[int, ErrorCode] = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}

# For `responses=` on routes, so OpenAPI documents the common body.
ERROR_RESPONSES: dict[int | str, dict] = {
    status: {"model": ErrorResponse} for status in (404, 409, 422, 429, 500, 502, 503)
}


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

    @app.exception_handler(RunConflictError)
    async def _conflict(request: Request, exc: RunConflictError) -> JSONResponse:
        return error_response(409, "RUN_CONFLICT", str(exc))  # our own fixed messages

    @app.exception_handler(TooManyRunsError)
    async def _too_many_runs(request: Request, exc: TooManyRunsError) -> JSONResponse:
        return error_response(429, "TOO_MANY_RUNS", TOO_MANY_RUNS)

    @app.exception_handler(PlannerError)
    async def _planner_error(request: Request, exc: PlannerError) -> JSONResponse:
        # Fixed text: the exception can quote the topic and malformed LLM output.
        return error_response(502, "PLANNER_ERROR", PLANNER_ERROR)

    # Registered for ProviderError; a ProviderRateLimitedError (its subclass) gets the 503.
    @app.exception_handler(ProviderError)
    async def _provider_error(request: Request, exc: ProviderError) -> JSONResponse:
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
