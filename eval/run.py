"""Eval runner (T044): every test topic through one system version, every metric, one CSV.

    uv run python -m eval.run                              # version with-verify
    uv run python -m eval.run --version without-verify     # -> eval/results/without-verify.csv
    uv run python -m eval.compare eval/results/with-verify.csv eval/results/without-verify.csv

For each topic of `eval/test_set.json`, in order:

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
   LangSmith ingests traces in the background, so the run is polled a few times.

Each topic's row is appended to the CSV (`eval/results/<version>.csv` by default) as soon
as it is done, so a crash or Ctrl+C keeps the finished topics. Rerunning appends again;
`eval.compare` reads the last row per topic. The report-quality and system columns are
`eval.compare.metric_row`'s, so the comparison reads them as they are; the chatbot columns
come after them (compare them with `--extra-metrics`).

A topic that fails (a provider error, malformed judge output...) gets a row with
`status=error`, the metrics computed before the failure and the error, and the run goes
on; the exit code is then 1. A missing API key (`ConfigError`) or missing RAGAS stops the
whole run, since every topic would fail the same way. Judging spends LLM quota: several
judge calls per topic plus the research run itself.
"""

import argparse
import csv
import importlib.util
import json
import logging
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

ID_COLUMNS = ["topic_id", "topic", "version", "thread_id", "status", "error", "sections", "sources"]
REPORT_COLUMNS = ["citation_validity", "groundedness", "hallucination_rate", "coverage", "source_diversity", "structure"]
CHATBOT_COLUMNS = [
    "faithfulness", "answer_relevancy", "context_precision", "context_recall",
    "correct_refusal_rate", "false_refusal_rate", "chat_errors",
]
SYSTEM_COLUMNS = [
    "latency_s", "total_tokens", "prompt_tokens", "completion_tokens", "cost_usd",
    "llm_calls", "tool_calls", "search_calls",
]
COLUMNS = ID_COLUMNS + REPORT_COLUMNS + CHATBOT_COLUMNS + SYSTEM_COLUMNS

Row = dict[str, Any]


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

    Polls until the run is there and finished (`latency_s` set), at most `attempts` times;
    after that, returns what LangSmith has (None if nothing)."""
    settings = settings or get_settings()
    if not (settings.langsmith_tracing and settings.langsmith_api_key):
        return None
    runs: list[RunMetrics] = []
    for attempt in range(attempts):
        runs = [m for m in fetch(thread_id, settings=settings) if m.module == "research"]
        if runs and all(m.latency_s is not None for m in runs):
            break
        if attempt < attempts - 1:
            sleep(wait_s)
    else:
        logger.warning("eval.run.system_metrics_incomplete thread_id=%s runs=%d", thread_id, len(runs))
    return _combine(runs) if runs else None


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
        system_fn: thread_id -> the research run's RunMetrics, or None.
        **chatbot_kwargs: Passed to `chatbot_metrics` (e.g. `evaluate_fn`, `run_config`).

    A failure after the research run returns the row so far with `status="error"`;
    `ConfigError` and `RagasNotInstalledError` propagate.
    """
    from agents.research.compile import compile_report
    from eval.versions import run_version
    from kb.store import ingest_report

    thread_id = thread_id or f"eval-{version}-{case['id']}-{uuid.uuid4().hex[:8]}"
    row: Row = {"topic_id": case["id"], "topic": case["topic"], "version": version, "thread_id": thread_id}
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
        system = system_fn(thread_id)
        if system is not None:
            row.update(metric_row(system=system))
    except (ConfigError, RagasNotInstalledError):
        raise
    except Exception as exc:  # one topic's failure must not lose the others' results
        logger.exception("eval.run.topic_failed topic_id=%s", case["id"])
        return {**row, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
    return {**row, "status": "ok"}


# --- results file -----------------------------------------------------------------------------


def results_path(version: str) -> Path:
    return RESULTS_DIR / f"{version}.csv"


def append_row(path: str | Path, row: Row) -> None:
    """Append `row` (COLUMNS; None and missing are blank) to `path`, writing the header
    to a new or empty file.

    Raises:
        ValueError: The file exists with other columns (e.g. not a results file).
    """
    path = Path(path)
    if path.exists() and path.stat().st_size:
        with path.open(newline="", encoding="utf-8-sig") as f:
            header = next(csv.reader(f), [])
        if header != COLUMNS:
            raise ValueError(f"{path} has other columns; write the results to a new file (--out)")
        write_header = False
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_header = True
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        if write_header:
            writer.writeheader()
        writer.writerow({c: "" if row.get(c) is None else row[c] for c in COLUMNS})


def _summary(row: Row) -> str:
    if row["status"] != "ok":
        return f"error: {row['error']}"
    shown = ["groundedness", "coverage", "faithfulness", "correct_refusal_rate", "latency_s"]
    return ", ".join(f"{c} {row[c]:.2f}" for c in shown if row.get(c) is not None) or "ok"


def run_eval(
    cases: Iterable[Mapping[str, Any]],
    version: str,
    out: str | Path,
    *,
    echo: Callable[[str], None] = print,
    **topic_kwargs: Any,
) -> list[Row]:
    """`run_topic` for every case, each row appended to `out` when done. Returns the rows.

    Raises:
        ValueError: Unknown version, or `out` is a file with other columns.
    """
    if version not in VERSIONS:
        raise ValueError(f"unknown version {version!r}; expected one of {sorted(VERSIONS)}")
    cases = list(cases)
    rows = []
    for n, case in enumerate(cases, start=1):
        echo(f"[{n}/{len(cases)}] {case['id']}: {case['topic']}")
        row = run_topic(case, version, **topic_kwargs)
        append_row(out, row)
        echo(f"    {_summary(row)}")
        rows.append(row)
    return rows


# --- command line -----------------------------------------------------------------------------


def _require_ragas() -> None:
    """Fail before any topic runs (and spends quota) if the chatbot metrics can't."""
    if importlib.util.find_spec("ragas") is None:
        raise RagasNotInstalledError("RAGAS is not installed: run `uv sync --group eval`")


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
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    out = args.out or results_path(args.version)
    try:
        _require_ragas()
        rows = run_eval(load_test_set(args.test_set), args.version, out)
    except (ConfigError, RagasNotInstalledError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    failed = [r["topic_id"] for r in rows if r["status"] != "ok"]
    print(f"results: {out} ({len(rows) - len(failed)} of {len(rows)} topics ok)")
    if failed:
        print(f"failed: {', '.join(failed)} (see the error column)", file=sys.stderr)
        return 1
    return 0


__all__ = [
    "COLUMNS", "append_row", "chatbot_row", "langsmith_system_metrics", "load_test_set", "main",
    "results_path", "run_eval", "run_topic",
]

if __name__ == "__main__":
    sys.exit(main())
