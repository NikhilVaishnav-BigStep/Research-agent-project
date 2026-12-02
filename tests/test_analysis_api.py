"""POST/GET /analysis/{thread_id} (T030): analyse a finished run's report and read it back.

Offline: research runs come from T020's setup (scripted router, fake web, fake writer,
stub verify); the analysis graph runs with the LLM nodes stubbed (sentiment) or faked
(recommendations) and the real source-sentiment node on conftest's offline model.
"""

import pytest
from fastapi.testclient import TestClient

from agents.analysis import stubs as analysis_stubs
from agents.analysis.state import RecommendationItem, Recommendations
from api import analysis as analysis_mod
from api.analysis import MAX_ACTIVE_ANALYSES, ReportAnalyses, analysis_thread
from api.main import create_app
from tests.test_feedback import classified
from tests.test_feedback_api import Setup


def recommendations(state):
    """Fake T029 node: one takeaway per written section, citing it."""
    items = [RecommendationItem(text=f"Watch {s.title}", section_ids=[s.id]) for s in state["report"].sections if s.claims]
    return {"recommendations": Recommendations(takeaways=items)}


NO_LLM = {"sentiment": analysis_stubs.sentiment, "recommendations": recommendations}


class Api:
    """The API on finished-able research runs plus an in-memory analysis store."""

    def __init__(self, nodes=None, *router_outputs):
        self.setup = Setup(*(router_outputs or (classified("replace_sources", 2),)))
        self.analyses = ReportAnalyses.in_memory(self.setup.runs, {**NO_LLM, **(nodes or {})})
        self.client = TestClient(create_app(self.setup.runs, analyses=self.analyses), raise_server_exceptions=False)

    def finished(self) -> str:
        return self.setup.finished()

    def analyse(self, thread_id):
        return self.client.post(f"/analysis/{thread_id}")

    def get(self, thread_id):
        return self.client.get(f"/analysis/{thread_id}")


def error_of(response):
    return response.json()["error"]


# ------------------------------------------------------------------ analyse + read back


def test_analyse_returns_every_result_in_report_order():
    api = Api()
    thread_id = api.finished()

    response = api.analyse(thread_id)

    assert response.status_code == 200, response.text
    body = response.json()
    section_ids = [s["id"] for s in body["report"]["sections"]]
    assert section_ids == ["background", "market", "policy"]
    assert [s["section_id"] for s in body["section_sentiments"]] == section_ids
    assert body["overall_sentiment"]["label"] == "neutral"
    cited = [s for s in body["report"]["sources"]]  # the report holds cited sources only
    assert {s["source_id"] for s in body["source_sentiments"]} == set(cited)
    assert [i["section_ids"] for i in body["recommendations"]["takeaways"]] == [[sid] for sid in section_ids]
    assert body["stale"] is False and body["thread_id"] == thread_id


def test_get_returns_the_stored_analysis():
    api = Api()
    thread_id = api.finished()
    analysed = api.analyse(thread_id).json()

    response = api.get(thread_id)

    assert response.status_code == 200
    assert response.json() == analysed


def test_get_before_any_analysis_is_not_analysed():
    api = Api()
    thread_id = api.finished()
    response = api.get(thread_id)
    assert response.status_code == 404
    assert error_of(response)["code"] == "NOT_ANALYSED"
    assert "POST /analysis/" in error_of(response)["message"]


@pytest.mark.parametrize("method", ["post", "get"])
def test_unknown_run_is_404(method):
    api = Api()
    response = getattr(api.client, method)("/analysis/no-such-run")
    assert response.status_code == 404 and error_of(response)["code"] == "NOT_FOUND"


def test_analysis_becomes_stale_after_feedback_and_fresh_after_running_again():
    api = Api()
    thread_id = api.finished()
    api.analyse(thread_id)

    assert api.setup.feedback(thread_id).status_code == 200  # replace_sources in section 2
    assert api.get(thread_id).json()["stale"] is True

    again = api.analyse(thread_id).json()
    assert again["stale"] is False
    assert api.get(thread_id).json()["stale"] is False


def test_analysis_is_stored_apart_from_the_research_run():
    api = Api()
    thread_id = api.finished()
    def essentials(run):  # GET rebuilds the report each call, so its timestamps differ
        return run["status"], run["version"], run["report"]["sections"], run["report"]["sources"]

    before = api.setup.get(thread_id)
    api.analyse(thread_id)
    assert essentials(api.setup.get(thread_id)) == essentials(before)  # the research run is untouched
    assert analysis_thread(thread_id) == f"analysis:{thread_id}"


# ------------------------------------------------------------------ conflicts and limits


def test_run_waiting_for_its_outline_is_409():
    api = Api()
    thread_id = api.setup.client.post("/research", json={"topic": "EVs"}).json()["thread_id"]
    response = api.analyse(thread_id)
    assert response.status_code == 409
    assert error_of(response)["message"] == "the run is awaiting approval; only a completed run can be analysed"


def test_run_already_being_analysed_is_409():
    api = Api()
    thread_id = api.finished()
    api.analyses._active.add(thread_id)
    response = api.analyse(thread_id)
    assert response.status_code == 409
    assert error_of(response)["message"] == "the run is already being analysed"


def test_too_many_analyses_is_429():
    api = Api()
    thread_id = api.finished()
    api.analyses._active.update(f"other-{i}" for i in range(MAX_ACTIVE_ANALYSES))
    response = api.analyse(thread_id)
    assert response.status_code == 429 and error_of(response)["code"] == "TOO_MANY_RUNS"


def test_the_claim_is_released_after_each_analysis():
    api = Api()
    thread_id = api.finished()
    assert api.analyse(thread_id).status_code == 200
    assert api.analyses._active == set()
    assert api.analyse(thread_id).status_code == 200


# ------------------------------------------------------------------ failures keep the previous analysis


class Switch:
    """A recommendations node that fails while `fail` is set."""

    def __init__(self):
        self.fail: Exception | None = None

    def __call__(self, state):
        if self.fail is not None:
            raise self.fail
        return recommendations(state)


@pytest.mark.parametrize(
    "error, status, code",
    [
        (ConnectionError("provider down"), 502, "PROVIDER_ERROR"),
        (RuntimeError("a bug"), 500, "INTERNAL_ERROR"),
    ],
)
def test_failed_analysis_keeps_the_previous_one(error, status, code):
    node = Switch()
    api = Api({"recommendations": node})
    thread_id = api.finished()
    first = api.analyse(thread_id).json()

    node.fail = error
    response = api.analyse(thread_id)

    assert response.status_code == status and error_of(response)["code"] == code
    assert "provider down" not in response.text and "a bug" not in response.text  # details stay in the log
    assert api.get(thread_id).json() == first
    assert api.analyses._active == set()


def test_failed_first_analysis_leaves_nothing_half_done():
    node = Switch()
    node.fail = ConnectionError("provider down")
    api = Api({"recommendations": node})
    thread_id = api.finished()
    assert api.analyse(thread_id).status_code == 502
    assert error_of(api.get(thread_id))["code"] == "NOT_ANALYSED"


def test_logs_carry_ids_not_report_text(caplog):
    api = Api()
    thread_id = api.finished()
    with caplog.at_level("INFO", logger=analysis_mod.__name__):
        api.analyse(thread_id)
    events = [r.getMessage() for r in caplog.records if r.name == analysis_mod.__name__]
    assert any(e.startswith("analysis.started thread_id=") for e in events)
    assert any(e.startswith("analysis.completed thread_id=") for e in events)
    assert not any("draft" in e for e in events)  # claim text never logged


# ------------------------------------------------------------------ storage and docs


def test_analyses_survive_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKPOINT_DB", str(tmp_path / "checkpoints.sqlite"))
    setup = Setup(classified("replace_sources", 2))
    thread_id = setup.finished()

    first = ReportAnalyses.from_checkpointer(setup.runs, analysis_mod._sqlite_saver(tmp_path / "a.sqlite"), NO_LLM)
    stored = first.analyse(thread_id)
    first.close()

    second = ReportAnalyses.from_checkpointer(setup.runs, analysis_mod._sqlite_saver(tmp_path / "a.sqlite"), NO_LLM)
    assert second.get(thread_id) == stored
    second.close()


def test_from_settings_uses_the_checkpoint_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKPOINT_DB", str(tmp_path / "db" / "checkpoints.sqlite"))
    setup = Setup(classified("replace_sources", 2))
    analyses = ReportAnalyses.from_settings(setup.runs)
    analyses.close()
    assert (tmp_path / "db" / "checkpoints.sqlite").exists()


def test_openapi_documents_the_analysis_routes():
    api = Api()
    paths = api.client.get("/openapi.json").json()["paths"]
    assert set(paths["/analysis/{thread_id}"]) == {"post", "get"}
    assert {"404", "409", "429", "502", "503"} <= set(paths["/analysis/{thread_id}"]["post"]["responses"])
