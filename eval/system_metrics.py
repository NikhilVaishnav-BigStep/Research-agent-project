"""System metrics per run, read from LangSmith: latency, tokens, cost, LLM and tool calls (T043).

    from agents.research.graph import run_research
    from eval.system_metrics import record_thread_metrics

    run_research("EVs in India", thread_id="eval-01")
    for m in record_thread_metrics("eval-01"):   # also saved to eval/results/system_metrics.csv
        print(m.model_dump())

Runs are found by the `thread_id` metadata that `core.tracing.run_config` adds. One
thread can hold several top-level runs (e.g. a HITL resume), so a list is returned,
oldest first. `thread_metrics` only returns them; `record_thread_metrics` also saves one
CSV row per run (`save_metrics`), skipping runs already in the file.

Tool calls are every traced tool run: web searches (`tools.search.search`) and page
reads (`tools.fetch.read_page_entry`, traced as "read_page"; cache hits included);
`search_calls` counts the searches alone.

Needs `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` in `.env`. LangSmith ingests
traces in the background: pending traces are flushed first, but a run can still take
a few seconds to become queryable, so callers may need to retry on an empty result.
"""

import csv
import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from core.config import PROJECT_ROOT, ConfigError, Settings, get_settings

RESULTS_PATH = PROJECT_ROOT / "eval" / "results" / "system_metrics.csv"
SEARCH_TOOL = "search"  # run name of tools.search.search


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
    tool_calls: int = 0  # web searches + page reads (both traced as tools)
    search_calls: int = 0  # web searches only


def _latency(start: datetime | None, end: datetime | None) -> float | None:
    return (end - start).total_seconds() if start and end else None


def run_metrics(root: Any, runs: Iterable[Any]) -> RunMetrics:
    """Build RunMetrics from a LangSmith root run and every run in its trace.

    Token and cost totals come from the root run (LangSmith aggregates them over the
    trace); LLM and tool calls are counted from the trace's runs by `run_type`.
    """
    metadata = (root.extra or {}).get("metadata", {})
    children = [r for r in runs if r.id != root.id]
    run_types = [r.run_type for r in children]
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
        search_calls=sum(1 for r in children if r.run_type == "tool" and r.name == SEARCH_TOOL),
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


def save_metrics(metrics: Iterable[RunMetrics], path: Path | str = RESULTS_PATH) -> list[RunMetrics]:
    """Append one CSV row per run to `path` (created with a header if missing).

    Runs whose `run_id` is already in the file are skipped, so recording the same
    thread twice does not duplicate rows. Returns the runs actually written.
    """
    path = Path(path)
    fields = list(RunMetrics.model_fields)
    saved_ids: set[str] = set()
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            saved_ids = {row["run_id"] for row in csv.DictReader(f)}

    new = [m for m in metrics if m.run_id not in saved_ids]
    if not new:
        return []
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if write_header:
            writer.writeheader()
        writer.writerows(m.model_dump() for m in new)
    return new


def record_thread_metrics(
    thread_id: str,
    *,
    path: Path | str = RESULTS_PATH,
    client: Any = None,
    settings: Settings | None = None,
) -> list[RunMetrics]:
    """`thread_metrics(thread_id)` and save every run to the results CSV (see `save_metrics`).

    Returns all runs of the thread, including ones that were already saved.
    """
    metrics = thread_metrics(thread_id, client=client, settings=settings)
    save_metrics(metrics, path)
    return metrics
