"""Research API tests (T012) on T017's outline-approval flow; no API keys, no network.

Every app is built with `create_app(<injected ResearchRuns>)` on an in-memory SQLite
checkpointer and stub nodes, so no LLM or search call is made. The 503 test uses the
real planner on purpose: conftest clears every key, so `get_llm()` raises `ConfigError`
before any network call. `TestClient` runs background tasks before the request returns,
so a GET right after an outline decision sees the finished run.
"""

import logging
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.exceptions import ModelAPIError, ModelRateLimitError
from langchain_google_genai.chat_models import ChatGoogleGenerativeAIError
from langgraph.types import Overwrite

from agents.research import stubs
from agents.research.checkpoint import get_checkpointer
from agents.research.graph import DEFAULT_RETRY_POLICIES, build_research_graph
from agents.research.planner import PlannerError
from agents.research.state import Outline, OutlineSection
from api.errors import (
    INTERNAL_ERROR,
    NOT_FOUND,
    PLANNER_ERROR,
    PROVIDER_AUTH,
    PROVIDER_ERROR,
    PROVIDER_RATE_LIMITED,
    TOO_MANY_RUNS,
    VALIDATION_ERROR,
)
from api.main import create_app
from api.runs import INTEGRITY_ERROR, RUN_FAILED, RUN_STOPPED, ResearchRuns
from core.models import Claim, SectionStatus, Source

# Stub every node: the defaults call an LLM / the web. Tests that need written claims
# override "writer"; the stub verify marks drafted sections verified.
NO_LLM = {
    "planner": stubs.planner,
    "search": stubs.search,
    "reader": stubs.reader,
    "writer": stubs.writer,
    "verify": stubs.verify,
}

# The default planner policy without the backoff wait.
FAST_RETRY = {"planner": DEFAULT_RETRY_POLICIES["planner"]._replace(initial_interval=0, jitter=False)}

APPROVE = {"decision": "approve"}

SOURCE = Source(
    url="https://example.com/ev",
    title="EV market",
    retrieved_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
)


def runs_for(nodes=None, runs_cls=ResearchRuns, retry_policies=None):
    checkpointer = get_checkpointer(":memory:")
    graph = build_research_graph(
        {**NO_LLM, **(nodes or {})},
        checkpointer=checkpointer,
        outline_approval=True,
        retry_policies=retry_policies,
    )
    return runs_cls(graph, on_close=checkpointer.conn.close)


def client_for(nodes=None, runs_cls=ResearchRuns, **kwargs) -> TestClient:
    return TestClient(create_app(runs_for(nodes, runs_cls)), **kwargs)


def error_of(response, status_code: int, code: str) -> dict:
    """Assert the common error body (api/errors.py) and return its `error` object."""
    assert response.status_code == status_code
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    return body["error"]


def start(client: TestClient, topic: str = "EVs in India") -> str:
    response = client.post("/research", json={"topic": topic})
    assert response.status_code == 202, response.text
    return response.json()["thread_id"]


def approve(client: TestClient, thread_id: str, body=None):
    return client.post(f"/research/{thread_id}/outline", json=APPROVE if body is None else body)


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


def drafted_with(source_id, sources=None):
    def writer(state):
        drafted = {
            sid: s.model_copy(
                update={
                    "claims": [Claim(text="EV sales grew.", source_ids=[source_id])],
                    "status": SectionStatus.DRAFTED,
                }
            )
            for sid, s in state["sections"].items()
        }
        return {"sections": drafted, "sources": sources or {}, "version": 1}

    return writer


class NoResumeRuns(ResearchRuns):
    """`resume` never runs, so an approved run stays claimed ("running") forever."""

    def resume(self, thread_id, decision):
        pass


# ---------------------------------------------------------------- POST /research


def test_post_pauses_for_outline_approval():
    response = client_for().post("/research", json={"topic": "  EVs in India  "})

    assert response.status_code == 202
    body = response.json()
    thread_id = body["thread_id"]
    assert str(uuid.UUID(thread_id)) == thread_id
    assert body["status"] == "awaiting_approval"
    assert body["outline"]["topic"] == "EVs in India"
    assert [s["id"] for s in body["outline"]["sections"]] == ["overview"]
    assert response.headers["location"] == f"/research/{thread_id}"


def test_get_while_awaiting_approval_does_not_continue():
    client = client_for()
    thread_id = start(client)

    body = client.get(f"/research/{thread_id}").json()

    assert body["status"] == "awaiting_approval"
    assert body["outline"]["topic"] == "EVs in India"
    assert body["error"] is None
    assert body["version"] == 0
    sections = body["report"]["sections"]
    assert all(s["status"] == "planned" and s["claims"] == [] for s in sections)


def test_topic_of_exactly_500_chars_is_accepted():
    assert client_for().post("/research", json={"topic": "a" * 500}).status_code == 202


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"topic": ""},
        {"topic": "   \n\t "},
        {"topic": "a" * 501},
        {"topic": 123},
        {"topic": None},
        {"topic": "EVs", "extra": "field"},
    ],
    ids=["missing", "blank", "whitespace", "too-long", "int", "null", "extra-field"],
)
def test_invalid_start_body_is_422(body):
    assert client_for().post("/research", json=body).status_code == 422


# ---------------------------------------------------------------- outline decision


def test_approve_runs_to_completion_in_outline_order():
    client = client_for({"planner": two_section_planner})
    thread_id = start(client)

    response = approve(client, thread_id)

    assert response.status_code == 202
    assert response.json() == {"thread_id": thread_id, "status": "running"}
    assert response.headers["location"] == f"/research/{thread_id}"
    body = client.get(f"/research/{thread_id}").json()
    assert body["status"] == "completed"
    assert [s["id"] for s in body["report"]["sections"]] == ["background", "policy"]
    assert all(s["status"] == "verified" for s in body["report"]["sections"])
    assert body["version"] == 1
    assert body["error"] is None


def test_edit_replaces_the_outline():
    client = client_for()
    thread_id = start(client)
    edited = {"decision": "edit", "sections": [{"title": "Market"}, {"title": "Policy"}]}

    assert approve(client, thread_id, edited).status_code == 202

    body = client.get(f"/research/{thread_id}").json()
    assert body["status"] == "completed"
    assert [s["id"] for s in body["outline"]["sections"]] == ["market", "policy"]
    assert [s["id"] for s in body["report"]["sections"]] == ["market", "policy"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"decision": "maybe"},
        {"decision": "edit"},
        {"decision": "edit", "sections": []},
        {"decision": "approve", "sections": [{"title": "X"}]},
        {"decision": "approve", "extra": "field"},
    ],
    ids=["empty", "unknown-decision", "edit-no-sections", "edit-empty", "approve-with-sections", "extra-field"],
)
def test_invalid_decision_is_422_and_run_stays_paused(body):
    client = client_for()
    thread_id = start(client)

    assert approve(client, thread_id, body).status_code == 422
    assert client.get(f"/research/{thread_id}").json()["status"] == "awaiting_approval"


def test_decision_for_unknown_run_is_404():
    response = approve(client_for(), str(uuid.uuid4()))
    assert error_of(response, 404, "NOT_FOUND")["message"] == NOT_FOUND


def test_second_decision_after_completion_is_409():
    client = client_for()
    thread_id = start(client)
    approve(client, thread_id)

    response = approve(client, thread_id)

    assert "not waiting for an outline decision" in error_of(response, 409, "RUN_CONFLICT")["message"]


def test_decision_while_running_is_409():
    client = client_for(runs_cls=NoResumeRuns)
    thread_id = start(client)
    assert approve(client, thread_id).status_code == 202
    assert client.get(f"/research/{thread_id}").json()["status"] == "running"

    response = approve(client, thread_id)

    assert error_of(response, 409, "RUN_CONFLICT")["message"] == "the run is already running"


# ---------------------------------------------------------------- limits and errors


def test_paused_runs_do_not_count_toward_the_cap(monkeypatch):
    monkeypatch.setattr("api.runs.MAX_ACTIVE_RUNS", 1)
    client = client_for()
    start(client)
    start(client)  # the first run is paused, so it holds no slot


def test_executing_runs_are_capped_with_429(monkeypatch):
    monkeypatch.setattr("api.runs.MAX_ACTIVE_RUNS", 1)
    client = client_for(runs_cls=NoResumeRuns)
    first, second = start(client), start(client)
    assert approve(client, first).status_code == 202  # holds the only slot

    for response in (approve(client, second), client.post("/research", json={"topic": "x"})):
        assert error_of(response, 429, "TOO_MANY_RUNS")["message"] == TOO_MANY_RUNS
    assert client.get(f"/research/{second}").json()["status"] == "awaiting_approval"


def test_finished_runs_free_their_slot(monkeypatch):
    monkeypatch.setattr("api.runs.MAX_ACTIVE_RUNS", 1)
    client = client_for()
    for _ in range(2):
        assert approve(client, start(client)).status_code == 202


def test_planner_error_is_502_and_frees_its_slot(monkeypatch):
    monkeypatch.setattr("api.runs.MAX_ACTIVE_RUNS", 1)
    calls = []

    def bad_planner(state):
        calls.append(1)
        raise PlannerError("no usable outline")

    client = TestClient(create_app(runs_for({"planner": bad_planner}, retry_policies=FAST_RETRY)))

    for _ in range(2):  # the second is not a 429
        response = client.post("/research", json={"topic": "EVs"})
        # Fixed text, not the exception's.
        assert error_of(response, 502, "PLANNER_ERROR")["message"] == PLANNER_ERROR
    assert len(calls) == 6  # three attempts per run (graph retry policy)


def test_provider_error_is_502():
    def offline_planner(state):
        raise httpx.ConnectError("connection refused to api.groq.com")

    response = client_for({"planner": offline_planner}).post("/research", json={"topic": "EVs"})

    assert error_of(response, 502, "PROVIDER_ERROR")["message"] == PROVIDER_ERROR


def _groq_429(headers=None):
    from groq import RateLimitError

    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return RateLimitError("rate limited", response=httpx.Response(429, headers=headers or {}, request=request), body=None)


@pytest.mark.parametrize(
    "error, retry_after",
    [
        (_groq_429({"retry-after": "7"}), "7"),  # the provider's own Retry-After
        (_groq_429({"retry-after": "0.4"}), "1"),  # rounded up, at least 1s
        (_groq_429(), "60"),  # none given: free-tier limits are per minute
        (ModelRateLimitError("Gemini 429"), "60"),  # LangChain's provider-neutral type
    ],
    ids=["groq-retry-after", "sub-second", "groq-no-header", "langchain"],
)
def test_provider_rate_limit_is_503_with_retry_after(error, retry_after, caplog):
    def limited_planner(state):
        raise error  # what get_llm() raises once the SDK's own backoff is used up

    with caplog.at_level(logging.ERROR, logger="api.runs"):
        response = client_for({"planner": limited_planner}).post("/research", json={"topic": "EVs"})

    assert error_of(response, 503, "PROVIDER_RATE_LIMITED")["message"] == PROVIDER_RATE_LIMITED
    assert response.headers["retry-after"] == retry_after
    assert f"error_type={type(error).__name__}" in caplog.text


@pytest.mark.parametrize(
    "error",
    [ChatGoogleGenerativeAIError("Error calling model (500)"), ModelAPIError("server error")],
    ids=["gemini-wrapped", "langchain-model-error"],
)
def test_gemini_and_langchain_model_errors_are_502(error):
    # langchain_google_genai wraps Gemini's errors in its own classes (not `google.*`).
    def planner(state):
        raise error

    response = client_for({"planner": planner}).post("/research", json={"topic": "EVs"})

    assert error_of(response, 502, "PROVIDER_ERROR")["message"] == PROVIDER_ERROR


def _groq_error(cls, status):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return cls("Invalid API Key", response=httpx.Response(status, request=request), body=None)


def _auth_errors():
    from groq import AuthenticationError, PermissionDeniedError
    from langchain_google_genai.chat_models import GoogleAuthenticationError

    return [
        _groq_error(AuthenticationError, 401),
        _groq_error(PermissionDeniedError, 403),
        GoogleAuthenticationError("API key not valid"),
    ]


@pytest.mark.parametrize("error", _auth_errors(), ids=["groq-401", "groq-403", "gemini-401"])
def test_rejected_api_key_is_its_own_error_not_retry_later(error):
    # A bad key is not fixed by retrying, so it is not PROVIDER_ERROR ("try again later").
    def planner(state):
        raise error

    response = client_for({"planner": planner}).post("/research", json={"topic": "EVs"})

    assert error_of(response, 503, "PROVIDER_AUTH_FAILED")["message"] == PROVIDER_AUTH
    assert "retry-after" not in response.headers
    assert "Invalid API Key" not in response.text and "not valid" not in response.text


def test_validation_error_lists_fields_without_echoing_input():
    response = client_for().post("/research", json={"topic": "x" * 501, "extra": "secret-ish"})

    error = error_of(response, 422, "VALIDATION_ERROR")
    assert error["message"] == VALIDATION_ERROR
    assert {tuple(f["loc"]) for f in error["fields"]} == {("body", "topic"), ("body", "extra")}
    assert all(set(f) == {"loc", "message"} for f in error["fields"])
    assert "secret-ish" not in response.text and "x" * 501 not in response.text


def test_invalid_outline_decision_says_why():
    client = client_for()
    thread_id = start(client)

    error = error_of(approve(client, thread_id, {"decision": "edit"}), 422, "VALIDATION_ERROR")

    assert "an edited outline needs at least one section" in error["fields"][0]["message"]


def test_unknown_route_and_wrong_method_use_the_common_format():
    client = client_for()

    error_of(client.get("/nope"), 404, "NOT_FOUND")
    response = client.delete("/research")
    error_of(response, 405, "METHOD_NOT_ALLOWED")
    assert response.headers["allow"] == "POST"


def test_openapi_documents_each_routes_own_errors():
    spec = client_for().get("/openapi.json").json()

    expected = {
        ("/research", "post"): {"202", "422", "429", "500", "502", "503"},
        ("/research/{thread_id}/outline", "post"): {"202", "404", "409", "422", "429", "500"},
        ("/research/{thread_id}", "get"): {"200", "404", "422", "500"},
    }
    for (path, method), statuses in expected.items():
        responses = spec["paths"][path][method]["responses"]
        assert set(responses) == statuses, (path, method)
        for status in statuses - {"200", "202"}:
            schema = responses[status]["content"]["application/json"]["schema"]
            assert schema == {"$ref": "#/components/schemas/ErrorResponse"}
    assert "HTTPValidationError" not in spec["components"]["schemas"]


def test_bug_in_a_node_is_still_a_500():
    def buggy_planner(state):
        raise KeyError("oops")

    client = client_for({"planner": buggy_planner}, raise_server_exceptions=False)

    response = client.post("/research", json={"topic": "EVs"})

    assert error_of(response, 500, "INTERNAL_ERROR")["message"] == INTERNAL_ERROR
    assert "oops" not in response.text


def test_missing_api_key_is_503():
    # Real planner on purpose: conftest cleared every key, so get_llm() raises
    # ConfigError before any client is created or any network call is made.
    client = TestClient(create_app(ResearchRuns.in_memory()))

    response = client.post("/research", json={"topic": "EVs"})

    assert "GROQ_API_KEY" in error_of(response, 503, "CONFIG_ERROR")["message"]


# ---------------------------------------------------------------- GET /research/{id}


def test_get_unknown_id_is_404():
    client = client_for()
    start(client)  # another run exists; it must not leak into unknown ids

    response = client.get(f"/research/{uuid.uuid4()}")

    assert error_of(response, 404, "NOT_FOUND")["message"] == NOT_FOUND


def test_background_failure_is_reported_and_outline_kept():
    client = client_for({"writer": failing_writer})
    thread_id = start(client)
    approve(client, thread_id)

    body = client.get(f"/research/{thread_id}").json()

    assert body["status"] == "failed"
    assert body["error"] == RUN_FAILED.model_dump()  # exception text stays in the server log
    assert body["error"] == {"code": "RUN_FAILED", "message": RUN_FAILED.message}
    assert body["outline"]["topic"] == "EVs in India"


def test_run_stopped_mid_way_is_reported_as_failed(monkeypatch):
    runs = runs_for()
    client = TestClient(create_app(runs))
    thread_id = start(client)
    # What a restart leaves behind: work left to do, no interrupt, no error, nothing executing.
    stopped = SimpleNamespace(
        values=runs._snapshot(thread_id).values, interrupts=(), next=("writer",), tasks=()
    )
    monkeypatch.setattr(runs, "_snapshot", lambda tid: stopped)

    body = client.get(f"/research/{thread_id}").json()

    assert body["status"] == "failed"
    assert body["error"]["code"] == "RUN_STOPPED"


def test_report_failing_citation_integrity_is_200_with_null_report():
    client = client_for({"writer": drafted_with("src_unknown")})
    thread_id = start(client)
    approve(client, thread_id)

    response = client.get(f"/research/{thread_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["report"] is None
    # Validation details stay in the server log.
    assert body["error"] == {"code": "INTEGRITY_FAILED", "message": INTEGRITY_ERROR.message}
    assert body["status"] == "completed"
    assert body["outline"]["topic"] == "EVs in India"


def test_report_is_built_with_cited_sources():
    client = client_for({"writer": drafted_with(SOURCE.id, {SOURCE.id: SOURCE})})
    thread_id = start(client)
    approve(client, thread_id)

    body = client.get(f"/research/{thread_id}").json()

    assert body["error"] is None
    report = body["report"]
    assert list(report["sources"]) == [SOURCE.id]
    claims = [c for s in report["sections"] for c in s["claims"]]
    assert claims and all(c["source_ids"] == [SOURCE.id] for c in claims)


# ---------------------------------------------------------------- tagging, isolation, persistence


def test_both_phases_are_tagged_with_the_returned_thread_id():
    seen = {}

    def tagged(name, node):
        def run(state, config):
            seen[name] = (config["metadata"]["thread_id"], config["metadata"]["module"], config["tags"])
            return node(state)

        return run

    client = client_for(
        {"planner": tagged("planner", stubs.planner), "search": tagged("search", stubs.search)}
    )
    thread_id = start(client)
    approve(client, thread_id)

    assert set(seen) == {"planner", "search"}  # before and after the approval pause
    for node_thread_id, module, tags in seen.values():
        assert node_thread_id == thread_id
        assert module == "research"
        assert {"module:research", "version:v1"} <= set(tags)


def test_runs_are_isolated():
    client = client_for()
    first = start(client, "EVs in India")
    second = start(client, "Water scarcity in Africa")

    assert first != second
    assert client.get(f"/research/{first}").json()["topic"] == "EVs in India"
    assert client.get(f"/research/{second}").json()["topic"] == "Water scarcity in Africa"


def test_paused_run_survives_a_restart():
    """Status comes from the checkpoint, not process memory: a new app on the same
    checkpoint store sees the paused run and can approve it."""
    checkpointer = get_checkpointer(":memory:")

    def app_on_store():
        graph = build_research_graph(NO_LLM, checkpointer=checkpointer, outline_approval=True)
        return TestClient(create_app(ResearchRuns(graph)))

    thread_id = start(app_on_store())
    restarted = app_on_store()

    assert restarted.get(f"/research/{thread_id}").json()["status"] == "awaiting_approval"
    assert approve(restarted, thread_id).status_code == 202
    assert restarted.get(f"/research/{thread_id}").json()["status"] == "completed"


def test_health():
    response = client_for().get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_default_app_opens_and_closes_the_checkpoint_file(monkeypatch, tmp_path):
    db = tmp_path / "checkpoints.sqlite"
    monkeypatch.setenv("CHECKPOINT_DB", str(db))

    app = create_app()
    assert not hasattr(app.state, "runs")  # nothing opened at create/import time
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        runs = app.state.runs
    assert db.exists()
    with pytest.raises(Exception):  # connection closed on shutdown
        runs._graph.checkpointer.conn.execute("select 1")


@pytest.mark.parametrize(
    "graph_kwargs",
    [{"checkpointer": None}, {"outline_approval": False}],
    ids=["no-checkpointer", "no-approval"],
)
def test_runs_reject_a_graph_without_outline_approval(graph_kwargs):
    kwargs = {"checkpointer": get_checkpointer(":memory:"), "outline_approval": True, **graph_kwargs}
    if kwargs["checkpointer"] is None:
        kwargs["outline_approval"] = False  # build_research_graph itself refuses approval without one
    with pytest.raises(ValueError, match="outline_approval=True"):
        ResearchRuns(build_research_graph(NO_LLM, **kwargs))


# ---------------------------------------------------------------- logs

SECRET_TOPIC = "Confidential zebra merger 7781"


def api_records(caplog, prefix):
    return [r for r in caplog.records if r.name == "api.runs" and r.getMessage().startswith(prefix)]


def test_success_logs_carry_thread_id_and_not_the_topic(caplog):
    caplog.set_level(logging.INFO, logger="api.runs")
    client = client_for()
    thread_id = start(client, SECRET_TOPIC)
    approve(client, thread_id)

    for event in (
        "research.started",
        "research.awaiting_approval",
        "research.outline_decision",
        "research.completed",
    ):
        records = api_records(caplog, event)
        assert records, f"{event} not logged"
        assert all(f"thread_id={thread_id}" in r.getMessage() for r in records)
    assert SECRET_TOPIC not in caplog.text


def test_failure_is_logged_with_details_and_not_the_topic(caplog):
    caplog.set_level(logging.INFO, logger="api.runs")
    client = client_for({"writer": failing_writer})
    thread_id = start(client, SECRET_TOPIC)
    approve(client, thread_id)

    failed = api_records(caplog, "research.failed")
    assert len(failed) == 1
    assert f"thread_id={thread_id}" in failed[0].getMessage()
    assert "error_type=RuntimeError" in failed[0].getMessage()
    assert failed[0].exc_info  # traceback in the log, not the response
    assert "writer exploded" in caplog.text
    assert not api_records(caplog, "research.completed")
    assert SECRET_TOPIC not in caplog.text


def test_failed_start_is_logged_by_type_only(caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="api.runs")

    def bad_planner(state):
        raise PlannerError(f"outline for {state['topic']!r} has 0 usable sections")

    fixed_id = uuid.uuid4()
    monkeypatch.setattr("api.runs.uuid4", lambda: fixed_id)
    client = TestClient(create_app(runs_for({"planner": bad_planner}, retry_policies=FAST_RETRY)))

    assert client.post("/research", json={"topic": SECRET_TOPIC}).status_code == 502

    failed = api_records(caplog, "research.start_failed")
    assert len(failed) == 1
    assert f"thread_id={fixed_id}" in failed[0].getMessage()
    assert "error_type=PlannerError" in failed[0].getMessage()
    assert not failed[0].exc_info  # PlannerError quotes the topic: no traceback
    assert SECRET_TOPIC not in caplog.text


def test_integrity_failure_is_logged_with_thread_id(caplog):
    caplog.set_level(logging.INFO, logger="api.runs")
    client = client_for({"writer": drafted_with("src_unknown")})
    thread_id = start(client, SECRET_TOPIC)
    approve(client, thread_id)
    client.get(f"/research/{thread_id}")

    logged = api_records(caplog, "research.integrity_failed")
    assert len(logged) == 1
    assert f"thread_id={thread_id}" in logged[0].getMessage()
    assert "src_unknown" in logged[0].getMessage()
    assert SECRET_TOPIC not in caplog.text
