"""System metrics per run, read from LangSmith: latency, tokens, cost, LLM and tool calls (T043).

    from agents.research.graph import run_research
    from eval.system_metrics import thread_metrics

    run_research("EVs in India", thread_id="eval-01")
    for m in thread_metrics("eval-01"):
        print(m.model_dump())

Runs are found by the `thread_id` metadata that `core.tracing.run_config` adds. One
thread can hold several top-level runs (e.g. a HITL resume), so a list is returned,
oldest first.

Needs `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` in `.env`. LangSmith ingests
traces in the background: pending traces are flushed first, but a run can still take
a few seconds to become queryable, so callers may need to retry on an empty result.
"""

import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from core.config import ConfigError, Settings, get_settings


class RunMetrics(BaseModel):
    """System metrics for one top-level run."""

    run_id: str
    thread_id: str | None = None
    module: str | None = None
    topic: str | None = None
    version: str | None = None
    latency_s: float | None = None  # None while the run is still in progress
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None  # None when LangSmith has no pricing for the model
    llm_calls: int = 0
    tool_calls: int = 0  # includes web searches (tools.search.search is traced as a tool)


def _latency(start: datetime | None, end: datetime | None) -> float | None:
    return (end - start).total_seconds() if start and end else None


def run_metrics(root: Any, runs: Iterable[Any]) -> RunMetrics:
    """Build RunMetrics from a LangSmith root run and every run in its trace.

    Token and cost totals come from the root run (LangSmith aggregates them over the
    trace); LLM and tool calls are counted from the trace's runs by `run_type`.
    """
    metadata = (root.extra or {}).get("metadata", {})
    run_types = [r.run_type for r in runs if r.id != root.id]
    return RunMetrics(
        run_id=str(root.id),
        thread_id=metadata.get("thread_id"),
        module=metadata.get("module"),
        topic=metadata.get("topic"),
        version=metadata.get("version"),
        latency_s=_latency(root.start_time, root.end_time),
        prompt_tokens=root.prompt_tokens or 0,
        completion_tokens=root.completion_tokens or 0,
        total_tokens=root.total_tokens or 0,
        cost_usd=float(root.total_cost) if root.total_cost is not None else None,
        llm_calls=run_types.count("llm"),
        tool_calls=run_types.count("tool"),
    )


def _client(settings: Settings) -> Any:
    from langsmith import Client  # here so importing this module needs no LangSmith key

    key = settings.langsmith_api_key.get_secret_value().strip() if settings.langsmith_api_key else ""
    if not key:
        raise ConfigError("LANGSMITH_API_KEY is not set. Add it to your .env file (see .env.example).")
    return Client(api_key=key)


def thread_metrics(thread_id: str, *, client: Any = None, settings: Settings | None = None) -> list[RunMetrics]:
    """Return metrics for every top-level run tagged with `thread_id`, oldest first.

    Args:
        thread_id: The thread_id passed to `run_config` / `run_research`.
        client: A `langsmith.Client` to use (default: one built from config; handy in tests).
        settings: Settings to use instead of `get_settings()`.

    Raises:
        ConfigError: No client given and LANGSMITH_API_KEY is not set.
    """
    from langchain_core.tracers.langchain import wait_for_all_tracers

    settings = settings or get_settings()
    client = client or _client(settings)
    wait_for_all_tracers()  # send pending traces before querying

    project = settings.langsmith_project
    thread_filter = f"and(eq(metadata_key, \"thread_id\"), eq(metadata_value, {json.dumps(thread_id)}))"
    roots = client.list_runs(project_name=project, is_root=True, filter=thread_filter)
    return [
        run_metrics(root, client.list_runs(project_name=project, trace_id=root.trace_id))
        for root in sorted(roots, key=lambda r: r.start_time)
    ]
