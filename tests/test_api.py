"""Research API tests (T012) with stub/fake graph nodes; no API keys, no network.

Every app is built with `create_app(<injected ResearchRuns>)` so no real LLM or search
call is made. The one exception is the 503 test, which uses the real planner on
purpose: conftest clears every key, so `get_llm()` raises `ConfigError` before any
network call. `TestClient` runs background tasks before the POST call returns, so a
GET right after a POST sees the finished run.
"""

import logging
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Overwrite

from agents.research import stubs
from agents.research.graph import DEFAULT_RETRY_POLICIES, build_research_graph
from agents.research.planner import PlannerError
from agents.research.state import Outline, OutlineSection, checkpoint_serde
from api.main import PLANNER_ERROR, TOO_MANY_RUNS, create_app
from api.runs import INTEGRITY_ERROR, ResearchRuns
from core.models import Claim, SectionStatus, Source

NO_LLM = {"planner": stubs.planner}  # the default planner calls a real LLM

# The default planner policy without the backoff wait.
FAST_RETRY = {"planner": DEFAULT_RETRY_POLICIES["planner"]._replace(initial_interval=0, jitter=False)}

SOURCE = Source(
    url="https://example.com/ev",
    title="EV market",
    retrieved_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
)


def client_for(nodes=None, runs_cls=ResearchRuns) -> TestClient:
    return TestClient(create_app(runs_cls.in_memory(nodes={**NO_LLM, **(nodes or {})})))


def start(client: TestClient, topic: str = "EVs in India") -> str:
    response = client.post("/research", json={"topic": topic})
    assert response.status_code == 202, response.text
    return response.json()["thread_id"]


def two_section_planner(state):
    """Outline order is Background, Policy; the state dict holds them in reverse."""
    outline = Outline(
        topic=state["topic"],
        sections=[OutlineSection(title="Background"), OutlineSection(title="Policy")],
    )
    sections = outline.to_sections()
    return {"outline": outline, "sections": Overwrite(dict(reversed(sections.items())))}


def failing_writer(state):
    raise RuntimeError("writer exploded")


def uncited_writer(state):
    """Drafts every section with a claim citing a source id the run does not hold."""
    drafted = {
        sid: s.model_copy(
            update={
                "claims": [Claim(text="EV sales grew.", source_ids=["src_unknown"])],
                "status": SectionStatus.DRAFTED,
            }
        )
        for sid, s in state["sections"].items()
    }
    return {"sections": drafted, "version": 1}


def cited_writer(state):
    """Drafts every section with a claim citing a source the run holds."""
    drafted = {
        sid: s.model_copy(
            update={
                "claims": [Claim(text="EV sales grew.", source_ids=[SOURCE.id])],
                "status": SectionStatus.DRAFTED,
            }
        )
        for sid, s in state["sections"].items()
    }
    return {"sections": drafted, "sources": {SOURCE.id: SOURCE}, "version": 1}


class PausedRuns(ResearchRuns):
    """Never resumes, so the run stays paused after the planner (as while in progress)."""

    def resume(self, thread_id: str) -> None:
        pass


# ---------------------------------------------------------------- POST /research


def test_post_returns_202_with_thread_id_outline_and_location():
    response = client_for().post("/research", json={"topic": "  EVs in India  "})

    assert response.status_code == 202
    body = response.json()
    thread_id = body["thread_id"]
    assert str(uuid.UUID(thread_id)) == thread_id
    assert body["status"] == "running"
    assert body["outline"]["topic"] == "EVs in India"
    assert [s["id"] for s in body["outline"]["sections"]] == ["overview"]
    assert response.headers["location"] == f"/research/{thread_id}"


def test_topic_of_exactly_500_chars_is_accepted():
    response = client_for().post("/research", json={"topic": "a" * 500})
    assert response.status_code == 202


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"topic": ""},
        {"topic": "   \n\t "},
        {"topic": "a" * 501},
        {"topic": 123},
        {"topic": ["EVs"]},
        {"topic": None},
        {"topic": "EVs", "extra": "field"},
    ],
    ids=["missing", "blank", "whitespace", "too-long", "int", "list", "null", "extra-field"],
)
def test_invalid_body_is_422(body):
    response = client_for().post("/research", json=body)
    assert response.status_code == 422


def test_planner_error_is_502_and_nothing_is_registered(monkeypatch):
    calls = []

    def bad_planner(state):
        calls.append(1)
        raise PlannerError("no usable outline")

    graph = build_research_graph(
        {"planner": bad_planner},
        checkpointer=InMemorySaver(serde=checkpoint_serde()),
        interrupt_after=["planner"],
        retry_policies=FAST_RETRY,
    )
    fixed_id = uuid.uuid4()
    monkeypatch.setattr("api.runs.uuid4", lambda: fixed_id)
    client = TestClient(create_app(ResearchRuns(graph)))

    response = client.post("/research", json={"topic": "EVs"})

    assert response.status_code == 502
    assert response.json()["detail"] == PLANNER_ERROR  # fixed text, not the exception's
    assert len(calls) == 3  # retried by the graph's planner policy, then given up
    # A checkpoint exists for the failed thread, but the run was never registered.
    assert client.get(f"/research/{fixed_id}").status_code == 404


def test_active_runs_are_capped_with_429(monkeypatch):
    monkeypatch.setattr("api.runs.MAX_ACTIVE_RUNS", 2)
    client = client_for(runs_cls=PausedRuns)  # paused runs stay "running"
    start(client)
    start(client)

    response = client.post("/research", json={"topic": "one too many"})

    assert response.status_code == 429
    assert response.json()["detail"] == TOO_MANY_RUNS


def test_finished_runs_free_their_slot(monkeypatch):
    monkeypatch.setattr("api.runs.MAX_ACTIVE_RUNS", 1)
    client = client_for()  # TestClient finishes the background run before POST returns
    start(client)
    start(client)  # would be 429 if the completed run still counted


def test_failed_start_frees_its_slot(monkeypatch):
    monkeypatch.setattr("api.runs.MAX_ACTIVE_RUNS", 1)

    def bad_planner(state):
        raise PlannerError("no usable outline")

    graph = build_research_graph(
        {"planner": bad_planner},
        checkpointer=InMemorySaver(serde=checkpoint_serde()),
        interrupt_after=["planner"],
        retry_policies=FAST_RETRY,
    )
    client = TestClient(create_app(ResearchRuns(graph)))

    assert client.post("/research", json={"topic": "EVs"}).status_code == 502
    assert client.post("/research", json={"topic": "EVs"}).status_code == 502  # not 429


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"interrupt_after": ["writer"]}],
    ids=["no-pause", "pause-elsewhere"],
)
def test_runs_reject_a_graph_that_does_not_pause_after_the_planner(kwargs):
    graph = build_research_graph(NO_LLM, checkpointer=InMemorySaver(serde=checkpoint_serde()), **kwargs)
    with pytest.raises(ValueError, match='interrupt_after=\\["planner"\\]'):
        ResearchRuns(graph)


def test_runs_reject_a_graph_without_checkpointer():
    with pytest.raises(ValueError, match="checkpointer"):
        ResearchRuns(build_research_graph(NO_LLM))


def test_missing_api_key_is_503():
    # Real planner on purpose: conftest cleared every key, so get_llm() raises
    # ConfigError before any client is created or any network call is made.
    client = TestClient(create_app(ResearchRuns.in_memory()))

    response = client.post("/research", json={"topic": "EVs"})

    assert response.status_code == 503
    assert "GROQ_API_KEY" in response.json()["detail"]


# ---------------------------------------------------------------- GET /research/{id}


def test_get_after_post_returns_completed_report_in_outline_order():
    client = client_for({"planner": two_section_planner})
    thread_id = start(client)

    response = client.get(f"/research/{thread_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["thread_id"] == thread_id
    assert body["status"] == "completed"
    assert body["topic"] == "EVs in India"
    assert [s["id"] for s in body["outline"]["sections"]] == ["background", "policy"]
    assert [s["id"] for s in body["report"]["sections"]] == ["background", "policy"]
    assert all(s["status"] == "verified" for s in body["report"]["sections"])
    assert body["version"] == 1
    assert body["errors"] == []
    assert body["error"] is None


def test_get_while_running_shows_planned_outline():
    client = client_for(runs_cls=PausedRuns)
    thread_id = start(client)

    body = client.get(f"/research/{thread_id}").json()

    assert body["status"] == "running"
    assert body["outline"]["topic"] == "EVs in India"
    assert body["error"] is None
    sections = body["report"]["sections"]
    assert [s["id"] for s in sections] == ["overview"]
    assert all(s["status"] == "planned" and s["claims"] == [] for s in sections)
    assert body["version"] == 0


def test_get_unknown_id_is_404():
    client = client_for()
    start(client)  # another run exists; it must not leak into unknown ids

    response = client.get(f"/research/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["detail"] == "research run not found"


def test_background_failure_is_recorded_and_outline_kept():
    client = client_for({"writer": failing_writer})
    thread_id = start(client)

    body = client.get(f"/research/{thread_id}").json()

    assert body["status"] == "failed"
    assert "RuntimeError" in body["error"]
    assert "writer exploded" not in body["error"]  # exception text stays in the server log
    assert body["outline"]["topic"] == "EVs in India"


def test_report_failing_citation_integrity_is_200_with_null_report():
    client = client_for({"writer": uncited_writer})
    thread_id = start(client)

    response = client.get(f"/research/{thread_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["report"] is None
    assert body["error"] == INTEGRITY_ERROR  # validation details stay in the server log
    assert body["status"] == "completed"
    assert body["outline"]["topic"] == "EVs in India"


def test_report_is_built_with_cited_sources():
    """The report goes through core.models.Report: claims cite sources the report holds."""
    client = client_for({"writer": cited_writer})
    thread_id = start(client)

    body = client.get(f"/research/{thread_id}").json()

    assert body["error"] is None
    report = body["report"]
    assert list(report["sources"]) == [SOURCE.id]
    assert report["sources"][SOURCE.id]["url"] == "https://example.com/ev"
    claims = [c for s in report["sections"] for c in s["claims"]]
    assert claims and all(c["source_ids"] == [SOURCE.id] for c in claims)


# ---------------------------------------------------------------- tagging & isolation


def test_both_phases_are_tagged_with_the_returned_thread_id():
    seen = {}

    def tagged_planner(state, config):
        seen["planner"] = (config["metadata"]["thread_id"], config["metadata"]["module"], config["tags"])
        return stubs.planner(state)

    def tagged_search(state, config):
        seen["search"] = (config["metadata"]["thread_id"], config["metadata"]["module"], config["tags"])
        return {}

    client = client_for({"planner": tagged_planner, "search": tagged_search})
    thread_id = start(client)

    assert set(seen) == {"planner", "search"}
    for node_thread_id, module, tags in seen.values():
        assert node_thread_id == thread_id
        assert module == "research"
        assert "module:research" in tags
        assert "version:v1" in tags


def test_runs_are_isolated():
    client = client_for()
    first = start(client, "EVs in India")
    second = start(client, "Water scarcity in Africa")

    assert first != second
    assert client.get(f"/research/{first}").json()["topic"] == "EVs in India"
    assert client.get(f"/research/{second}").json()["topic"] == "Water scarcity in Africa"


def test_health():
    response = client_for().get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


# ---------------------------------------------------------------- logs

SECRET_TOPIC = "Confidential zebra merger 7781"


def api_messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "api.runs"]


def test_success_logs_carry_thread_id_and_not_the_topic(caplog):
    caplog.set_level(logging.INFO, logger="api.runs")
    client = client_for()
    thread_id = start(client, SECRET_TOPIC)

    messages = api_messages(caplog)
    for event in ("research.started", "research.outline_ready", "research.completed"):
        matching = [m for m in messages if m.startswith(event)]
        assert matching, f"{event} not logged"
        assert all(f"thread_id={thread_id}" in m for m in matching)
    assert SECRET_TOPIC not in caplog.text


def test_failure_logs_carry_thread_id_and_not_the_topic(caplog):
    caplog.set_level(logging.INFO, logger="api.runs")
    client = client_for({"writer": failing_writer})
    thread_id = start(client, SECRET_TOPIC)

    failed = [r for r in caplog.records if r.name == "api.runs" and r.getMessage().startswith("research.failed")]
    assert len(failed) == 1
    assert f"thread_id={thread_id}" in failed[0].getMessage()
    assert "error_type=RuntimeError" in failed[0].getMessage()
    assert failed[0].exc_info is not None  # logged with logger.exception
    assert "writer exploded" in caplog.text  # details are in the log, not the response
    assert not any(m.startswith("research.completed") for m in api_messages(caplog))
    assert SECRET_TOPIC not in caplog.text


def test_integrity_failure_is_logged_with_thread_id(caplog):
    caplog.set_level(logging.INFO, logger="api.runs")
    client = client_for({"writer": uncited_writer})
    thread_id = start(client, SECRET_TOPIC)
    client.get(f"/research/{thread_id}")

    logged = [m for m in api_messages(caplog) if m.startswith("research.integrity_failed")]
    assert len(logged) == 1
    assert f"thread_id={thread_id}" in logged[0]
    assert "src_unknown" in logged[0]  # the validation detail is logged
    assert SECRET_TOPIC not in caplog.text


def test_failed_start_is_logged_with_thread_id_and_not_the_topic(caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="api.runs")

    def bad_planner(state):
        raise PlannerError(f"outline for {state['topic']!r} has 0 usable sections")

    graph = build_research_graph(
        {"planner": bad_planner},
        checkpointer=InMemorySaver(serde=checkpoint_serde()),
        interrupt_after=["planner"],
        retry_policies=FAST_RETRY,
    )
    fixed_id = uuid.uuid4()
    monkeypatch.setattr("api.runs.uuid4", lambda: fixed_id)
    client = TestClient(create_app(ResearchRuns(graph)))

    assert client.post("/research", json={"topic": SECRET_TOPIC}).status_code == 502

    failed = [r for r in caplog.records if r.name == "api.runs" and r.getMessage().startswith("research.start_failed")]
    assert len(failed) == 1
    assert f"thread_id={fixed_id}" in failed[0].getMessage()
    assert "error_type=PlannerError" in failed[0].getMessage()
    assert not failed[0].exc_info  # expected failure: type only, no traceback quoting the topic
    assert SECRET_TOPIC not in caplog.text
