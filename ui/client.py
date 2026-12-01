"""Client for the ResearchPilot API (api/main.py), used by the Streamlit UI.

    from ui.client import ResearchClient

    client = ResearchClient()                      # API_URL from config
    started = client.start("EVs in India")         # plans the outline, run waits for approval
    client.approve(started.thread_id)              # run continues in the background
    run = client.get(started.thread_id)            # status, outline, report

Responses are parsed into the API's own models (`api.schemas`). Every failure, an HTTP
error or an unreachable API, is raised as `ApiError` with a message that can be shown
to the user as is.
"""

from typing import Any
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from api.schemas import DecisionResponse, ErrorResponse, RunResponse, StartResponse
from core.config import get_settings

# Starting a run waits for the planner's LLM call, so allow well over a normal request.
TIMEOUT = httpx.Timeout(10.0, read=180.0)


class ApiError(Exception):
    """The API call failed; `str(exc)` is a user-facing message, `code` the API's error code."""

    def __init__(self, message: str, status_code: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _error(response: httpx.Response) -> ApiError:
    """ApiError from the API's error body `{"error": {"code", "message", "fields"}}` (api/errors.py),
    falling back to the HTTP reason when the body is not in that format."""
    try:
        body = ErrorResponse.model_validate(response.json()).error
    except (ValueError, ValidationError):
        return ApiError(response.reason_phrase or "request failed", response.status_code)
    message = body.message
    if body.fields:  # 422: say which field is wrong
        message += " " + "; ".join(f"{'.'.join(map(str, f.loc))}: {f.message}" for f in body.fields)
    return ApiError(message, response.status_code, body.code)


class ResearchClient:
    """Calls the research API. Pass `http` (any `httpx.Client`, e.g. FastAPI's TestClient) in tests."""

    def __init__(self, base_url: str | None = None, *, http: httpx.Client | None = None) -> None:
        self.base_url = (base_url or get_settings().api_url).rstrip("/")
        self._http = http

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            if self._http is not None:
                response = self._http.request(method, path, **kwargs)
            else:
                with httpx.Client(base_url=self.base_url, timeout=TIMEOUT) as http:
                    response = http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(
                f"Cannot reach the API at {self.base_url}. Is it running? "
                "Start it with `uv run uvicorn api.main:app`."
            ) from exc
        if response.status_code >= 400:
            raise _error(response)
        return response.json()

    def start(self, topic: str) -> StartResponse:
        """Plan a report on `topic`; the run then waits for outline approval."""
        return StartResponse.model_validate(self._request("POST", "/research", json={"topic": topic}))

    def approve(self, thread_id: str) -> DecisionResponse:
        """Approve the planned outline; the run continues in the background."""
        data = self._request("POST", f"/research/{_quote(thread_id)}/outline", json={"decision": "approve"})
        return DecisionResponse.model_validate(data)

    def get(self, thread_id: str) -> RunResponse:
        """Status, outline and report of a run."""
        return RunResponse.model_validate(self._request("GET", f"/research/{_quote(thread_id)}"))


def get_client() -> ResearchClient:
    """Client the pages use (API_URL from config). Tests replace this function."""
    return ResearchClient()


def _quote(thread_id: str) -> str:
    """Thread IDs can be typed in by the user, so keep them to one path segment."""
    return quote(thread_id.strip(), safe="")
