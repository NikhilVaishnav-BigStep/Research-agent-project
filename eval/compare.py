"""Compare two system versions on the test set (T045): table, charts and findings.

    uv run python -m eval.compare eval/results/with-verify.csv eval/results/without-verify.csv \\
        --labels "with verify" "without verify" --out eval/results/verify_comparison.md

Brief, Module 4: "a comparison of at least two versions of your system (for example ...
with/without a verification step). Explain what changed and what you learned."

Input: two results files from the eval runner (T044, `python -m eval.run --version
<name>` → `eval/results/<name>.csv`), one row per test topic, keyed by `topic_id`
(or `id` / `topic`), one column per metric. `metric_row` turns this project's metric
objects into exactly those columns, so the runner and this comparison agree on names.

Output (`render_markdown`):

* a table with **every metric** found in either file: mean per version over the topics
  both versions ran, the difference, and which version is better for metrics whose
  direction is known (`METRICS`);
* Mermaid charts (they render on GitHub, no plotting library): the 0-1 report-quality
  metrics side by side, and per-topic groundedness;
* a per-topic table of the report-quality metrics;
* **findings**: one sentence per known metric, plus a summary of what verification
  changed in quality and what it cost (`findings`).

Missing values (a metric a version didn't produce for a topic) are left out of that
metric's mean, and the table says over how many topics each mean is taken.
"""

import argparse
import csv
import math
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from core.config import PROJECT_ROOT

ID_COLUMNS: tuple[str, ...] = ("topic_id", "id", "topic")
Direction = Literal["higher", "lower"]


class Metric(BaseModel):
    label: str
    group: Literal["Report quality", "System"]
    better: Direction | None
    unit: Literal["score", "rubric", "seconds", "count", "usd"] = "score"
    # Computed from another metric (hallucination rate = 1 - groundedness): shown in the
    # table, but not counted again in the findings summary.
    derived: bool = False


# Known metric columns, in table order. Any other numeric column is compared too, with
# no direction (the table shows the difference but names no winner).
METRICS: dict[str, Metric] = {
    "citation_validity": Metric(label="Citation validity", group="Report quality", better="higher"),
    "groundedness": Metric(label="Groundedness", group="Report quality", better="higher"),
    "hallucination_rate": Metric(label="Hallucination rate", group="Report quality", better="lower", derived=True),
    "coverage": Metric(label="Coverage", group="Report quality", better="higher"),
    "source_diversity": Metric(label="Source diversity", group="Report quality", better="higher"),
    "structure": Metric(label="Structure & readability (1-5)", group="Report quality", better="higher", unit="rubric"),
    "latency_s": Metric(label="Latency per run", group="System", better="lower", unit="seconds"),
    "total_tokens": Metric(label="Total tokens", group="System", better="lower", unit="count"),
    "prompt_tokens": Metric(label="Prompt tokens", group="System", better="lower", unit="count"),
    "completion_tokens": Metric(label="Completion tokens", group="System", better="lower", unit="count"),
    "cost_usd": Metric(label="Estimated cost", group="System", better="lower", unit="usd"),
    "llm_calls": Metric(label="LLM calls", group="System", better="lower", unit="count"),
    "tool_calls": Metric(label="Tool calls", group="System", better="lower", unit="count"),
    "search_calls": Metric(label="Search calls", group="System", better="lower", unit="count"),
}
QUALITY_SCORES = ("citation_validity", "groundedness", "coverage", "source_diversity")  # 0-1, charted

Results = dict[str, dict[str, float]]  # topic id -> metric -> value


# --- the runner's columns ------------------------------------------------------------------


def metric_row(*, citation: Any = None, report: Any = None, system: Any = None) -> dict[str, float | None]:
    """One results row from this project's metric objects (any of them may be None):
    `eval.citation_metrics.CitationMetrics`, `eval.report_metrics.ReportMetrics` and
    `eval.system_metrics.RunMetrics`. Column names match METRICS."""
    row: dict[str, float | None] = {}
    if citation is not None:
        # An empty report scores 0 with a 0 hallucination rate; as data that would make
        # a version that drops everything "win" on hallucinations, so it is left blank.
        validity, grounded = citation.citation_validity, citation.groundedness
        row["citation_validity"] = validity.score if validity.total else None
        row["groundedness"] = grounded.score if grounded.total else None
        row["hallucination_rate"] = grounded.hallucination_rate if grounded.total else None
    if report is not None:
        row["coverage"] = report.coverage.score
        row["source_diversity"] = report.diversity.score
        row["structure"] = report.structure.overall
    if system is not None:
        for name in ("latency_s", "total_tokens", "prompt_tokens", "completion_tokens", "cost_usd",
                     "llm_calls", "tool_calls", "search_calls"):
            value = getattr(system, name)
            row[name] = float(value) if value is not None else None
    return row


# --- reading results ---------------------------------------------------------------------


def _number(text: str | None) -> float | None:
    if text is None or not text.strip():
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def load_results(path: str | Path, *, extra_metrics: Sequence[str] = ()) -> Results:
    """Results by topic: the METRICS columns (plus `extra_metrics`), per topic. Other
    columns (ids, attempt numbers, seeds, a pandas index, ...) are ignored even when
    numeric, so they never show up as metrics. Rows the eval runner marked failed (a
    `status` other than `ok`) are skipped: their metrics are partial. If a topic has
    several remaining rows (e.g. a run and its rerun), the last one counts, so a failed
    rerun never replaces a good row. A BOM (Excel) is ignored.

    Raises:
        ValueError: The file has no topic id column, or no rows.
        csv.Error: The file is not valid CSV (e.g. a NUL byte).
    """
    wanted = set(METRICS) | {m.strip() for m in extra_metrics if m.strip()}
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = [c.strip() for c in reader.fieldnames or []]
        reader.fieldnames = fields
        id_column = next((c for c in ID_COLUMNS if c in fields), None)
        if id_column is None:
            raise ValueError(f"{path}: no topic id column (one of {list(ID_COLUMNS)})")
        results: Results = {}
        for row in reader:
            topic = (row.get(id_column) or "").strip()
            status = (row.get("status") or "").strip()
            if not topic or status not in ("", "ok"):
                continue
            results[topic] = {
                column: number
                for column, text in row.items()
                if column in wanted and (number := _number(text)) is not None
            }
    if not results:
        raise ValueError(f"{path}: no result rows (rows with status other than ok are skipped)")
    return results


# --- comparing -----------------------------------------------------------------------------


class MetricComparison(BaseModel):
    name: str
    label: str
    group: str
    better: Direction | None
    unit: str
    mean_a: float | None
    mean_b: float | None
    topics: int  # topics with a value in both versions
    winner: Literal["a", "b", "tie"] | None  # None: no direction, or not in both
    wins_a: int = 0  # topics where A is better (at display precision)
    wins_b: int = 0

    @property
    def delta(self) -> float | None:
        """mean_a - mean_b at the precision the means are shown with, so Δ and the
        winner (decided on the same rounded means) can never disagree."""
        if self.mean_a is None or self.mean_b is None:
            return None
        digits = _DECIMALS.get(self.unit, 2)
        return round(round(self.mean_a, digits) - round(self.mean_b, digits), digits)


class Comparison(BaseModel):
    label_a: str
    label_b: str
    topics: list[str]  # compared: in both files
    only_a: list[str]
    only_b: list[str]
    metrics: list[MetricComparison]
    per_topic: dict[str, dict[str, tuple[float | None, float | None]]]  # metric -> topic -> (a, b)

    def metric(self, name: str) -> MetricComparison | None:
        return next((m for m in self.metrics if m.name == name), None)


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


_DECIMALS = {"score": 2, "rubric": 2, "seconds": 1, "count": 0, "usd": 4}


def _better(x: float | None, y: float | None, meta: Metric) -> Literal["a", "b", "tie"] | None:
    """Which of A (x) and B (y) is better, at the precision the values are shown with."""
    if x is None or y is None or meta.better is None:
        return None
    digits = _DECIMALS[meta.unit]
    diff = round(x, digits) - round(y, digits)
    if abs(diff) < 10 ** -(digits + 3):
        return "tie"
    return "a" if (diff > 0) == (meta.better == "higher") else "b"


def compare(a: Results, b: Results, *, label_a: str = "A", label_b: str = "B") -> Comparison:
    """Compare two versions on the topics both ran.

    Each metric's means are taken over the topics where both versions have a value, so
    a topic one version failed doesn't skew the difference (no such topic: no means).
    A version wins a metric only if the means differ at the precision they are shown
    with; `wins_a` / `wins_b` count the topics each version wins, so a small average gap
    on a few noisy judge scores can be read for what it is.

    Raises:
        ValueError: The two files share no topic.
    """
    topics = sorted(set(a) & set(b))
    if not topics:
        raise ValueError("the two results files have no topic in common")
    present = {m for t in topics for m in (*a[t], *b[t])}
    names = [m for m in METRICS if m in present] + sorted(present - set(METRICS))

    metrics: list[MetricComparison] = []
    per_topic: dict[str, dict[str, tuple[float | None, float | None]]] = {}
    for name in names:
        meta = METRICS.get(name) or Metric(label=name, group="System", better=None, unit="score")
        pairs = {t: (a[t].get(name), b[t].get(name)) for t in topics}
        per_topic[name] = pairs
        both = [(x, y) for x, y in pairs.values() if x is not None and y is not None]
        mean_a = _mean([x for x, _ in both])
        mean_b = _mean([y for _, y in both])
        winner = _better(mean_a, mean_b, meta) if both else None
        topic_winners = [_better(x, y, meta) for x, y in both]
        metrics.append(
            MetricComparison(
                name=name, label=meta.label, group=meta.group, better=meta.better, unit=meta.unit,
                mean_a=mean_a, mean_b=mean_b, topics=len(both), winner=winner,
                wins_a=topic_winners.count("a"), wins_b=topic_winners.count("b"),
            )
        )
    return Comparison(
        label_a=label_a,
        label_b=label_b,
        topics=topics,
        only_a=sorted(set(a) - set(b)),
        only_b=sorted(set(b) - set(a)),
        metrics=metrics,
        per_topic=per_topic,
    )


# --- findings ----------------------------------------------------------------------------------


def _fmt(value: float | None, unit: str) -> str:
    if value is None:
        return "n/a"
    if unit == "count":
        return f"{value:,.0f}"
    if unit == "seconds":
        return f"{value:.1f} s"
    if unit == "usd":
        return f"${value:.4f}"
    return f"{value:.2f}"


def _signed(value: float | None, unit: str) -> str:
    if value is None:
        return "n/a"
    value = round(value, _DECIMALS.get(unit, 2))  # the sign follows what is shown
    text = _fmt(abs(value), unit)
    return ("+" if value > 0 else "-" if value < 0 else "±") + text


def _relative(a: float | None, b: float | None) -> str:
    if a is None or b is None or b == 0:
        return ""
    return f" ({(a - b) / abs(b):+.0%})"


def findings(comparison: Comparison) -> list[str]:
    """What the comparison shows, in plain sentences: a summary first, then one line per
    metric with a known direction."""
    a, b = comparison.label_a, comparison.label_b
    quality = [m for m in comparison.metrics if m.group == "Report quality" and m.winner is not None]
    counted = [m for m in quality if not METRICS.get(m.name, Metric(label="", group="System", better=None)).derived]
    system = [m for m in comparison.metrics if m.group == "System" and m.winner is not None]
    lines: list[str] = []

    if counted:
        wins_a = [m.label for m in counted if m.winner == "a"]
        wins_b = [m.label for m in counted if m.winner == "b"]
        summary = f"Report quality: {a} is better on {len(wins_a)} of {len(counted)} metrics"
        summary += f" ({', '.join(wins_a)})" if wins_a else ""
        summary += f", {b} on {len(wins_b)}" + (f" ({', '.join(wins_b)})" if wins_b else "") + "."
        lines.append(summary)
    costs = [m for m in system if m.name in ("total_tokens", "latency_s", "cost_usd", "llm_calls")]
    if costs:
        parts = [f"{m.label.lower()} {_signed(m.delta, m.unit)}{_relative(m.mean_a, m.mean_b)}" for m in costs]
        lines.append(f"Cost of {a} compared with {b}, per topic: " + "; ".join(parts) + ".")
    for m in quality + system:
        verdict = "no difference" if m.winner == "tie" else f"{a if m.winner == 'a' else b} is better"
        lines.append(
            f"{m.label}: {a} {_fmt(m.mean_a, m.unit)} vs {b} {_fmt(m.mean_b, m.unit)}"
            f" ({_signed(m.delta, m.unit)}, {m.better} is better): {verdict}"
            f" (per topic: {a} {m.wins_a}, {b} {m.wins_b} of {m.topics})."
        )
    if comparison.only_a or comparison.only_b:
        lines.append(
            f"Not compared (results for one version only): {a}: {', '.join(comparison.only_a) or 'none'};"
            f" {b}: {', '.join(comparison.only_b) or 'none'}."
        )
    return lines


# --- report ---------------------------------------------------------------------------------------


def _cell(text: str) -> str:
    """Text safe inside a Markdown table cell."""
    return text.replace("|", "\\|").replace("\n", " ")


def _mermaid_label(text: str) -> str:
    return '"' + re.sub(r'["\[\]\n]', " ", text).strip() + '"'


def _series(values: Sequence[float]) -> str:
    return "[" + ", ".join(f"{v:.3f}" for v in values) + "]"


def render_markdown(comparison: Comparison, *, title: str = "Version comparison") -> str:
    """The comparison as a Markdown report: setup, metric table, charts, per-topic table
    and findings."""
    a, b = comparison.label_a, comparison.label_b
    out = [f"# {title}", ""]
    out += [
        f"**A:** {a} · **B:** {b} · **Topics compared:** {len(comparison.topics)}",
        "",
        "Means are over the topics where both versions have the metric (column *n*);"
        " Δ is A − B; *Better* names the version that wins on metrics with a known direction.",
        "",
        "## Metrics",
        "",
        f"| Metric | Group | Better when | A: {_cell(a)} | B: {_cell(b)} | Δ (A − B) | n | Topics won (A / B) | Better |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for m in comparison.metrics:
        better = {"a": a, "b": b, "tie": "tie"}.get(m.winner or "", "–")
        wins = f"{m.wins_a} / {m.wins_b}" if m.better is not None and m.topics else "–"
        out.append(
            f"| {_cell(m.label)} | {m.group} | {m.better or '–'} | {_fmt(m.mean_a, m.unit)} | {_fmt(m.mean_b, m.unit)}"
            f" | {_signed(m.delta, m.unit)} | {m.topics} | {wins} | {_cell(better)} |"
        )

    charted = [m for n in QUALITY_SCORES if (m := comparison.metric(n)) is not None and m.topics]
    if charted:
        out += [
            "",
            "## Charts",
            "",
            f"Report quality (0-1). Bars: A ({a}); line: B ({b}).",
            "",
            "```mermaid",
            "xychart-beta",
            '    title "Report quality, mean over topics"',
            "    x-axis [" + ", ".join(_mermaid_label(m.label) for m in charted) + "]",
            '    y-axis "score" 0 --> 1',
            f"    bar {_series([m.mean_a for m in charted])}",
            f"    line {_series([m.mean_b for m in charted])}",
            "```",
        ]
    grounded = comparison.per_topic.get("groundedness") or {}
    shown = [t for t in comparison.topics if t in grounded and None not in grounded[t]]  # no gaps drawn as 0
    if shown:
        out += [
            "",
            f"Groundedness per topic. Bars: A ({a}); line: B ({b}).",
            "",
            "```mermaid",
            "xychart-beta",
            '    title "Groundedness per topic"',
            "    x-axis [" + ", ".join(_mermaid_label(t) for t in shown) + "]",
            '    y-axis "groundedness" 0 --> 1',
            f"    bar {_series([grounded[t][0] for t in shown])}",
            f"    line {_series([grounded[t][1] for t in shown])}",
            "```",
        ]

    quality = [m for m in comparison.metrics if m.group == "Report quality"]
    if quality:
        out += ["", "## Per topic", "", "Each cell is A / B.", ""]
        out.append("| Topic | " + " | ".join(_cell(m.label) for m in quality) + " |")
        out.append("|---|" + "---|" * len(quality))
        for topic in comparison.topics:
            cells = [
                f"{_fmt(comparison.per_topic[m.name][topic][0], m.unit)} / {_fmt(comparison.per_topic[m.name][topic][1], m.unit)}"
                for m in quality
            ]
            out.append(f"| {_cell(topic)} | " + " | ".join(cells) + " |")

    lines = findings(comparison) or ["No metric with a known direction has values for both versions."]
    out += ["", "## Findings", ""] + [f"- {line}" for line in lines]
    return "\n".join(out) + "\n"


# --- command line ------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.compare",
        description="Compare two system versions on the test set: table, charts and findings.",
    )
    parser.add_argument("results_a", type=Path, help="results CSV of version A (e.g. eval/results/with-verify.csv)")
    parser.add_argument("results_b", type=Path, help="results CSV of version B (e.g. eval/results/without-verify.csv)")
    parser.add_argument("--labels", nargs=2, metavar=("A", "B"), help="names to show (default: the file names)")
    parser.add_argument(
        "--extra-metrics", nargs="*", default=[], metavar="COLUMN",
        help="other numeric columns to compare as metrics (no known direction)",
    )
    parser.add_argument(
        "--out", type=Path, default=PROJECT_ROOT / "eval" / "results" / "comparison.md", help="Markdown report path"
    )
    args = parser.parse_args(argv)
    label_a, label_b = args.labels or (args.results_a.stem, args.results_b.stem)
    try:
        comparison = compare_files(
            args.results_a, args.results_b, extra_metrics=args.extra_metrics, label_a=label_a, label_b=label_b
        )
    except (OSError, ValueError, csv.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render_markdown(comparison, title=f"{label_a} vs {label_b}"), encoding="utf-8")
    for line in findings(comparison):
        print(f"- {line}")
    print(f"report: {args.out}")
    return 0


def compare_files(
    path_a: str | Path, path_b: str | Path, *, extra_metrics: Sequence[str] = (), **labels: str
) -> Comparison:
    """`compare(load_results(a), load_results(b), ...)`."""
    return compare(
        load_results(path_a, extra_metrics=extra_metrics), load_results(path_b, extra_metrics=extra_metrics), **labels
    )


__all__ = [
    "METRICS", "Comparison", "MetricComparison", "compare", "compare_files", "findings",
    "load_results", "metric_row", "render_markdown",
]

if __name__ == "__main__":
    sys.exit(main())
