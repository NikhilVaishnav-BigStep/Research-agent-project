"""Read-only route for the Evaluation page: what `python -m eval.run` wrote to eval/results/.

    GET /evaluation  ->  {"versions": [...], "comparison": {...} | null, "report_markdown": str | null}

Nothing here runs an evaluation (that spends LLM quota and takes a long time): it only
reads the results CSVs and `comparison.md`, so the page shows whatever the command line
has produced so far. A missing file is not an error: that version has `topics: []`.
"""

import csv
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from core.config import PROJECT_ROOT
from eval.compare import METRICS, compare, load_results
from eval.versions import WITH_VERIFY, WITHOUT_VERIFY

RESULTS_DIR = PROJECT_ROOT / "eval" / "results"
REPORT_NAME = "comparison.md"
CHATBOT_METRICS = (
    "faithfulness", "answer_relevancy", "context_precision", "context_recall",
    "correct_refusal_rate", "false_refusal_rate",
)
METRIC_NAMES = (*METRICS, *CHATBOT_METRICS)


def _number(text: str | None) -> float | None:
    try:
        return float(text) if text and text.strip() else None
    except ValueError:
        return None


def read_version(name: str, results_dir: Path) -> dict[str, Any]:
    """One version's latest row per topic, and the mean of each metric over its ok topics."""
    path = results_dir / f"{name}.csv"
    latest: dict[str, dict[str, str]] = {}
    if path.is_file():
        try:
            with path.open(newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    if row.get("topic_id"):
                        latest[row["topic_id"]] = row  # the last row of a topic counts, as in eval.compare
        except (OSError, csv.Error, UnicodeDecodeError):
            latest = {}
    topics = [
        {
            "topic_id": row["topic_id"],
            "topic": row.get("topic") or "",
            "status": row.get("status") or "ok",
            "error": row.get("error") or "",
            "metrics": {m: v for m in METRIC_NAMES if (v := _number(row.get(m))) is not None},
        }
        for row in latest.values()
    ]
    means: dict[str, float] = {}
    for m in METRIC_NAMES:
        values = [t["metrics"][m] for t in topics if t["status"] == "ok" and m in t["metrics"]]
        if values:
            means[m] = sum(values) / len(values)
    return {"name": name, "file": f"eval/results/{name}.csv", "topics": topics, "means": means}


def read_evaluation(results_dir: Path = RESULTS_DIR) -> dict[str, Any]:
    versions = [read_version(name, results_dir) for name in (WITH_VERIFY, WITHOUT_VERIFY)]
    comparison = None
    if all(v["topics"] for v in versions):
        try:
            c = compare(
                load_results(results_dir / f"{WITH_VERIFY}.csv", extra_metrics=CHATBOT_METRICS),
                load_results(results_dir / f"{WITHOUT_VERIFY}.csv", extra_metrics=CHATBOT_METRICS),
                label_a="with verify",
                label_b="without verify",
            )
            comparison = {
                "topics": c.topics,
                "metrics": [{**m.model_dump(), "delta": m.delta} for m in c.metrics],
            }
        except (ValueError, OSError, csv.Error, UnicodeDecodeError):
            comparison = None  # no topic in common, no ok rows, or an unreadable file
    report = results_dir / REPORT_NAME
    try:
        markdown = report.read_text(encoding="utf-8") if report.is_file() else None
    except (OSError, UnicodeDecodeError):
        markdown = None
    return {"versions": versions, "comparison": comparison, "report_markdown": markdown}


def install_evaluation(app: FastAPI, results_dir: Path = RESULTS_DIR) -> None:
    @app.get("/evaluation")
    def get_evaluation() -> dict[str, Any]:  # blocking file reads: threadpool
        """Results of the evaluation runs found in eval/results/ (empty until one has run)."""
        return read_evaluation(results_dir)
