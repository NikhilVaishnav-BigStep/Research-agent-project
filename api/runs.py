"""Research runs behind the API, on top of T017's outline-approval flow.

    from api.runs import ResearchRuns

    runs = ResearchRuns.in_memory()                   # tests; the app uses from_settings()
    thread_id, outline = runs.start("EV two-wheelers in India")   # planner runs, then pauses
    runs.decide(thread_id, OutlineDecision(decision="approve"))   # 409 unless awaiting approval
    runs.resume(thread_id, decision)                   # search -> reader -> writer -> verify
    runs.get(thread_id)                                # RunResponse, or None if unknown

The graph is built with `outline_approval=True` and a checkpointer from
`agents.research.checkpoint.get_checkpointer()` (SQLite, `CHECKPOINT_DB`), and is
driven with `start_research` / `submit_outline_decision` from agents/research/approval.py.

A run's status is read from its checkpoint, so it survives restarts:

    interrupt pending           -> awaiting_approval
    executing in this process   -> running
    nothing left to run         -> completed
    a task failed, or stopped   -> failed

The only in-process state is `_active`, the thread_ids currently executing (planner
in POST, resume in a background task). It shrinks as runs finish, so nothing grows
without bound here; checkpoints are kept in the SQLite file by design (T017).

Clients only ever see fixed error messages; exception details go to the log, keyed by
thread_id, because provider errors can carry URLs, response bodies or LLM output.
A failed run's `error` is an `ErrorDetail` (RUN_FAILED, RUN_STOPPED, INTEGRITY_FAILED);
LangGraph keeps only a string repr of a failed task's error, so the cause is not told apart.
"""

import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any, Literal
from uuid import uuid4

from langchain_core.exceptions import ModelError
from langgraph.types import StateSnapshot
from pydantic import ValidationError

from agents.research.approval import (
    OutlineDecision,
    pending_outline_request,
    start_research,
    submit_outline_decision,
    thread_config,
)
from agents.research.checkpoint import get_checkpointer
from agents.research.compile import compile_report
from agents.research.feedback import latest_change, submit_feedback
from agents.research.graph import APPROVAL_NODE, NodeFn, build_research_graph
from agents.research.planner import PlannerError
from agents.research.state import ChangeRequest, Outline
from api.schemas import ErrorDetail, RunResponse, RunStatus
from core.config import ConfigError
from core.models import Report
from core.retry import is_auth_error, is_rate_limit_error, retry_after_seconds
from core.tracing import run_config

logger = logging.getLogger(__name__)

# Runs that may execute at once (planning in POST, or resumed after approval). Each
# holds a threadpool thread while it runs, so the cap keeps anyio's default pool of 40
# threads free for other requests. Runs waiting for approval hold nothing and don't count.
MAX_ACTIVE_RUNS = 8

# Top-level packages whose exceptions mean "the LLM/search provider failed" (502),
# not a bug in our code (500). SDKs are matched by module so none has to be imported.
# langchain_google_genai wraps Gemini's errors in its own classes.
PROVIDER_PACKAGES = frozenset(
    {"groq", "google", "langchain_google_genai", "httpx", "openai", "anthropic", "requests"}
)

INTEGRITY_ERROR = ErrorDetail(
    code="INTEGRITY_FAILED", message="report failed citation integrity; details are in the server log"
)
RUN_FAILED = ErrorDetail(code="RUN_FAILED", message="run failed; details are in the server log")
RUN_STOPPED = ErrorDetail(
    code="RUN_STOPPED",
    message="run stopped before finishing (e.g. the server restarted); start a new run",
)


class TooManyRunsError(RuntimeError):
    """MAX_ACTIVE_RUNS runs are already executing. The API answers 429."""


class ProviderError(RuntimeError):
    """The LLM or search provider failed while starting a run. The API answers 502."""


class ProviderRateLimitedError(ProviderError):
    """The provider still answered 429 after the SDK's backoff. The API answers 503.

    `retry_after` is the provider's Retry-After in seconds, when it sent one.
    """

    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("provider rate limit")
        self.retry_after = retry_after


class ProviderAuthError(ProviderError):
    """The provider refused the request with 401/403: a bad key, or an account without
    access (e.g. API not enabled, region or billing). Retrying won't help: the API answers
    503 `PROVIDER_AUTH_FAILED`."""

    def __init__(self) -> None:
        super().__init__("provider refused the credentials")


class RunNotFoundError(LookupError):
    """No run with that thread_id. The API answers 404."""


class RunConflictError(RuntimeError):
    """The run is not waiting for an outline decision (or is already running). 409."""


def is_provider_error(exc: BaseException) -> bool:
    """True for network errors and exceptions raised by a provider SDK or LangChain's
    provider-neutral `ModelError` (rate limit, auth, 5xx...)."""
    if isinstance(exc, (OSError, ModelError)):
        return True
    return any(cls.__module__.split(".")[0] in PROVIDER_PACKAGES for cls in type(exc).__mro__)


def provider_failure(exc: BaseException) -> ProviderError | None:
    """The API error for a provider failure (429 -> rate limited, 401/403 -> auth,
    any other provider/network error -> ProviderError), or None if `exc` isn't one."""
    if is_rate_limit_error(exc):
        retry_after = retry_after_seconds(exc)
        if retry_after is None:
            local_retry_after = getattr(exc, "retry_after", None)
            retry_after = local_retry_after if isinstance(local_retry_after, (int, float)) else None
        return ProviderRateLimitedError(retry_after)
    if is_auth_error(exc):
        return ProviderAuthError()
    if is_provider_error(exc):
        return ProviderError(type(exc).__name__)
    return None


class ResearchRuns:
    """Starts runs, applies outline decisions, resumes and reads runs (one thread per run)."""

    def __init__(self, graph: Any, *, on_close: Callable[[], None] | None = None) -> None:
        """`graph` must be built with a checkpointer and `outline_approval=True`.

        Raises:
            ValueError: the graph has no checkpointer or no outline-approval step.
        """
        if graph.checkpointer is None or APPROVAL_NODE not in graph.nodes:
            raise ValueError(
                "ResearchRuns needs a graph built with a checkpointer and outline_approval=True"
            )
        self._graph = graph
        self._on_close = on_close
        self._active: set[str] = set()
        self._lock = threading.Lock()

    @classmethod
    def from_checkpointer(
        cls, checkpointer: Any, nodes: Mapping[str, NodeFn] | None = None
    ) -> "ResearchRuns":
        """Runs on `checkpointer`; `close()` closes its connection. `nodes` overrides graph nodes."""
        graph = build_research_graph(nodes, checkpointer=checkpointer, outline_approval=True)
        return cls(graph, on_close=checkpointer.conn.close)

    @classmethod
    def from_settings(cls) -> "ResearchRuns":
        """Runs on the SQLite checkpoint file from `CHECKPOINT_DB` (what the app uses)."""
        return cls.from_checkpointer(get_checkpointer())

    @classmethod
    def in_memory(cls, nodes: Mapping[str, NodeFn] | None = None) -> "ResearchRuns":
        """Runs on an in-memory SQLite checkpointer (tests)."""
        return cls.from_checkpointer(get_checkpointer(":memory:"), nodes)

    def close(self) -> None:
        if self._on_close is not None:
            self._on_close()

    # ------------------------------------------------------------------ actions

    def start(self, topic: str) -> tuple[str, Outline]:
        """Run the planner for `topic` and pause for outline approval. Returns (thread_id, outline).

        Raises:
            TooManyRunsError: MAX_ACTIVE_RUNS runs are already executing.
            PlannerError: the LLM never returned a usable outline.
            ConfigError: a required API key is missing.
            ProviderRateLimitedError: the LLM provider still answered 429 after backoff.
            ProviderAuthError: the LLM provider refused the key or account (401/403).
            ProviderError: the LLM provider failed (network, 5xx...).
        """
        thread_id = str(uuid4())
        self._claim(thread_id)
        topic = topic.strip()
        try:
            logger.info("research.started thread_id=%s topic_chars=%d", thread_id, len(topic))
            config = run_config("research", topic=topic, thread_id=thread_id)
            result = start_research(self._graph, topic, thread_id, config=config)
            outline: Outline = result["outline"]
        except Exception as exc:
            expected = isinstance(exc, (PlannerError, ConfigError))
            # Expected failures are logged by type only: PlannerError messages quote the
            # topic, which is never logged. Anything else gets a traceback.
            logger.error(
                "research.start_failed thread_id=%s error_type=%s",
                thread_id,
                type(exc).__name__,
                exc_info=not expected,
            )
            mapped = None if expected else provider_failure(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        finally:
            self._release(thread_id)
        logger.info(
            "research.awaiting_approval thread_id=%s sections=%d", thread_id, len(outline.sections)
        )
        return thread_id, outline

    def decide(self, thread_id: str, decision: OutlineDecision) -> None:
        """Accept an outline decision and mark the run running; the caller then calls `resume`.

        Raises:
            RunNotFoundError: unknown thread_id.
            RunConflictError: the run is executing or not waiting for an outline decision.
            TooManyRunsError: MAX_ACTIVE_RUNS runs are already executing.
        """
        if not self._snapshot(thread_id).values:
            raise RunNotFoundError(thread_id)
        with self._lock:  # check-and-claim in one step: a second decision gets a 409
            if thread_id in self._active:
                raise RunConflictError("the run is already running")
            if pending_outline_request(self._graph, thread_id) is None:
                raise RunConflictError("the run is not waiting for an outline decision")
            if len(self._active) >= MAX_ACTIVE_RUNS:
                raise TooManyRunsError(f"{len(self._active)} research runs are already executing")
            self._active.add(thread_id)
        logger.info(
            "research.outline_decision thread_id=%s decision=%s sections=%d",
            thread_id,
            decision.decision,
            len(decision.sections or []),
        )

    def feedback(
        self, thread_id: str, instruction: str, section_id: str | None = None
    ) -> tuple[RunResponse, ChangeRequest]:
        """Apply one change request to the completed run (T018's feedback router and
        section update) and return the updated run and how the request was handled.

        Runs in the request (the caller waits): only the target sections are searched,
        read, written and verified again. If it fails, the thread is forked back to the
        finished checkpoint it had before, so the run stays `completed` with its previous
        report and the same request can simply be sent again.

        Raises:
            RunNotFoundError: unknown thread_id.
            RunConflictError: the run is executing, waiting for its outline, or failed.
            TooManyRunsError: MAX_ACTIVE_RUNS runs are already executing.
            ProviderRateLimitedError / ProviderAuthError / ProviderError: a provider failed.
        """
        snapshot = self._snapshot(thread_id)
        if not snapshot.values:
            raise RunNotFoundError(thread_id)
        if snapshot.interrupts or snapshot.next:  # waiting for its outline, failed or stopped
            status, _ = self._status(thread_id, snapshot)  # takes self._lock: call it outside
            raise RunConflictError(f"the run is {status.replace('_', ' ')}; feedback applies to a completed report")
        with self._lock:  # check-and-claim in one step: a concurrent request gets a 409
            if thread_id in self._active:
                raise RunConflictError("the run is already running")
            if len(self._active) >= MAX_ACTIVE_RUNS:
                raise TooManyRunsError(f"{len(self._active)} research runs are already executing")
            self._active.add(thread_id)
        logger.info(
            "research.feedback thread_id=%s instruction_chars=%d section_id=%s",
            thread_id,
            len(instruction),
            section_id,
        )
        try:
            config = run_config("research", topic=snapshot.values["topic"], thread_id=thread_id)
            state = submit_feedback(self._graph, thread_id, instruction, section_id=section_id, config=config)
        except Exception as exc:
            mapped = provider_failure(exc)
            logger.error(
                "research.feedback_failed thread_id=%s error_type=%s",
                thread_id,
                type(exc).__name__,
                exc_info=mapped is None,
            )
            self._graph.update_state(snapshot.config, None)  # back to the finished report
            if mapped is not None:
                raise mapped from exc
            raise
        finally:
            self._release(thread_id)
        change = latest_change(state)
        if change is None:  # submit_feedback always records one; guard against a silent no-op
            raise RuntimeError("feedback was not recorded")
        logger.info(
            "research.feedback_handled thread_id=%s status=%s change_type=%s updated=%d kept=%d",
            thread_id,
            change.status,
            change.change_type,
            len(change.updated),
            len(change.kept),
        )
        run = self.get(thread_id)
        if run is None:
            raise RunNotFoundError(thread_id)
        return run, change

    def resume(self, thread_id: str, decision: OutlineDecision) -> None:
        """Continue a run claimed by `decide` to the end (runs as a background task).

        Failures are not re-raised (Starlette drops background-task exceptions): the
        failed task stays in the checkpoint, so `get` reports `failed`.
        """
        try:
            topic = self._snapshot(thread_id).values["topic"]
            config = run_config("research", topic=topic, thread_id=thread_id)
            result = submit_outline_decision(
                self._graph, thread_id, decision.sections, config=config
            )
        except Exception as exc:
            logger.exception(
                "research.failed thread_id=%s error_type=%s", thread_id, type(exc).__name__
            )
            return
        finally:
            self._release(thread_id)
        logger.info("research.completed thread_id=%s version=%d", thread_id, result.get("version", 0))

    # ------------------------------------------------------------------ reads

    def get(self, thread_id: str) -> RunResponse | None:
        """The run's status, outline and report, or None if the thread is unknown."""
        snapshot = self._snapshot(thread_id)
        values = snapshot.values
        if not values:
            return None
        status, error = self._status(thread_id, snapshot)
        outline: Outline | None = values.get("outline")
        report, integrity_error = self._build_report(thread_id, values, outline)
        return RunResponse(
            thread_id=thread_id,
            status=status,
            topic=values["topic"],
            outline=outline,
            report=report,
            version=values.get("version", 0),
            errors=values.get("errors", []),
            error=error or integrity_error,
        )

    def _status(
        self, thread_id: str, snapshot: StateSnapshot
    ) -> tuple[RunStatus, ErrorDetail | None]:
        with self._lock:
            if thread_id in self._active:
                return "running", None
        if snapshot.interrupts:
            return "awaiting_approval", None
        if not snapshot.next:
            return "completed", None
        if any(task.error for task in snapshot.tasks):
            return "failed", RUN_FAILED
        # Work is left but nothing is executing it: the process stopped mid-run.
        return "failed", RUN_STOPPED

    def _build_report(
        self, thread_id: str, values: dict[str, Any], outline: Outline | None
    ) -> tuple[Report | None, ErrorDetail | None]:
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

    # ------------------------------------------------------------------ helpers

    def topic(self, thread_id: str) -> str:
        """The run's topic.

        Raises:
            RunNotFoundError: unknown thread_id.
        """
        values = self._snapshot(thread_id).values
        if not values:
            raise RunNotFoundError(thread_id)
        return values["topic"]

    def verified_report(self, thread_id: str, *, purpose: Literal["ingest", "analyse"] = "ingest") -> Report:
        """The finished run's report with only its verified sections (`compile_report`),
        for the knowledge base (T036) and the analysis (T030). `purpose` only words the
        conflict messages.

        Raises:
            RunNotFoundError: unknown thread_id.
            RunConflictError: the run hasn't completed, its report failed citation
                integrity, or no section was verified.
        """
        done = {"ingest": "ingested", "analyse": "analysed"}[purpose]
        snapshot = self._snapshot(thread_id)
        values = snapshot.values
        if not values:
            raise RunNotFoundError(thread_id)
        status, _ = self._status(thread_id, snapshot)
        if status != "completed":
            raise RunConflictError(f"the run is {status.replace('_', ' ')}; only a completed run can be {done}")
        try:
            report = compile_report(values)
        except ValueError as exc:  # pydantic ValidationError included: citation integrity
            logger.error("%s.integrity_failed thread_id=%s error_type=%s",
                         "kb" if purpose == "ingest" else "analysis", thread_id, type(exc).__name__)
            raise RunConflictError(f"the run's report failed citation integrity; it can't be {done}") from exc
        if not report.sections:
            raise RunConflictError(f"the run has no verified sections to {purpose}")
        return report

    def _snapshot(self, thread_id: str) -> StateSnapshot:
        return self._graph.get_state(thread_config(thread_id))

    def _claim(self, thread_id: str) -> None:
        with self._lock:
            if len(self._active) >= MAX_ACTIVE_RUNS:
                raise TooManyRunsError(f"{len(self._active)} research runs are already executing")
            self._active.add(thread_id)

    def _release(self, thread_id: str) -> None:
        with self._lock:
            self._active.discard(thread_id)
