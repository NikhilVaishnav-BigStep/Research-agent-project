"""The real ResearchPilot API, with offline stub research nodes, for end-to-end tests.

    uv run uvicorn tests.e2e.stub_app:app --port 8765

Everything except the agent nodes is real: FastAPI routes, error handlers, the run
registry, the SQLite checkpointer (in memory), outline approval and the background
resume. The nodes write a small, properly cited report without any LLM, search or
network call. A marker in the topic picks a path, so the browser tests can reach every
UI state:

* `[fail-planner]`: the planner raises `OSError` -> 502 PROVIDER_ERROR on POST /research.
* `[fail-run]`: the writer raises -> the run ends `failed` (RUN_FAILED).
* `[empty]`: the writer writes nothing citable -> the run completes with no report.
* `[slow]`: the writer waits SLOW_SECONDS, so the "running" progress state is visible.
"""

import time
from typing import Any

from langgraph.types import Overwrite

from agents.research import stubs
from agents.research.state import Outline, OutlineSection, ResearchState
from api.main import create_app
from api.runs import ResearchRuns
from core.models import Claim, SectionStatus, Source

SLOW_SECONDS = 4
SOURCES = {
    "S1": Source(
        id="S1",
        url="https://example.com/ev-market",
        title="EV market report",
        content="Electric two-wheeler sales grew 40% in 2025.",
    ),
    "S2": Source(
        id="S2",
        url="https://example.org/charging",
        title="Charging infrastructure survey",
        content="Public chargers remain scarce outside large cities.",
    ),
}
SECTION_TITLES = ("Market overview", "Charging and risks")


def planner(state: ResearchState) -> dict[str, Any]:
    topic = state["topic"]
    if "[fail-planner]" in topic:
        raise OSError("stub provider is down")
    outline = Outline(
        topic=topic,
        sections=[
            OutlineSection(title=SECTION_TITLES[0], description="Sales and growth.", subtopics=["Sales", "Models"]),
            OutlineSection(title=SECTION_TITLES[1], description="Infrastructure and risks."),
        ],
    )
    return {**stubs.planner(state), "outline": outline, "sections": Overwrite(outline.to_sections())}


def search(state: ResearchState) -> dict[str, Any]:
    return {"sources": SOURCES}


def writer(state: ResearchState) -> dict[str, Any]:
    topic = state["topic"]
    if "[fail-run]" in topic:
        raise RuntimeError("stub writer failed")
    if "[slow]" in topic:
        time.sleep(SLOW_SECONDS)
    drafted = {}
    for sid, section in state["sections"].items():
        if section.status != SectionStatus.PLANNED:
            continue
        claims = []
        if "[empty]" not in topic:
            if section.title == SECTION_TITLES[0]:
                claims = [
                    Claim(text="Electric two-wheeler sales grew 40% in 2025 [S1].", source_ids=["S1"]),
                    Claim(text=f"Topic as written: {topic} [S1].", source_ids=["S1"]),
                ]
            else:
                claims = [Claim(text="Public chargers remain scarce outside large cities [S2].", source_ids=["S2"])]
        drafted[sid] = section.model_copy(update={"status": SectionStatus.DRAFTED, "claims": claims})
    return {"sections": drafted, "version": 1} if drafted else {}


def verify(state: ResearchState) -> dict[str, Any]:
    """Verified if it has claims; a section with nothing citable goes back to PLANNED, like the real node."""
    out = {}
    for sid, section in state["sections"].items():
        if section.status == SectionStatus.DRAFTED:
            status = SectionStatus.VERIFIED if section.claims else SectionStatus.PLANNED
            out[sid] = section.model_copy(update={"status": status})
    return {"sections": out} if out else {}


NODES = {"planner": planner, "search": search, "reader": stubs.reader, "writer": writer, "verify": verify}

app = create_app(ResearchRuns.in_memory(nodes=NODES))
