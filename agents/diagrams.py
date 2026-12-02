"""Mermaid diagrams of the agent graphs, generated from the code (T025).

    uv run python -m agents.diagrams           # print every diagram
    uv run python -m agents.diagrams --check   # exit 1 if docs/ARCHITECTURE.md is out of date
    uv run python -m agents.diagrams --write   # refresh the diagrams in docs/ARCHITECTURE.md

docs/ARCHITECTURE.md embeds each diagram between markers:

    <!-- diagram:research -->
    ```mermaid
    ...output of LangGraph's draw_mermaid()...
    ```
    <!-- /diagram:research -->

`tests/test_architecture_doc.py` fails when a block no longer matches the compiled
graph, so a change to a graph (a node, an edge, a route) has to update the doc too.
Blocks are compared by their graph (`shape`: nodes and edges), not their text, so a
LangGraph upgrade that only changes the styling or front matter doesn't fail the check;
`--write` still refreshes the text. Building the graphs makes no LLM or network call.
"""

import re
import sys
from collections.abc import Callable

from core.config import PROJECT_ROOT

DOC_PATH = PROJECT_ROOT / "docs" / "ARCHITECTURE.md"

# A node line: `planner(planner)` or `__start__([<p>__start__</p>]):::first`.
_NODE = re.compile(r"^\s*(\w+)[(\[]", re.MULTILINE)
# An edge line: `planner --> search;` (fixed) or `verify -.-> writer;` (conditional),
# possibly with a label: `a -. label .-> b;`.
_EDGE = re.compile(r"^\s*(\w+)\s+(-->|-\.->|-\.\s.*?\s\.->|--\s.*?\s-->)\s+(\w+);?\s*$", re.MULTILINE)


def shape(mermaid: str) -> tuple[frozenset[str], frozenset[tuple[str, str, bool]]]:
    """The graph a Mermaid flowchart draws: node names, and edges as (source, target,
    conditional). Styling, ordering and front matter are ignored."""
    edges = frozenset((a, b, "." in arrow) for a, arrow, b in _EDGE.findall(mermaid))
    nodes = frozenset(n for n in _NODE.findall(mermaid) if n not in {"graph", "classDef", "config", "flowchart"})
    return nodes, edges


def research_graph() -> str:
    """The research graph as the API runs it: outline approval on, with a checkpointer."""
    from langgraph.checkpoint.memory import InMemorySaver

    from agents.research.graph import build_research_graph

    graph = build_research_graph(checkpointer=InMemorySaver(), outline_approval=True)
    return graph.get_graph().draw_mermaid()


def section_update_subgraph() -> str:
    """The section-level update subgraph that feedback runs on the target sections (T018)."""
    from agents.research.feedback import build_update_subgraph
    from agents.research.graph import DEFAULT_NODES

    return build_update_subgraph(DEFAULT_NODES).get_graph().draw_mermaid()


def analysis_graph() -> str:
    """The analysis graph (Module 2)."""
    from agents.analysis.graph import build_analysis_graph

    return build_analysis_graph().get_graph().draw_mermaid()


DIAGRAMS: dict[str, Callable[[], str]] = {
    "research": research_graph,
    "section-update": section_update_subgraph,
    "analysis": analysis_graph,
}


def _block_re(name: str) -> re.Pattern[str]:
    """A diagram block; the body may be empty (a new block waiting for --write)."""
    return re.compile(
        rf"(<!-- diagram:{re.escape(name)} -->\n```mermaid\n)(.*?)\n?(```\n<!-- /diagram:{re.escape(name)} -->)",
        re.DOTALL,
    )


def embedded(doc: str, name: str) -> str | None:
    """The diagram `name` as embedded in `doc`, or None if it has no block."""
    match = _block_re(name).search(doc)
    return match.group(2) if match else None


def stale(doc: str) -> list[str]:
    """Names of the diagrams that are missing from `doc` or differ from the code."""
    out_of_date = []
    for name, build in DIAGRAMS.items():
        block = embedded(doc, name)
        if block is None or shape(block) != shape(build()):
            out_of_date.append(name)
    return out_of_date


def refresh(doc: str) -> str:
    """`doc` with every existing diagram block replaced by the current one."""
    for name, build in DIAGRAMS.items():
        diagram = build().strip()
        doc = _block_re(name).sub(lambda m: m.group(1) + diagram + "\n" + m.group(3), doc)
    return doc


def main(argv: list[str]) -> int:
    path = DOC_PATH
    if "--write" in argv:
        path.write_text(refresh(path.read_text(encoding="utf-8")), encoding="utf-8")
        missing = stale(path.read_text(encoding="utf-8"))
        if missing:
            print(f"no block for: {', '.join(missing)} (add the markers first)")
            return 1
        print(f"updated {path}")
        return 0
    if "--check" in argv:
        out_of_date = stale(path.read_text(encoding="utf-8"))
        if out_of_date:
            print(f"out of date in {path}: {', '.join(out_of_date)}; run with --write")
            return 1
        print("diagrams match the code")
        return 0
    for name, build in DIAGRAMS.items():
        print(f"<!-- diagram:{name} -->\n```mermaid\n{build().strip()}\n```\n<!-- /diagram:{name} -->\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
