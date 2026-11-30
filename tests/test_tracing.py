from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from core.config import Settings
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
