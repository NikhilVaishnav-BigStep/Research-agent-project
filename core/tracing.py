"""LangSmith tracing helpers.

Tracing is switched on by env vars in `.env` (LANGSMITH_TRACING, LANGSMITH_API_KEY,
LANGSMITH_PROJECT). `get_settings()` exports them so the LangSmith SDK picks them up.

Every run should be tagged with module, version, topic and thread_id. Build the run
config with `run_config()` and pass it to the top-level call only (e.g. `graph.invoke`):

    from core.tracing import run_config

    cfg = run_config("research", topic="EV two-wheelers in India", thread_id="abc-123")
    graph.invoke(state, config=cfg)

Do not pass it to `llm.invoke` inside nodes: child runs inherit the tags and metadata
automatically, and passing it again would rename them to `run_name`.
"""

from typing import Literal

from langchain_core.runnables import RunnableConfig

from core.config import Settings, get_settings

Module = Literal["research", "analysis", "chatbot", "eval"]


def run_config(
    module: Module,
    *,
    topic: str,
    thread_id: str,
    version: str | None = None,
    settings: Settings | None = None,
) -> RunnableConfig:
    """Return a RunnableConfig that tags the run with module, version, topic and thread_id.

    - `tags` are filterable labels in the LangSmith UI ("module:research", "version:v1").
    - `metadata` holds the same values as key/value pairs; LangSmith groups runs into
      threads by `metadata["thread_id"]`.
    - `configurable["thread_id"]` is what LangGraph checkpointers use to resume a run.

    Args:
        module: Which part of the system is running.
        topic: The research topic for this run.
        thread_id: Session/thread identifier shared by all runs of one conversation.
        version: System version. Defaults to `APP_VERSION` from config.
        settings: Settings to use instead of `get_settings()` (handy in tests).
    """
    settings = settings or get_settings()
    version = version or settings.app_version
    return {
        "run_name": f"{module}:{topic}",
        "tags": [f"module:{module}", f"version:{version}"],
        "metadata": {"module": module, "version": version, "topic": topic, "thread_id": thread_id},
        "configurable": {"thread_id": thread_id},
    }
