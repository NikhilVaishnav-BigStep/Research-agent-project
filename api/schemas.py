"""Request and response bodies for the research API.

    from api.schemas import ResearchRequest, RunResponse

    ResearchRequest(topic="  EV two-wheelers in India  ").topic   # "EV two-wheelers in India"

Responses reuse the domain models (`Outline`, `Report`, `ErrorRecord`) so the API
returns exactly what the graph produced; `Report` re-checks citation integrity.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agents.research.state import ErrorRecord, Outline
from core.models import Report

RunStatus = Literal["running", "completed", "failed"]


class ResearchRequest(BaseModel):
    """Body of `POST /research`. The topic is stripped; blank or > 500 chars is a 422."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    # Capped to bound the token cost of one run.
    topic: str = Field(min_length=1, max_length=500)


class StartResponse(BaseModel):
    """Returned by `POST /research` once the outline is ready."""

    thread_id: str
    status: RunStatus
    outline: Outline


class RunResponse(BaseModel):
    """Returned by `GET /research/{thread_id}`: status, outline and (when built) the report."""

    thread_id: str
    status: RunStatus
    topic: str
    outline: Outline | None
    report: Report | None
    version: int
    errors: list[ErrorRecord]
    error: str | None = None
