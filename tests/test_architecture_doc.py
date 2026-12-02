"""docs/ARCHITECTURE.md stays true to the code (T025: "diagrams match code")."""

import re
import typing

import pytest

from agents import diagrams
from agents.analysis.state import AnalysisState
from agents.research.state import ResearchState
from core.config import PROJECT_ROOT

DOC = diagrams.DOC_PATH.read_text(encoding="utf-8")
# Repo paths the doc mentions: agents/research/feedback.py, prompts/extend.md, ...
PATH = re.compile(r"\b(?:agents|core|kb|eval|api|ui|tools|prompts|tests)/[\w/.-]*\w\.(?:py|md|json)\b")


def section(title_start: str) -> str:
    """The doc's text from the heading starting with `title_start` to the next same-level heading."""
    match = re.search(rf"^(#+) {re.escape(title_start)}.*$", DOC, re.MULTILINE)
    assert match, f"no heading starting with {title_start!r}"
    level = len(match.group(1))
    rest = DOC[match.end():]
    end = re.search(rf"^#{{1,{level}}} ", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def table_fields(text: str) -> set[str]:
    """Backticked names in the first column of the markdown table(s) in `text`."""
    rows = [line for line in text.splitlines() if line.startswith("| `")]
    return {name for row in rows for name in re.findall(r"`(\w+)`", row.split("|")[1])}


def test_every_graph_diagram_matches_the_compiled_graph():
    """Done when: diagrams match code. Fix with `uv run python -m agents.diagrams --write`."""
    assert diagrams.stale(DOC) == []


@pytest.mark.parametrize("name", list(diagrams.DIAGRAMS))
def test_a_changed_graph_is_detected_and_refreshed(name):
    """Drop the first edge of one diagram (whatever the graph looks like now)."""
    block = diagrams.embedded(DOC, name)
    edge = re.search(r"^\s*\w+ -(?:->|\.->) \w+;\n", block, re.MULTILINE)
    assert edge, f"no edge in the {name} diagram"
    doc = DOC.replace(block, block.replace(edge.group(0), "", 1), 1)
    assert diagrams.stale(doc) == [name]
    assert diagrams.stale(diagrams.refresh(doc)) == []


def test_styling_changes_alone_are_not_drift():
    """A LangGraph upgrade that restyles the output is not a graph change."""
    doc = DOC
    for name in diagrams.DIAGRAMS:
        block = diagrams.embedded(DOC, name)
        restyled = re.sub(r"^\s*classDef .*\n?", "", block, flags=re.MULTILINE).replace("curve: linear", "curve: basis")
        doc = doc.replace(block, restyled, 1)
    assert diagrams.stale(doc) == []


def test_shape_reads_nodes_and_edges():
    nodes, edges = diagrams.shape(
        "graph TD;\n\t__start__([<p>__start__</p>]):::first\n\ta(a)\n\tb(b)\n\t__start__ --> a;\n\ta -.-> b;\n"
        "\tclassDef default fill:#f2f0ff\n"
    )
    assert nodes == {"__start__", "a", "b"}
    assert edges == {("__start__", "a", False), ("a", "b", True)}


def test_doc_covers_all_four_modules():
    """Done when: the doc covers all 4 modules."""
    for module in ("Module 1: Research", "Module 2: Analysis", "Module 3: Knowledge base", "Module 4: Evaluation"):
        assert section(module).strip()
    for part in ("Research state", "Key decisions and trade-offs", "Section-level updates"):
        assert section(part).strip()


def test_research_state_table_lists_every_field():
    assert table_fields(section("Research state")) == set(typing.get_type_hints(ResearchState))


def test_analysis_state_table_lists_every_field():
    rows = [line.split("|")[1] for line in section("State").splitlines() if line.startswith("| `")]
    named = {name for row in rows for name in re.findall(r"`(\w+)`", row)}
    assert set(typing.get_type_hints(AnalysisState)) <= named


def test_node_table_names_every_research_graph_node():
    nodes, _ = diagrams.shape(diagrams.research_graph())
    nodes = {n for n in nodes if not n.startswith("__")}  # without __start__ / __end__
    assert nodes and nodes == table_fields(section("Research graph"))


@pytest.mark.parametrize("path", sorted(set(PATH.findall(DOC))))
def test_every_mentioned_path_exists(path):
    assert (PROJECT_ROOT / path).exists(), f"docs/ARCHITECTURE.md mentions {path}, which does not exist"


def test_check_command_reports_up_to_date(capsys):
    assert diagrams.main(["--check"]) == 0
    assert "diagrams match the code" in capsys.readouterr().out
