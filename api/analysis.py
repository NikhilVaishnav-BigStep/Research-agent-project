"""Analysis of finished research runs, for the API (T030).

    from api.analysis import ReportAnalyses

    analyses = ReportAnalyses.from_settings(runs)   # or ReportAnalyses.in_memory(runs, nodes=...)
    analyses.analyse(thread_id)                     # AnalysisResponse; run again to redo it
    analyses.get(thread_id)                         # the stored result, with `stale`

The analysis graph (agents/analysis: sentiment, source sentiment, recommendations) runs
on the run's verified report (`ResearchRuns.verified_report`, the same rule as
`compile_report`), synchronously in the request. Results are kept in the analysis
graph's own checkpointer, in the same SQLite file as the research runs
(`CHECKPOINT_DB`) but with the analysis allowlist (`agents.analysis.state.checkpoint_serde`)
and under thread `analysis:<thread_id>`, so they never mix with research checkpoints.
`get` marks a result `stale` when the run's report has changed since (e.g. after
feedback). Runs are tagged for LangSmith as module `analysis`.

Errors (mapped by api/errors.py): unknown run -> RunNotFoundError; run not finished /
nothing verified -> RunConflictError; the run is already being analysed ->
RunConflictError; MAX_ACTIVE_ANALYSES running -> TooManyRunsError; no stored analysis
-> AnalysisNotFoundError; provider failures -> ProviderError (and subclasses). A failed
analysis rolls back to the previous result (like feedback), so a stored analysis is
never replaced by a half-finished one. Logs use named events with ids and counts only.
"""

import logging
import sqlite3
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver

from agents.analysis.graph import NodeFn, build_analysis_graph
from agents.analysis.state import AnalysisState, checkpoint_serde, new_analysis_state
from agents.research.approval import thread_config
from api.runs import ResearchRuns, RunConflictError, TooManyRunsError, provider_failure
from api.schemas import AnalysisResponse
from core.config import ConfigError, get_settings
from core.models import Report
from core.tracing import run_config

logger = logging.getLogger(__name__)

THREAD_PREFIX = "analysis:"
MAX_ACTIVE_ANALYSES = 4  # each one makes several LLM calls and may run the local sentiment model


class AnalysisNotFoundError(LookupError):
    """The run exists but has no stored analysis yet."""


def analysis_thread(thread_id: str) -> str:
    """The checkpoint thread of a research run's analysis."""
    return f"{THREAD_PREFIX}{thread_id}"


def _same_report(a: Report, b: Report) -> bool:
    """Same sections and sources (ignoring the timestamps each compile sets)."""
    return a.sections == b.sections and a.sources == b.sources


class ReportAnalyses:
    """Runs and stores the analysis of finished research runs."""

    def __init__(self, runs: ResearchRuns, graph: Any, *, on_close: Callable[[], None] | None = None) -> None:
        """`graph` is a compiled analysis graph with a checkpointer (built with the analysis serde).

        Raises:
            ValueError: the graph has no checkpointer.
        """
        if graph.checkpointer is None:
            raise ValueError("ReportAnalyses needs an analysis graph built with a checkpointer")
        self._runs = runs
        self._graph = graph
        self._on_close = on_close
        self._active: set[str] = set()
        self._lock = threading.Lock()

    @classmethod
    def from_checkpointer(
        cls, runs: ResearchRuns, checkpointer: SqliteSaver, nodes: Mapping[str, NodeFn] | None = None
    ) -> "ReportAnalyses":
        """Analyses stored with `checkpointer`; `close()` closes its connection."""
        graph = build_analysis_graph(nodes, checkpointer=checkpointer)
        return cls(runs, graph, on_close=checkpointer.conn.close)

    @classmethod
    def from_settings(cls, runs: ResearchRuns) -> "ReportAnalyses":
        """Analyses stored in the SQLite file from `CHECKPOINT_DB` (what the app uses)."""
        return cls.from_checkpointer(runs, _sqlite_saver(get_settings().checkpoint_db_path()))

    @classmethod
    def in_memory(cls, runs: ResearchRuns, nodes: Mapping[str, NodeFn] | None = None) -> "ReportAnalyses":
        """Analyses in an in-memory SQLite database (tests)."""
        return cls.from_checkpointer(runs, _sqlite_saver(":memory:"), nodes)

    def close(self) -> None:
        if self._on_close is not None:
            self._on_close()

    # ------------------------------------------------------------------ actions

    def analyse(self, thread_id: str) -> AnalysisResponse:
        """Analyse the run's verified report (replacing an earlier analysis) and return it.

        Raises:
            RunNotFoundError, RunConflictError: see `ResearchRuns.verified_report`; also
                RunConflictError if the run is already being analysed.
            TooManyRunsError: MAX_ACTIVE_ANALYSES analyses are running.
            ProviderRateLimitedError / ProviderAuthError / ProviderError: a provider failed.
        """
        report = self._runs.verified_report(thread_id, purpose="analyse")
        self._claim(thread_id)
        config = thread_config(analysis_thread(thread_id), run_config("analysis", topic=report.topic, thread_id=thread_id))
        previous = self._graph.get_state(thread_config(analysis_thread(thread_id)))
        logger.info("analysis.started thread_id=%s sections=%d", thread_id, len(report.sections))
        try:
            state = self._graph.invoke(new_analysis_state(report), config)
        except Exception as exc:
            mapped = None if isinstance(exc, ConfigError) else provider_failure(exc)
            logger.error(
                "analysis.failed thread_id=%s error_type=%s",
                thread_id,
                type(exc).__name__,
                exc_info=mapped is None and not isinstance(exc, ConfigError),
            )
            if previous.values:  # keep the earlier, complete analysis
                self._graph.update_state(previous.config, None)
            if mapped is not None:
                raise mapped from exc
            raise
        finally:
            self._release(thread_id)
        logger.info(
            "analysis.completed thread_id=%s sections=%d sources=%d errors=%d",
            thread_id,
            len(state["section_sentiments"]),
            len(state["source_sentiments"]),
            len(state["errors"]),
        )
        return self._response(thread_id, state, current=report)

    # ------------------------------------------------------------------ reads

    def get(self, thread_id: str) -> AnalysisResponse:
        """The stored analysis of the run, marked `stale` if the report changed since.

        Raises:
            RunNotFoundError: unknown run.
            AnalysisNotFoundError: the run has no (complete) analysis yet.
        """
        self._runs.topic(thread_id)  # RunNotFoundError for an unknown run
        snapshot = self._graph.get_state(thread_config(analysis_thread(thread_id)))
        if not snapshot.values or snapshot.next:
            raise AnalysisNotFoundError(thread_id)
        try:
            current = self._runs.verified_report(thread_id, purpose="analyse")
        except RunConflictError:  # e.g. a change request is running: the report is in flux
            current = None
        return self._response(thread_id, snapshot.values, current=current)

    def _response(self, thread_id: str, state: AnalysisState, *, current: Report | None) -> AnalysisResponse:
        report = state["report"]
        sections = state.get("section_sentiments") or {}
        sources = state.get("source_sentiments") or {}
        return AnalysisResponse(
            thread_id=thread_id,
            report=report,
            stale=current is None or not _same_report(report, current),
            section_sentiments=[sections[s.id] for s in report.sections if s.id in sections],
            overall_sentiment=state.get("overall_sentiment"),
            source_sentiments=[sources[s.id] for s in report.references() if s.id in sources],
            recommendations=state.get("recommendations"),
            errors=state.get("errors") or [],
        )

    # ------------------------------------------------------------------ helpers

    def _claim(self, thread_id: str) -> None:
        with self._lock:  # check-and-claim in one step: a concurrent request gets a 409
            if thread_id in self._active:
                raise RunConflictError("the run is already being analysed")
            if len(self._active) >= MAX_ACTIVE_ANALYSES:
                raise TooManyRunsError(f"{len(self._active)} analyses are already running")
            self._active.add(thread_id)

    def _release(self, thread_id: str) -> None:
        with self._lock:
            self._active.discard(thread_id)


def _sqlite_saver(path: str | Path) -> SqliteSaver:
    """A SqliteSaver for analysis states (like `agents.research.checkpoint.get_checkpointer`,
    with the analysis allowlist)."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False is safe: SqliteSaver serialises access with its own lock.
    conn = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(conn, serde=checkpoint_serde())


__all__ = ["MAX_ACTIVE_ANALYSES", "AnalysisNotFoundError", "ReportAnalyses", "analysis_thread"]
