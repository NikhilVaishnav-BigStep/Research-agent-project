"""Eval runner (T044): every test topic through one system version, every metric, one CSV.

    uv run python -m eval.run                              # version with-verify
    uv run python -m eval.run --version without-verify     # -> eval/results/without-verify.csv
    uv run python -m eval.compare eval/results/with-verify.csv eval/results/without-verify.csv

Before the first topic, the runner checks what every topic needs, so a setup problem
costs no quota: the results file (its columns, UTF-8), RAGAS, and the LLM and embeddings
(built once and shared, so a missing key fails here). Then, for each topic of
`eval/test_set.json`, in order:

1. **Research:** `eval.versions.run_version(version, topic)` (no outline approval), traced
   with a fresh `thread_id` (`eval-<version>-<topic id>-<8 hex>`), then `compile_report`.
2. **Report metrics:** citation validity and groundedness (`eval.citation_metrics`, T040);
   coverage, source diversity and structure (`eval.report_metrics`, T041).
3. **Chatbot metrics** (`eval.chatbot_metrics`, T042): the report is ingested into the
   knowledge base under its thread_id, then the topic's `chat_qa` questions are asked:
   RAGAS scores and "I don't know" accuracy.
4. **System metrics** (`eval.system_metrics`, T043): latency, tokens, cost, LLM and tool
   calls of the research run, read from LangSmith. Only when tracing is on
   (`LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY`); otherwise those columns stay blank.
   LangSmith shows a finished run a few seconds later, and its API can fail for a moment,
   so it is polled a few times. If it still fails, or the run is still missing or
   unfinished (its numbers would be partial), the system columns stay blank and
   `system_error` says why; the topic's quality metrics still count.

Each topic's row is appended to the CSV (`eval/results/<version>.csv` by default) as soon
as it is done, so a crash or Ctrl+C keeps the finished topics. Rerunning appends again;
`eval.compare` reads the last row per topic and skips failed rows, so a failed rerun
never replaces a good result. The report-quality and system columns are
`eval.compare.metric_row`'s, so the comparison reads them as they are; the chatbot columns
come after them (compare them with `--extra-metrics`).

A topic that fails (a provider error, malformed judge output...) gets a row with
`status=error`, the metrics computed before the failure and the error, and the run goes
on; the exit code is then 1. A `ConfigError` or missing RAGAS during a topic (e.g. a key
only one step needs) writes that topic's row, then stops the run, since every later topic
would fail the same way.

The disk cache of searches and page reads (`CACHE_ENABLED`) is switched off for the run
by default: otherwise the version run second reuses the first one's searches and reads,
and its latency drops for reasons that have nothing to do with the version. `--use-cache`
keeps it (cheaper reruns while trying things out); the `cache` column records which.
Judging spends LLM quota: several judge calls per topic plus the research run itself.
"""

import argparse
import csv
import importlib.util
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from core.config import PROJECT_ROOT, ConfigError, Settings, get_settings
from eval.chatbot_metrics import ChatbotMetrics, RagasNotInstalledError, chatbot_metrics
from eval.citation_metrics import citation_metrics, url_exists
from eval.compare import metric_row
from eval.report_metrics import report_metrics
from eval.system_metrics import RunMetrics, thread_metrics
from eval.versions import VERSIONS, WITH_VERIFY

logger = logging.getLogger(__name__)

TEST_SET_PATH = PROJECT_ROOT / "eval" / "test_set.json"
RESULTS_DIR = PROJECT_ROOT / "eval" / "results"

# LangSmith makes a finished run queryable a few seconds later.
SYSTEM_METRICS_ATTEMPTS = 6
SYSTEM_METRICS_WAIT_S = 5.0

ID_COLUMNS = ["topic_id", "topic", "version", "thread_id", "status", "error", "cache", "sections", "sources"]
REPORT_COLUMNS = ["citation_validity", "groundedness", "hallucination_rate", "coverage", "source_diversity", "structure"]
CHATBOT_COLUMNS = [
    "faithfulness", "answer_relevancy", "context_precision", "context_recall",
    "correct_refusal_rate", "false_refusal_rate", "chat_errors",
]
SYSTEM_COLUMNS = [
    "latency_s", "total_tokens", "prompt_tokens", "completion_tokens", "cost_usd",
    "llm_calls", "tool_calls", "search_calls",
]
COLUMNS = ID_COLUMNS + REPORT_COLUMNS + CHATBOT_COLUMNS + SYSTEM_COLUMNS + ["system_error"]

Row = dict[str, Any]


class SystemMetricsError(Exception):
    """LangSmith could not be read (API or network error on every attempt)."""


class TopicAborted(Exception):
    """A topic hit an error every later topic would hit too (`ConfigError`, missing
    RAGAS). `row` is the topic's row so far; the original error is `__cause__`."""

    def __init__(self, row: Row):
        super().__init__(row.get("error"))
        self.row = row


# --- test set -------------------------------------------------------------------------------


def load_test_set(path: str | Path = TEST_SET_PATH) -> list[dict[str, Any]]:
    """The test topics (`id`, `topic`, `expected_aspects`, `chat_qa`)."""
    return json.loads(Path(path).read_text(encoding="utf-8"))["topics"]


# --- system metrics ---------------------------------------------------------------------------


def _combine(runs: Sequence[RunMetrics]) -> RunMetrics:
    """One RunMetrics for a thread's research runs (one unless it was resumed): sums;
    latency or cost is None if any run's is."""
    if len(runs) == 1:
        return runs[0]

    def total(name: str) -> Any:
        values = [getattr(r, name) for r in runs]
        return None if any(v is None for v in values) else sum(values)

    return runs[-1].model_copy(update={name: total(name) for name in SYSTEM_COLUMNS})


def langsmith_system_metrics(
    thread_id: str,
    *,
    settings: Settings | None = None,
    attempts: int = SYSTEM_METRICS_ATTEMPTS,
    wait_s: float = SYSTEM_METRICS_WAIT_S,
    fetch: Callable[..., list[RunMetrics]] = thread_metrics,
    sleep: Callable[[float], None] = time.sleep,
) -> RunMetrics | None:
    """The research run's system metrics from LangSmith, or None when tracing is off.

    Polls until the run is there and finished (`latency_s` set), at most `attempts` times.
    An API or network error counts as a failed attempt. Only finished runs are returned:
    an unfinished root run has no latency or cost, zero tokens and partial call counts,
    which would be averaged as measured values.

    Raises:
        SystemMetricsError: After the last attempt, the run is missing or unfinished, or
            that attempt failed (the error is its `__cause__`).
        ConfigError: From settings, at once (no retry).
    """
    settings = settings or get_settings()
    if not (settings.langsmith_tracing and settings.langsmith_api_key):
        return None
    runs: list[RunMetrics] = []
    error: Exception | None = None
    for attempt in range(max(attempts, 1)):
        error = None
        try:
            runs = [m for m in fetch(thread_id, settings=settings) if m.module == "research"]
        except ConfigError:
            raise
        except Exception as exc:  # LangSmith SDK, HTTP and network errors: system metrics are best effort
            error = exc
            logger.warning("eval.run.system_metrics_failed thread_id=%s attempt=%d error=%s",
                           thread_id, attempt + 1, type(exc).__name__)
        else:
            if runs and all(m.latency_s is not None for m in runs):
                break
        if attempt < attempts - 1:
            sleep(wait_s)
    else:
        if error is not None:
            raise SystemMetricsError(f"LangSmith: {type(error).__name__}: {error}") from error
        problem = "research run not finished" if runs else "no research run found"
        logger.warning("eval.run.system_metrics_incomplete thread_id=%s runs=%d", thread_id, len(runs))
        raise SystemMetricsError(f"LangSmith: {problem} after {max(attempts, 1)} attempts")
    return _combine(runs)


# --- one topic --------------------------------------------------------------------------------


def chatbot_row(metrics: ChatbotMetrics) -> Row:
    """The chatbot columns of a results row."""
    ragas, refusals = metrics.ragas, metrics.refusals
    return {
        "faithfulness": ragas.faithfulness,
        "answer_relevancy": ragas.answer_relevancy,
        "context_precision": ragas.context_precision,
        "context_recall": ragas.context_recall,
        "correct_refusal_rate": refusals.correct_refusal_rate,
        "false_refusal_rate": refusals.false_refusal_rate,
        "chat_errors": len(metrics.errors),
    }


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def run_topic(
    case: Mapping[str, Any],
    version: str,
    *,
    thread_id: str | None = None,
    overrides: Mapping[str, Any] | None = None,
    llm: Any = None,
    embeddings: Any = None,
    client: Any = None,
    check_url: Callable[[str], Any] = url_exists,
    system_fn: Callable[[str], RunMetrics | None] = langsmith_system_metrics,
    **chatbot_kwargs: Any,
) -> Row:
    """Run one test topic through `version` and compute every metric; one results row.

    Args:
        case: A test-set topic.
        version: A name from `eval.versions.VERSIONS`.
        thread_id: For the research run and the knowledge base (default: a fresh one).
        overrides: Research-graph node overrides (tests use offline nodes).
        llm: Judge and chatbot model (default `get_llm(temperature=0)` in each metric).
        embeddings, client: Knowledge-base embeddings and Chroma client (defaults from config).
        check_url: URL check for citation validity.
        system_fn: thread_id -> the research run's RunMetrics, or None; may raise
            SystemMetricsError (recorded in `system_error`, the topic still counts).
        **chatbot_kwargs: Passed to `chatbot_metrics` (e.g. `evaluate_fn`, `run_config`).

    A failure returns the row so far with `status="error"`.

    Raises:
        TopicAborted: `ConfigError` or `RagasNotInstalledError`; carries the row so far.
    """
    from agents.research.compile import compile_report
    from eval.versions import run_version
    from kb.store import ingest_report

    thread_id = thread_id or f"eval-{version}-{case['id']}-{uuid.uuid4().hex[:8]}"
    row: Row = {
        "topic_id": case["id"], "topic": case["topic"], "version": version, "thread_id": thread_id,
        "cache": "on" if get_settings().cache_enabled else "off",
    }
    try:
        state = run_version(version, case["topic"], thread_id=thread_id, overrides=overrides)
        report = compile_report(state)
        row.update(sections=len(report.sections), sources=len(report.sources))
        row.update(metric_row(citation=citation_metrics(report, llm, check_url=check_url)))
        row.update(metric_row(report=report_metrics(report, case["expected_aspects"], llm)))
        if embeddings is None:
            from kb.embeddings import get_embeddings

            embeddings = get_embeddings()
        ingest_report(report, thread_id, embeddings=embeddings, client=client)
        chat = chatbot_metrics(
            thread_id, report, case["chat_qa"], llm=llm, embeddings=embeddings, client=client, **chatbot_kwargs
        )
        row.update(chatbot_row(chat))
        try:
            system = system_fn(thread_id)
        except SystemMetricsError as exc:
            logger.warning("eval.run.no_system_metrics topic_id=%s", case["id"])
            row["system_error"] = str(exc)
        else:
            if system is not None:
                row.update(metric_row(system=system))
    except (ConfigError, RagasNotInstalledError) as exc:
        raise TopicAborted({**row, "status": "error", "error": _error(exc)}) from exc
    except Exception as exc:  # one topic's failure must not lose the others' results
        logger.exception("eval.run.topic_failed topic_id=%s", case["id"])
        return {**row, "status": "error", "error": _error(exc)}
    return {**row, "status": "ok"}


# --- results file -----------------------------------------------------------------------------


def results_path(version: str) -> Path:
    return RESULTS_DIR / f"{version}.csv"


def check_results_file(path: str | Path) -> bool:
    """Whether `path` can take results rows; True if it needs a header (new or empty).

    Raises:
        ValueError: The file has other columns or isn't UTF-8 (e.g. re-saved by Excel).
    """
    path = Path(path)
    if not path.exists() or not path.stat().st_size:
        return True
    try:
        with path.open(newline="", encoding="utf-8-sig") as f:
            header = next(csv.reader(f), [])
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not UTF-8 (re-saved by Excel?); write the results to a new file (--out)") from exc
    if header != COLUMNS:
        raise ValueError(f"{path} has other columns; write the results to a new file (--out)")
    return False


def append_row(path: str | Path, row: Row) -> None:
    """Append `row` (COLUMNS; None and missing are blank) to `path`, writing the header
    to a new or empty file.

    Raises:
        ValueError: See `check_results_file`.
    """
    path = Path(path)
    write_header = check_results_file(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        if write_header:
            writer.writeheader()
        writer.writerow({c: "" if row.get(c) is None else row[c] for c in COLUMNS})


def _summary(row: Row) -> str:
    if row["status"] != "ok":
        return f"error: {row['error']}"
    shown = ["groundedness", "coverage", "faithfulness", "correct_refusal_rate", "latency_s"]
    text = ", ".join(f"{c} {row[c]:.2f}" for c in shown if row.get(c) is not None) or "ok"
    return text + (f" (no system metrics: {row['system_error']})" if row.get("system_error") else "")


def _models(topic_kwargs: dict[str, Any]) -> None:
    """Build the LLM and embeddings once, before any topic: a missing key or unknown
    provider fails here instead of after a topic's research run."""
    if topic_kwargs.get("llm") is None:
        from core.llm import get_llm

        topic_kwargs["llm"] = get_llm(temperature=0)
    if topic_kwargs.get("embeddings") is None:
        from kb.embeddings import get_embeddings

        topic_kwargs["embeddings"] = get_embeddings()


def run_eval(
    cases: Iterable[Mapping[str, Any]],
    version: str,
    out: str | Path,
    *,
    echo: Callable[[str], None] = print,
    **topic_kwargs: Any,
) -> list[Row]:
    """`run_topic` for every case, each row appended to `out` when done. Returns the rows.

    Checks the version, the results file, the LLM and the embeddings before the first topic.

    Raises:
        ValueError: Unknown version, or `out` can't take results rows.
        ConfigError / RagasNotInstalledError: Before the first topic, or during one (that
            topic's row is written first).
    """
    if version not in VERSIONS:
        raise ValueError(f"unknown version {version!r}; expected one of {sorted(VERSIONS)}")
    check_results_file(out)
    _models(topic_kwargs)
    cases = list(cases)
    rows = []
    for n, case in enumerate(cases, start=1):
        echo(f"[{n}/{len(cases)}] {case['id']}: {case['topic']}")
        try:
            row = run_topic(case, version, **topic_kwargs)
        except TopicAborted as stop:
            append_row(out, stop.row)
            echo(f"    stopped: {stop.row['error']}")
            raise stop.__cause__ from None
        append_row(out, row)
        echo(f"    {_summary(row)}")
        rows.append(row)
    return rows


# --- command line -----------------------------------------------------------------------------


def _require_ragas() -> None:
    """Fail before any topic runs (and spends quota) if the chatbot metrics can't."""
    if importlib.util.find_spec("ragas") is None:
        raise RagasNotInstalledError("RAGAS is not installed: run `uv sync --group eval`")


def _disable_cache() -> None:
    """Switch the search/page cache off for this process (every later `get_settings()`)."""
    from tools.cache import _default_cache

    os.environ["CACHE_ENABLED"] = "false"
    get_settings.cache_clear()
    _default_cache.cache_clear()


def write_comparison_report(results_dir: Path | None = None) -> Path | None:
    """Write `comparison.md` (shown on the Evaluation page) once both versions have results.

    Best effort, so a missing or unreadable file never fails an evaluation run: returns the
    report's path, or None when it was not written."""
    from eval.compare import compare_files, render_markdown
    from eval.versions import WITHOUT_VERIFY

    results_dir = results_dir or RESULTS_DIR
    a, b = results_dir / f"{WITH_VERIFY}.csv", results_dir / f"{WITHOUT_VERIFY}.csv"
    if not (a.is_file() and b.is_file()):
        return None
    try:
        comparison = compare_files(a, b, label_a="with verify", label_b="without verify")
        report = results_dir / "comparison.md"
        report.write_text(render_markdown(comparison, title="with verify vs without verify"), encoding="utf-8")
    except (OSError, ValueError, csv.Error, UnicodeDecodeError):
        return None
    print(f"report: {report}")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.run",
        description="Run every test topic through one system version and write all metrics to a results CSV.",
    )
    parser.add_argument(
        "--version", default=WITH_VERIFY, choices=sorted(VERSIONS), help=f"system version (default {WITH_VERIFY})"
    )
    parser.add_argument("--test-set", type=Path, default=TEST_SET_PATH, help="test set JSON (default eval/test_set.json)")
    parser.add_argument("--out", type=Path, help="results CSV (default eval/results/<version>.csv); rows are appended")
    parser.add_argument(
        "--use-cache", action="store_true",
        help="keep the search/page disk cache on (cheaper, but the versions' latencies aren't comparable)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if not args.use_cache:
        _disable_cache()
    if get_settings().llm_fallback:
        print(
            "warning: LLM_FALLBACK is on, so a topic may be generated or judged by either provider. "
            "That mixes the provider effect into a with/without-verify comparison; use LLM_FALLBACK=false "
            "for the final comparison runs.",
            file=sys.stderr,
        )
    out = args.out or results_path(args.version)
    try:
        _require_ragas()
        rows = run_eval(load_test_set(args.test_set), args.version, out)
    except (ConfigError, RagasNotInstalledError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    failed = [r["topic_id"] for r in rows if r["status"] != "ok"]
    write_comparison_report()
    print(f"results: {out} ({len(rows) - len(failed)} of {len(rows)} topics ok)")
    if failed:
        print(f"failed: {', '.join(failed)} (see the error column)", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "COLUMNS", "SystemMetricsError", "TopicAborted", "append_row", "chatbot_row", "check_results_file",
    "langsmith_system_metrics", "load_test_set", "main", "results_path", "run_eval", "run_topic",
]

if __name__ == "__main__":
    sys.exit(main())
