import csv
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langsmith.run_helpers import is_traceable_function

from core.config import ConfigError, Settings
from eval.system_metrics import RunMetrics, record_thread_metrics, run_metrics, save_metrics, thread_metrics
from tools import fetch, search

T0 = datetime(2026, 11, 30, 12, 0, 0)


def make_run(run_type="chain", *, name="run", trace_id=None, start=T0, seconds=None, metadata=None, **usage):
    run_id = uuid4()
    return SimpleNamespace(
        id=run_id,
        name=name,
        trace_id=trace_id or run_id,
        run_type=run_type,
        start_time=start,
        end_time=start + timedelta(seconds=seconds) if seconds is not None else None,
        extra={"metadata": metadata or {}},
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        total_tokens=usage.get("total_tokens"),
        total_cost=usage.get("total_cost"),
    )


TAGS = {"module": "research", "version": "v1", "topic": "EVs in India", "thread_id": "t-1"}


def make_trace(start=T0):
    root = make_run(
        start=start, seconds=12.5, metadata=TAGS,
        prompt_tokens=900, completion_tokens=300, total_tokens=1200, total_cost=Decimal("0.0042"),
    )
    children = [
        make_run("chain", trace_id=root.id),  # a graph node
        make_run("llm", trace_id=root.id),
        make_run("llm", trace_id=root.id),
        make_run("tool", name="search", trace_id=root.id),
        make_run("tool", name="search", trace_id=root.id),
        make_run("tool", name="read_page", trace_id=root.id),
    ]
    return root, [root, *children]


class FakeClient:
    """Stands in for langsmith.Client: serves root runs by filter and runs by trace_id."""

    def __init__(self, traces):
        self.traces = traces  # list of (root, all_runs)
        self.calls = []

    def list_runs(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("is_root"):
            return iter([root for root, _ in self.traces])
        return iter(next(runs for root, runs in self.traces if root.trace_id == kwargs["trace_id"]))


def test_run_metrics_from_trace():
    root, runs = make_trace()
    m = run_metrics(root, runs)
    assert m == RunMetrics(
        run_id=str(root.id), thread_id="t-1", module="research", topic="EVs in India", version="v1",
        latency_s=12.5, prompt_tokens=900, completion_tokens=300, total_tokens=1200,
        cost_usd=0.0042, llm_calls=2, tool_calls=3, search_calls=2,
    )


def test_missing_usage_cost_and_end_time():
    root = make_run(metadata=TAGS)  # still running: no end_time, no tokens, no cost
    m = run_metrics(root, [root])
    assert m.latency_s is None
    assert (m.prompt_tokens, m.completion_tokens, m.total_tokens) == (0, 0, 0)
    assert m.cost_usd is None
    assert (m.llm_calls, m.tool_calls, m.search_calls) == (0, 0, 0)


def test_thread_metrics_queries_by_thread_id():
    client = FakeClient([make_trace()])
    (m,) = thread_metrics("t-1", client=client, settings=Settings(langsmith_project="proj"))

    root_query = client.calls[0]
    assert root_query["project_name"] == "proj"
    assert root_query["is_root"] is True
    assert '"thread_id"' in root_query["filter"] and '"t-1"' in root_query["filter"]
    assert m.total_tokens == 1200 and m.tool_calls == 3


def test_thread_metrics_returns_runs_oldest_first():
    later, earlier = make_trace(start=T0 + timedelta(minutes=5)), make_trace(start=T0)
    result = thread_metrics("t-1", client=FakeClient([later, earlier]), settings=Settings())
    assert [m.run_id for m in result] == [str(earlier[0].id), str(later[0].id)]


def test_thread_metrics_escapes_thread_id_in_filter():
    client = FakeClient([])
    assert thread_metrics('a"b', client=client, settings=Settings()) == []
    assert r'"a\"b"' in client.calls[0]["filter"]


def test_missing_langsmith_key_raises():
    with pytest.raises(ConfigError, match="LANGSMITH_API_KEY"):
        thread_metrics("t-1", settings=Settings())


def test_search_and_page_reads_are_traced_as_tools():
    assert is_traceable_function(search.search)
    assert is_traceable_function(fetch.read_page_entry)  # read_page and the reader both go through it


# --- saving results ------------------------------------------------------------------


def read_rows(path):
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_save_metrics_writes_one_row_per_run(tmp_path):
    path = tmp_path / "results" / "system_metrics.csv"  # folder is created
    first, second = run_metrics(*make_trace()), run_metrics(*make_trace(start=T0 + timedelta(minutes=1)))
    assert save_metrics([first, second], path) == [first, second]

    rows = read_rows(path)
    assert [r["run_id"] for r in rows] == [first.run_id, second.run_id]
    assert list(rows[0]) == list(RunMetrics.model_fields)
    assert rows[0]["total_tokens"] == "1200" and rows[0]["search_calls"] == "2"


def test_save_metrics_skips_runs_already_saved(tmp_path):
    path = tmp_path / "system_metrics.csv"
    first, second = run_metrics(*make_trace()), run_metrics(*make_trace())
    save_metrics([first], path)
    assert save_metrics([first, second], path) == [second]
    assert save_metrics([first, second], path) == []
    assert [r["run_id"] for r in read_rows(path)] == [first.run_id, second.run_id]  # one header, no duplicates


def test_record_thread_metrics_returns_and_saves(tmp_path):
    path = tmp_path / "system_metrics.csv"
    client = FakeClient([make_trace()])
    (m,) = record_thread_metrics("t-1", path=path, client=client, settings=Settings())
    (row,) = read_rows(path)
    assert row["run_id"] == m.run_id and row["thread_id"] == "t-1"

    # Recording again returns the run but does not save it twice.
    assert record_thread_metrics("t-1", path=path, client=client, settings=Settings()) == [m]
    assert len(read_rows(path)) == 1
