"""POST /research/{id}/feedback (T020): apply a change request, return the updated report.

Offline, on T018's fakes (tests/test_feedback.py): a scripted router LLM, fake web
search/pages and a writer that can be switched off. That writer drafts sections from
scratch, so the requests here are `replace_sources`, the change type that redoes a
section (since T019, add/expand append to a verified section instead). Runs go through the API: start,
approve the outline, then send feedback on the completed report.
"""

import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from agents.research import stubs
from agents.research.checkpoint import get_checkpointer
from agents.research.feedback import make_feedback_router
from agents.research.graph import build_research_graph
from agents.research.reader import make_reader_node
from agents.research.search import make_search_node
from api import runs as runs_mod
from api.main import create_app
from api.runs import MAX_ACTIVE_RUNS, ResearchRuns
from tests.test_api import approve, error_of, start
from tests.test_feedback import FakeWeb, RouterLLM, Writer, classified, planner


class Setup:
    """An API client on a research graph built from T018's fakes."""

    def __init__(self, *router_outputs, writer=None):
        self.router = RouterLLM(*router_outputs)
        self.web = FakeWeb()
        self.writer = writer or Writer()
        nodes = {
            "planner": planner,
            "search": make_search_node(self.web.search),
            "reader": make_reader_node(self.web.read),
            "writer": self.writer,
            "verify": stubs.verify,
            "route_feedback": make_feedback_router(self.router),
        }
        checkpointer = get_checkpointer(":memory:")
        graph = build_research_graph(nodes, checkpointer=checkpointer, outline_approval=True)
        self.runs = ResearchRuns(graph, on_close=checkpointer.conn.close)
        self.client = TestClient(create_app(self.runs), raise_server_exceptions=False)

    def finished(self) -> str:
        thread_id = start(self.client)
        assert approve(self.client, thread_id).status_code == 202
        assert self.get(thread_id)["status"] == "completed"
        return thread_id

    def get(self, thread_id):
        return self.client.get(f"/research/{thread_id}").json()

    def feedback(self, thread_id, instruction="Replace the weak sources in section 2", **extra):
        return self.client.post(f"/research/{thread_id}/feedback", json={"instruction": instruction, **extra})


def section_claims(run) -> dict[str, list[str]]:
    return {s["id"]: [c["text"] for c in s["claims"]] for s in run["report"]["sections"]}


# ------------------------------------------------------------------ applied


def test_feedback_updates_only_the_target_section_and_returns_the_report():
    api = Setup(classified("replace_sources", 2))
    thread_id = api.finished()
    before = api.get(thread_id)

    response = api.feedback(thread_id)

    assert response.status_code == 200, response.text
    body = response.json()
    change = body["change"]
    assert (change["status"], change["change_type"], change["section_ids"], change["updated"]) == (
        "applied",
        "replace_sources",
        ["market"],
        ["market"],
    )
    run = body["run"]
    assert run["status"] == "completed" and run["version"] == before["version"] + 1
    after, old = section_claims(run), section_claims(before)
    assert after["market"] != old["market"] and after["market"][0].startswith("Market draft 2")
    assert after["background"] == old["background"] and after["policy"] == old["policy"]
    now = api.get(thread_id)  # what GET returns from now on (the report is rebuilt per call)
    assert (now["status"], now["version"], section_claims(now)) == (run["status"], run["version"], after)


def test_section_id_fixes_the_target():
    api = Setup(classified("replace_sources"))  # the router names no section
    thread_id = api.finished()

    change = api.feedback(thread_id, "Replace the sources here", section_id="policy").json()["change"]

    assert (change["section_ids"], change["status"]) == (["policy"], "applied")


def test_unsupported_request_changes_nothing():
    api = Setup(classified("unsupported", reason="not a change to the report"))
    thread_id = api.finished()
    before = api.get(thread_id)

    body = api.feedback(thread_id, "Write me a poem").json()

    assert body["change"]["status"] == "unsupported" and body["change"]["updated"] == []
    assert body["run"]["version"] == before["version"]
    assert section_claims(body["run"]) == section_claims(before)


def test_requests_are_applied_one_after_another():
    api = Setup(classified("replace_sources", 2), classified("replace_sources", 3))
    thread_id = api.finished()

    api.feedback(thread_id)
    second = api.feedback(thread_id, "Replace the weak sources in section 3").json()

    assert second["change"]["section_ids"] == ["policy"]
    assert second["run"]["version"] == api.get(thread_id)["version"]
    assert section_claims(second["run"])["market"][0].startswith("Market draft 2")  # first change kept


def test_edited_outline_then_feedback():
    api = Setup(classified("replace_sources", 1))
    thread_id = start(api.client)
    edited = {"decision": "edit", "sections": [{"title": "Market"}, {"title": "Policy"}]}
    assert approve(api.client, thread_id, edited).status_code == 202

    body = api.feedback(thread_id, "Replace the sources of section 1").json()

    assert [s["id"] for s in body["run"]["report"]["sections"]] == ["market", "policy"]
    assert body["change"]["section_ids"] == ["market"]


# ------------------------------------------------------------------ refused


def test_unknown_run_is_404():
    error_of(Setup().feedback("nope"), 404, "NOT_FOUND")


def test_run_waiting_for_its_outline_is_409():
    api = Setup()
    thread_id = start(api.client)

    error = error_of(api.feedback(thread_id), 409, "RUN_CONFLICT")

    assert error["message"] == "the run is awaiting approval; feedback applies to a completed report"


def test_failed_run_is_409():
    writer = Writer()
    writer.down = True
    api = Setup(writer=writer)
    thread_id = start(api.client)
    approve(api.client, thread_id)
    assert api.get(thread_id)["status"] == "failed"

    assert "the run is failed" in error_of(api.feedback(thread_id), 409, "RUN_CONFLICT")["message"]


def test_run_already_executing_is_409():
    api = Setup()
    thread_id = api.finished()
    api.runs._active.add(thread_id)

    assert error_of(api.feedback(thread_id), 409, "RUN_CONFLICT")["message"] == "the run is already running"


def test_too_many_executing_runs_is_429():
    api = Setup()
    thread_id = api.finished()
    api.runs._active.update(f"other-{n}" for n in range(MAX_ACTIVE_RUNS))

    error_of(api.feedback(thread_id), 429, "TOO_MANY_RUNS")


@pytest.mark.parametrize(
    "body",
    [{}, {"instruction": "   "}, {"instruction": "x" * 1001}, {"instruction": "ok", "extra": 1}, {"instruction": "ok", "section_id": ""}],
    ids=["missing", "blank", "too-long", "extra-field", "empty-section"],
)
def test_invalid_body_is_422(body):
    api = Setup()
    error_of(api.client.post("/research/any/feedback", json=body), 422, "VALIDATION_ERROR")


# ------------------------------------------------------------------ failures roll back


def test_provider_failure_keeps_the_previous_report_and_can_be_retried():
    writer = Writer()
    api = Setup(classified("replace_sources", 2), classified("replace_sources", 2), writer=writer)
    thread_id = api.finished()
    before = api.get(thread_id)
    writer.down = True

    error_of(api.feedback(thread_id), 502, "PROVIDER_ERROR")

    after_failure = api.get(thread_id)
    assert after_failure["status"] == "completed" and after_failure["version"] == before["version"]
    assert section_claims(after_failure) == section_claims(before)

    writer.down = False
    retry = api.feedback(thread_id).json()
    assert retry["change"]["status"] == "applied" and retry["run"]["version"] == before["version"] + 1


def _groq_429():
    from groq import RateLimitError

    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return RateLimitError("rate limited", response=httpx.Response(429, headers={"retry-after": "9"}, request=request), body=None)


def test_router_rate_limit_is_503_and_rolls_back():
    api = Setup(_groq_429())
    thread_id = api.finished()

    response = api.feedback(thread_id)

    error_of(response, 503, "PROVIDER_RATE_LIMITED")
    assert response.headers["retry-after"] == "9"
    assert api.get(thread_id)["status"] == "completed"


def test_bug_is_500_and_still_rolls_back():
    class BuggyWriter(Writer):
        def __call__(self, state):
            if self.drafts:  # the first run drafted already: this is the update
                raise KeyError("bug")
            return super().__call__(state)

    api = Setup(classified("replace_sources", 2), writer=BuggyWriter())
    thread_id = api.finished()

    error_of(api.feedback(thread_id), 500, "INTERNAL_ERROR")

    assert api.get(thread_id)["status"] == "completed"


# ------------------------------------------------------------------ tracing, logs, docs


def test_feedback_is_traced_on_the_run(monkeypatch):
    api = Setup()
    thread_id = api.finished()
    seen = {}

    def fake_submit(graph, tid, instruction, *, section_id=None, config=None):
        seen.update(config=config, section_id=section_id)
        raise ConnectionError("stop")

    monkeypatch.setattr(runs_mod, "submit_feedback", fake_submit)
    api.feedback(thread_id, section_id="market")

    assert "module:research" in seen["config"]["tags"]
    assert seen["config"]["metadata"]["thread_id"] == thread_id and seen["section_id"] == "market"


def test_logs_carry_ids_not_the_instruction(caplog):
    api = Setup(classified("replace_sources", 2))
    thread_id = api.finished()

    with caplog.at_level(logging.INFO, logger="api.runs"):
        api.feedback(thread_id, "a confidential-ish instruction about section 2")

    assert "research.feedback " in caplog.text and "research.feedback_handled" in caplog.text
    assert "confidential-ish" not in caplog.text


def test_openapi_documents_the_feedback_route():
    responses = Setup().client.get("/openapi.json").json()["paths"]["/research/{thread_id}/feedback"]["post"]["responses"]
    assert set(responses) == {"200", "404", "409", "422", "429", "500", "502", "503"}
    assert responses["409"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
