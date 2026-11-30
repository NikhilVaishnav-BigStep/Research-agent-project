import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tracers.context import collect_runs
from langsmith.utils import get_env_var
from pydantic import ValidationError

from agents.research import stubs
from agents.research.graph import build_research_graph, run_research
from core import config
from core.config import Settings, get_settings
from core.tracing import run_config


def test_run_config_has_all_tags():
    cfg = run_config("research", topic="EVs in India", thread_id="t-1", settings=Settings(app_version="v2"))
    assert cfg["tags"] == ["module:research", "version:v2"]
    assert cfg["metadata"] == {"module": "research", "version": "v2", "topic": "EVs in India", "thread_id": "t-1"}
    assert cfg["configurable"] == {"thread_id": "t-1"}


def test_version_defaults_to_app_version_env(monkeypatch):
    monkeypatch.setenv("APP_VERSION", "v9")
    assert run_config("chatbot", topic="x", thread_id="t")["metadata"]["version"] == "v9"


def test_explicit_version_overrides_config():
    cfg = run_config("eval", topic="x", thread_id="t", version="v3", settings=Settings(app_version="v1"))
    assert cfg["metadata"]["version"] == "v3"


def test_tags_reach_the_run():
    """Tags and metadata from run_config are attached to the actual LLM run (what LangSmith records)."""
    seen = {}

    class Capture(BaseCallbackHandler):
        def on_chat_model_start(self, serialized, messages, *, tags=None, metadata=None, **kwargs):
            seen["tags"], seen["metadata"] = tags, metadata

    cfg = run_config("analysis", topic="AI chips", thread_id="t-7", settings=Settings())
    cfg["callbacks"] = [Capture()]
    FakeListChatModel(responses=["ok"]).invoke("hi", config=cfg)

    assert {"module:analysis", "version:v1"} <= set(seen["tags"])
    assert seen["metadata"]["topic"] == "AI chips"
    assert seen["metadata"]["thread_id"] == "t-7"


def test_research_graph_run_carries_tags():
    """run_research tags the graph run, and nodes inside it inherit the tags."""
    seen = {}

    def planner(state, config):  # stub planner (no LLM) that records the config it runs with
        seen["tags"], seen["metadata"] = config.get("tags", []), config.get("metadata", {})
        return stubs.planner(state)

    graph = build_research_graph(nodes={"planner": planner})
    with collect_runs() as cb:
        run_research("EVs in India", thread_id="t-graph", graph=graph)

    expected = {"module": "research", "version": "v1", "topic": "EVs in India", "thread_id": "t-graph"}
    (root,) = cb.traced_runs
    assert {"module:research", "version:v1"} <= set(root.tags)
    assert expected.items() <= root.extra["metadata"].items()
    assert {"module:research", "version:v1"} <= set(seen["tags"])
    assert expected.items() <= seen["metadata"].items()


def test_run_research_defaults_to_a_new_thread_id():
    graph = build_research_graph(nodes={"planner": stubs.planner})
    with collect_runs() as cb:
        run_research("EVs in India", graph=graph)
        run_research("EVs in India", graph=graph)
    first, second = (run.extra["metadata"]["thread_id"] for run in cb.traced_runs)
    assert first and second and first != second


def test_empty_app_version_rejected(monkeypatch):
    monkeypatch.setenv("APP_VERSION", "")
    with pytest.raises(ValidationError):
        Settings()


def test_get_settings_refreshes_langsmith_env_cache():
    """Values LangSmith cached before .env was loaded must not stick (tracing would stay off)."""
    assert get_env_var("PROJECT") is None  # LangSmith caches "not set"
    config.ENV_FILE.write_text("LANGSMITH_PROJECT=from-dotenv\n")
    get_settings()
    assert get_env_var("PROJECT") == "from-dotenv"
