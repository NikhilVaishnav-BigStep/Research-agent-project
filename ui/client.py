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

from collections.abc import Sequence
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from agents.research.state import OutlineSection
from api.schemas import (
    AnalysisResponse,
    ChatResponse,
    DecisionResponse,
    ErrorResponse,
    FeedbackResponse,
    IngestResponse,
    RunResponse,
    StartResponse,
)
from core.config import get_settings

# Starting a run waits for the planner's LLM call, so allow well over a normal request.
TIMEOUT = httpx.Timeout(10.0, read=180.0)
# Ingest embeds the whole report (the first time also downloads the embeddings model);
# a chat turn may rewrite a follow-up and then answer: two LLM calls (T037).
INGEST_TIMEOUT = httpx.Timeout(10.0, read=900.0)
CHAT_TIMEOUT = httpx.Timeout(10.0, read=300.0)
# A change request waits until the affected sections are searched, read, written and
# verified again (T020), which can take several minutes.
FEEDBACK_TIMEOUT = httpx.Timeout(10.0, read=900.0)
# An analysis makes several LLM calls and runs the local sentiment model (the first run
# also downloads it), so it can take minutes too (T030).
ANALYSIS_TIMEOUT = httpx.Timeout(10.0, read=900.0)
UNEXPECTED_RESPONSE = "The API sent a response the UI does not understand. Is API_URL pointing at the ResearchPilot API?"

M = TypeVar("M", bound=BaseModel)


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

    def _request(
        self, model: type[M], method: str, path: str, *, timeout: httpx.Timeout = TIMEOUT, **kwargs: Any
    ) -> M:
        """Send the request and parse a success body into `model`; every failure is an ApiError."""
        try:
            if self._http is not None:
                response = self._http.request(method, path, **kwargs)
            else:
                with httpx.Client(base_url=self.base_url, timeout=timeout) as http:
                    response = http.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            # The API may still be working (e.g. a slow planner): the run can exist.
            raise ApiError(
                f"The API at {self.base_url} did not answer in time. It may still be working; "
                "check again in a moment."
            ) from exc
        except httpx.HTTPError as exc:
            raise ApiError(
                f"Cannot reach the API at {self.base_url}. Is it running? "
                "Start it with `uv run uvicorn api.main:app`."
            ) from exc
        if response.status_code >= 400:
            raise _error(response)
        try:
            return model.model_validate(response.json())
        except (ValueError, ValidationError) as exc:  # ValueError covers a non-JSON body
            raise ApiError(UNEXPECTED_RESPONSE, response.status_code) from exc

    def start(self, topic: str) -> StartResponse:
        """Plan a report on `topic`; the run then waits for outline approval."""
        return self._request(StartResponse, "POST", "/research", json={"topic": topic})

    def approve(self, thread_id: str) -> DecisionResponse:
        """Approve the planned outline; the run continues in the background."""
        path = f"/research/{_quote(thread_id)}/outline"
        return self._request(DecisionResponse, "POST", path, json={"decision": "approve"})

    def edit_outline(self, thread_id: str, sections: Sequence[OutlineSection]) -> DecisionResponse:
        """Continue the run with an edited outline (sections added, removed, renamed or reordered)."""
        path = f"/research/{_quote(thread_id)}/outline"
        body = {"decision": "edit", "sections": [s.model_dump(mode="json") for s in sections]}
        return self._request(DecisionResponse, "POST", path, json=body)

    def get(self, thread_id: str) -> RunResponse:
        """Status, outline and report of a run."""
        return self._request(RunResponse, "GET", f"/research/{_quote(thread_id)}")

    def ingest(self, thread_id: str) -> IngestResponse:
        """Put the completed run's verified report into the knowledge base (replacing an earlier version)."""
        return self._request(IngestResponse, "POST", f"/kb/{_quote(thread_id)}/ingest", timeout=INGEST_TIMEOUT)

    def chat(self, thread_id: str, question: str, session_id: str | None = None) -> ChatResponse:
        """Ask about the run's ingested report; pass the returned `session_id` with follow-ups."""
        body: dict[str, Any] = {"question": question}
        if session_id:
            body["session_id"] = session_id
        return self._request(ChatResponse, "POST", f"/chat/{_quote(thread_id)}", json=body, timeout=CHAT_TIMEOUT)

    def feedback(self, thread_id: str, instruction: str, section_id: str | None = None) -> FeedbackResponse:
        """Ask for a change to a completed report; returns once the affected sections are redone.

        Without `section_id`, the API finds the target section from the instruction.
        """
        body: dict[str, Any] = {"instruction": instruction}
        if section_id:
            body["section_id"] = section_id
        path = f"/research/{_quote(thread_id)}/feedback"
        return self._request(FeedbackResponse, "POST", path, json=body, timeout=FEEDBACK_TIMEOUT)

    def analyse(self, thread_id: str) -> AnalysisResponse:
        """Analyse the completed run's report (replacing an earlier analysis); waits until done."""
        return self._request(AnalysisResponse, "POST", f"/analysis/{_quote(thread_id)}", timeout=ANALYSIS_TIMEOUT)

    def get_analysis(self, thread_id: str) -> AnalysisResponse | None:
        """The run's stored analysis, or None if it hasn't been analysed yet."""
        try:
            return self._request(AnalysisResponse, "GET", f"/analysis/{_quote(thread_id)}")
        except ApiError as exc:
            if exc.code == "NOT_ANALYSED":
                return None
            raise


def get_client() -> ResearchClient:
    """Client the pages use (API_URL from config). Tests replace this function."""
    return ResearchClient()


def _quote(thread_id: str) -> str:
    """Thread IDs can be typed in by the user, so keep them to one path segment."""
    return quote(thread_id.strip(), safe="")
