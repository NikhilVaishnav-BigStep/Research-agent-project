"""Streamlit UI (T013): API client, progress, linked citations and the pages. All offline."""

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from streamlit.testing.v1 import AppTest

from agents.research import stubs
from agents.research.checkpoint import get_checkpointer
from agents.research.graph import build_research_graph
from agents.research.state import ErrorRecord, Outline, OutlineSection
from api.main import create_app
from api.runs import ResearchRuns
from api.schemas import DecisionResponse, ErrorDetail, RunResponse, StartResponse
from core.config import PROJECT_ROOT, Settings, get_settings
from core.markdown import render_markdown
from core.models import Claim, Report, Section, SectionStatus, Source
from ui import client as ui_client
from ui.client import ApiError, ResearchClient
from ui.progress import progress, sections_done

UI = PROJECT_ROOT / "ui"
TOPIC = "EVs in India"
SOURCE = Source(id="S1", url="https://example.com/ev", title="EV market")
OUTLINE = Outline(
    topic=TOPIC,
    sections=[
        OutlineSection(title="Market", description="Size and growth.", subtopics=["sales"]),
        OutlineSection(title="Policy", subtopics=["subsidies"]),
    ],
)


def report(written: int = 2) -> Report:
    sections = [
        Section(
            title=s.title,
            claims=[Claim(text=f"{s.title} fact [S1].", source_ids=["S1"])] if i < written else [],
            status=SectionStatus.VERIFIED if i < written else SectionStatus.PLANNED,
        )
        for i, s in enumerate(OUTLINE.sections)
    ]
    return Report(topic=TOPIC, sections=sections, sources={"S1": SOURCE})


def run_response(status="completed", written=2, **kwargs) -> RunResponse:
    return RunResponse(
        thread_id="t-1", status=status, topic=TOPIC, outline=OUTLINE,
        report=report(written), version=1, errors=[], **kwargs,
    )


# --- client against the real API (stub nodes, no LLM or network) ----------------------


def api_client() -> ResearchClient:
    checkpointer = get_checkpointer(":memory:")
    nodes = {n: getattr(stubs, n) for n in ("planner", "search", "reader", "writer", "verify")}
    graph = build_research_graph(nodes, checkpointer=checkpointer, outline_approval=True)
    return ResearchClient("http://testserver", http=TestClient(create_app(ResearchRuns(graph))))


def test_client_runs_a_research_end_to_end():
    client = api_client()
    started = client.start(f"  {TOPIC}  ")
    assert isinstance(started, StartResponse)
    assert started.status == "awaiting_approval" and started.outline.sections

    assert client.get(started.thread_id).status == "awaiting_approval"
    assert isinstance(client.approve(started.thread_id), DecisionResponse)

    run = client.get(started.thread_id)  # TestClient runs the background resume before returning
    assert run.status == "completed" and run.topic == TOPIC


def test_client_raises_api_error_messages():
    client = api_client()
    with pytest.raises(ApiError, match="research run not found") as exc:
        client.get("no-such-run")
    assert (exc.value.status_code, exc.value.code) == (404, "NOT_FOUND")

    with pytest.raises(ApiError, match="topic") as exc:
        client.start("   ")  # blank topic -> 422; the message names the field
    assert (exc.value.status_code, exc.value.code) == (422, "VALIDATION_ERROR")


def test_client_falls_back_to_http_reason_for_unknown_error_bodies():
    transport = httpx.MockTransport(lambda request: httpx.Response(502, text="<html>Bad gateway</html>"))
    client = ResearchClient("http://x", http=httpx.Client(base_url="http://x", transport=transport))
    with pytest.raises(ApiError, match="Bad Gateway") as exc:
        client.get("t-1")
    assert (exc.value.status_code, exc.value.code) == (502, None)


def test_client_reports_unreachable_api():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    client = ResearchClient("http://127.0.0.1:9", http=httpx.Client(transport=httpx.MockTransport(refuse)))
    with pytest.raises(ApiError, match="Cannot reach the API at http://127.0.0.1:9") as exc:
        client.get("t-1")
    assert exc.value.status_code is None


def test_client_keeps_thread_id_in_one_path_segment():
    seen = []

    def record(request):
        seen.append(request.url.raw_path)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "research run not found"}})

    client = ResearchClient("http://x", http=httpx.Client(base_url="http://x", transport=httpx.MockTransport(record)))
    with pytest.raises(ApiError):
        client.get(" a/../b ")
    assert seen == [b"/research/a%2F..%2Fb"]


def test_client_uses_api_url_from_config(monkeypatch):
    assert ResearchClient().base_url == "http://127.0.0.1:8000"
    monkeypatch.setenv("API_URL", "http://api.local:9000/")
    get_settings.cache_clear()  # settings are cached per process
    assert ResearchClient().base_url == "http://api.local:9000"


def test_invalid_api_url_rejected(monkeypatch):
    monkeypatch.setenv("API_URL", "localhost:8000")
    with pytest.raises(ValidationError):
        Settings()


# --- progress ------------------------------------------------------------------------


def test_progress_per_status():
    assert progress(run_response("awaiting_approval", written=0))[0] == 0.0
    assert progress(run_response("running", written=0))[0] == pytest.approx(0.1)
    value, label = progress(run_response("running", written=1))
    assert value == pytest.approx(0.55) and "1 of 2 sections" in label
    assert progress(run_response("completed")) == (1.0, "Done: 2 of 2 sections written.")
    failed = ErrorDetail(code="RUN_FAILED", message="The run failed.")
    value, label = progress(run_response("failed", written=1, error=failed))
    assert value == pytest.approx(0.55) and label.endswith("The run failed.")


def test_progress_without_outline_or_report():
    run = run_response("running").model_copy(update={"outline": None, "report": None})
    assert sections_done(run) == (0, 0)
    assert progress(run)[0] == pytest.approx(0.1)


# --- clickable citations ------------------------------------------------------------


def test_linked_citations_point_to_sources():
    md = render_markdown(report(), link_citations=True)
    assert "Market fact \\[[1](https://example.com/ev)\\]." in md
    assert "1. [EV market](https://example.com/ev)" in md  # reference list unchanged


def test_plain_rendering_is_unchanged_by_default():
    assert "Market fact [1]." in render_markdown(report())


# --- pages (Streamlit's offline test runner) ------------------------------------------


class FakeClient:
    """Stands in for ResearchClient: start -> awaiting approval -> approve -> completed."""

    def __init__(self, status=None):
        self.status = status
        self.started: list[str] = []
        self.approved: list[str] = []

    def start(self, topic):
        self.started.append(topic)
        self.status = "awaiting_approval"
        return StartResponse(thread_id="t-1", status="awaiting_approval", outline=OUTLINE)

    def approve(self, thread_id):
        self.approved.append(thread_id)
        self.status = "completed"
        return DecisionResponse(thread_id=thread_id, status="running")

    def get(self, thread_id):
        if self.status is None:
            raise ApiError("research run not found", 404)
        written = 2 if self.status == "completed" else 0
        notes = [ErrorRecord(node="reader", message="[S9] timeout")]
        return run_response(self.status, written=written).model_copy(update={"errors": notes})


@pytest.fixture
def fake(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(ui_client, "get_client", lambda: fake)
    return fake


def texts(at) -> str:
    return "\n".join(str(e.value) for kind in ("markdown", "caption", "success", "info", "error") for e in getattr(at, kind))


def test_research_page_plans_approves_and_finishes(fake):
    at = AppTest.from_file(str(UI / "views" / "research.py")).run()
    assert not at.exception

    at.text_input[0].input(TOPIC)
    at.button[0].click().run()  # "Plan report"
    assert fake.started == [TOPIC]
    assert "**1. Market**" in texts(at) and "Outline ready" in at.get("progress")[0].proto.text
    assert "Run notes (1)" in [e.label for e in at.expander]

    at.button(key="approve").click().run()
    assert fake.approved == ["t-1"]
    assert "The report is ready" in texts(at)


def test_research_page_needs_a_topic(fake):
    at = AppTest.from_file(str(UI / "views" / "research.py")).run()
    at.button[0].click().run()
    assert fake.started == [] and "Enter a topic first." in [w.value for w in at.warning]


def test_report_page_shows_linked_report(fake):
    fake.status = "completed"
    at = AppTest.from_file(str(UI / "views" / "report.py"))
    at.session_state["thread_id"] = "t-1"
    at.run()
    assert not at.exception
    assert "\\[[1](https://example.com/ev)\\]" in texts(at)


def test_report_page_without_a_run(fake):
    at = AppTest.from_file(str(UI / "views" / "report.py")).run()
    assert "Start a run on the Research page first" in texts(at)


def test_report_page_shows_api_errors(fake):
    at = AppTest.from_file(str(UI / "views" / "report.py"))
    at.session_state["thread_id"] = "unknown"
    at.run()
    assert "research run not found" in [e.value for e in at.error]


def test_app_loads_with_all_pages(fake):
    at = AppTest.from_file(str(UI / "app.py")).run()
    assert not at.exception
    assert at.title[0].value == "Research"  # default page


@pytest.mark.parametrize("page", ["analysis", "chat", "evaluation"])
def test_placeholder_pages_render(page):
    at = AppTest.from_file(str(UI / "views" / f"{page}.py")).run()
    assert not at.exception and at.info
