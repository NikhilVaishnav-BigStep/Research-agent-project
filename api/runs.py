"""Research runs behind the API: start (until the outline), resume in the background, poll.

    from api.runs import ResearchRuns

    runs = ResearchRuns.in_memory()                  # or ResearchRuns.in_memory(nodes={...})
    thread_id, outline = runs.start("EV two-wheelers in India")   # planner runs, then pauses
    runs.resume(thread_id)                            # search -> reader -> writer -> verify
    runs.get(thread_id)                               # RunResponse, or None if unknown

The graph is compiled with `interrupt_after=["planner"]`, so `start()` returns as soon
as the outline exists and `resume()` continues the same checkpointed thread. This is
where T017's outline approval plugs in (an approve endpoint instead of auto-resume).

Storage is in memory (plan D4): the checkpointer and the status registry live in this
process, so runs are lost on restart and the server must run with a single worker.
A persistent checkpointer can be used later by passing its graph to `ResearchRuns(graph)`.

Clients only ever see fixed error messages; exception details go to the log, keyed by
thread_id, because provider errors can carry URLs, response bodies or LLM output.
"""

import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from agents.research.graph import NodeFn, build_research_graph, run_research
from agents.research.planner import PlannerError
from agents.research.state import Outline, checkpoint_serde
from api.schemas import RunResponse, RunStatus
from core.config import ConfigError
from core.models import Report
from core.tracing import run_config

logger = logging.getLogger(__name__)

# Runs that may be planning or running at once. Each holds a threadpool thread for its
# whole duration (planner in the POST request, the rest in a background task), so the cap
# keeps anyio's default pool of 40 threads from filling up.
MAX_ACTIVE_RUNS = 8

INTEGRITY_ERROR = "report failed citation integrity; details are in the server log"


class TooManyRunsError(RuntimeError):
    """MAX_ACTIVE_RUNS runs are already planning or running. The API answers 429."""


@dataclass(frozen=True)
class _Run:
    """Registry entry for one run."""

    topic: str
    status: RunStatus
    error: str | None = None


class ResearchRuns:
    """Starts, resumes and reads research runs; one LangGraph thread per run.

    In-memory, single process/worker only (plan D4). The registry is guarded by a
    lock because routes and background tasks run on different threads.
    """

    def __init__(self, graph: Any) -> None:
        """`graph` must be compiled with a checkpointer and `interrupt_after=["planner"]`.

        Raises:
            ValueError: the graph would not pause after the planner, or could not resume.
        """
        if graph.checkpointer is None or "planner" not in (graph.interrupt_after_nodes or ()):
            raise ValueError(
                'ResearchRuns needs a graph built with a checkpointer and interrupt_after=["planner"]'
            )
        self._graph = graph
        self._runs: dict[str, _Run] = {}
        self._starting = 0  # runs whose planner is executing (not yet in _runs)
        self._lock = threading.Lock()

    @classmethod
    def in_memory(cls, nodes: Mapping[str, NodeFn] | None = None) -> "ResearchRuns":
        """Runs backed by an in-memory checkpointer. `nodes` overrides graph nodes (tests)."""
        graph = build_research_graph(
            nodes,
            checkpointer=InMemorySaver(serde=checkpoint_serde()),
            interrupt_after=["planner"],
        )
        return cls(graph)

    def start(self, topic: str) -> tuple[str, Outline]:
        """Run the planner for `topic` and pause. Returns (thread_id, outline).

        Raises:
            TooManyRunsError: MAX_ACTIVE_RUNS runs are already planning or running.
            PlannerError: the LLM never returned a usable outline (nothing is registered).
            ConfigError: a required API key is missing (nothing is registered).
        """
        with self._lock:
            active = self._starting + sum(r.status == "running" for r in self._runs.values())
            if active >= MAX_ACTIVE_RUNS:
                raise TooManyRunsError(f"{active} research runs are already in progress")
            self._starting += 1
        thread_id = str(uuid4())
        try:
            logger.info("research.started thread_id=%s topic_chars=%d", thread_id, len(topic.strip()))
            values = run_research(topic, thread_id=thread_id, graph=self._graph)  # pauses after planner
            outline: Outline = values["outline"]
            with self._lock:
                self._runs[thread_id] = _Run(topic=values["topic"], status="running")
        except Exception as exc:
            # Expected failures are logged by type only: PlannerError messages quote the
            # topic, which is never logged. Anything else is a bug and gets a traceback.
            logger.error(
                "research.start_failed thread_id=%s error_type=%s",
                thread_id,
                type(exc).__name__,
                exc_info=not isinstance(exc, (PlannerError, ConfigError)),
            )
            raise
        finally:
            with self._lock:
                self._starting -= 1
        logger.info(
            "research.outline_ready thread_id=%s sections=%d", thread_id, len(outline.sections)
        )
        return thread_id, outline

    def resume(self, thread_id: str) -> None:
        """Continue a paused run to the end and record `completed` or `failed`."""
        with self._lock:
            run = self._runs.get(thread_id)
        if run is None:
            logger.warning("research.resume_unknown thread_id=%s", thread_id)
            return
        config = run_config("research", topic=run.topic, thread_id=thread_id)
        try:
            result = self._graph.invoke(None, config)
        # Records a background-job failure: Starlette drops exceptions raised in
        # background tasks, so without this a failed run would stay "running" forever.
        # This is not provider fallback; nothing is retried or swallowed silently.
        except Exception as exc:
            error = f"Run failed ({type(exc).__name__}); details are in the server log."
            self._set(thread_id, _Run(run.topic, "failed", error))
            logger.exception(
                "research.failed thread_id=%s error_type=%s", thread_id, type(exc).__name__
            )
            return
        self._set(thread_id, _Run(run.topic, "completed"))
        logger.info("research.completed thread_id=%s version=%d", thread_id, result.get("version", 0))

    def get(self, thread_id: str) -> RunResponse | None:
        """The run's status, outline and report, or None if the thread is unknown.

        Only runs that `start()` registered are visible: a run whose planner failed
        left a checkpoint but no thread_id was ever returned for it.
        """
        with self._lock:
            run = self._runs.get(thread_id)
        if run is None:
            return None
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        values = self._graph.get_state(config).values  # always set: start() registers after the planner checkpoint
        outline: Outline | None = values.get("outline")
        report, integrity_error = self._build_report(thread_id, values, outline)
        return RunResponse(
            thread_id=thread_id,
            status=run.status,
            topic=run.topic,
            outline=outline,
            report=report,
            version=values.get("version", 0),
            errors=values.get("errors", []),
            error=run.error or integrity_error,
        )

    def _build_report(
        self, thread_id: str, values: dict[str, Any], outline: Outline | None
    ) -> tuple[Report | None, str | None]:
        """Report with sections in outline order; (None, error) if citation integrity fails."""
        if outline is None:
            return None, None
        sections = values.get("sections", {})
        try:
            report = Report(
                topic=values["topic"],
                sections=[sections[s.id] for s in outline.sections if s.id in sections],
                sources=values.get("sources", {}),
            )
        except ValidationError as exc:
            # Messages only: the input values would include the topic and report text.
            detail = "; ".join(err["msg"] for err in exc.errors(include_input=False))
            logger.error("research.integrity_failed thread_id=%s detail=%s", thread_id, detail)
            return None, INTEGRITY_ERROR
        return report, None

    def _set(self, thread_id: str, run: _Run) -> None:
        with self._lock:
            self._runs[thread_id] = run
