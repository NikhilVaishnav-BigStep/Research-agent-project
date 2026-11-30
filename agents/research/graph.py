"""Research graph skeleton: planner -> search -> reader -> writer -> verify.

    from agents.research.graph import build_research_graph
    from agents.research.state import new_research_state

    graph = build_research_graph()
    result = graph.invoke(new_research_state("EVs in India"))

Every node defaults to a stub from agents/research/stubs.py. Pass `nodes=` to use
real implementations (`{"planner": my_planner}`); later tickets change the defaults.
"""

from collections.abc import Callable, Mapping
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from agents.research import stubs
from agents.research.state import ResearchState

NodeFn = Callable[[ResearchState], dict[str, Any]]

# Execution order of the main path.
NODE_ORDER: tuple[str, ...] = ("planner", "search", "reader", "writer", "verify")

DEFAULT_NODES: dict[str, NodeFn] = {
    "planner": stubs.planner,
    "search": stubs.search,
    "reader": stubs.reader,
    "writer": stubs.writer,
    "verify": stubs.verify,
}


def build_research_graph(
    nodes: Mapping[str, NodeFn] | None = None,
    *,
    retry_policies: Mapping[str, RetryPolicy] | None = None,
    checkpointer: Any = None,
):
    """Compile the research graph.

    Args:
        nodes: Overrides for any of NODE_ORDER; the rest use DEFAULT_NODES.
        retry_policies: Optional per-node LangGraph retry policies.
        checkpointer: LangGraph checkpointer (needed later for interrupts / HITL).
    """
    overrides = dict(nodes or {})
    unknown = set(overrides) - set(NODE_ORDER)
    if unknown:
        raise ValueError(f"unknown node(s) {sorted(unknown)}; expected some of {list(NODE_ORDER)}")
    resolved = {**DEFAULT_NODES, **overrides}
    retry_policies = retry_policies or {}

    builder = StateGraph(ResearchState)
    for name in NODE_ORDER:
        builder.add_node(name, resolved[name], retry_policy=retry_policies.get(name))
    builder.add_edge(START, NODE_ORDER[0])
    for current, nxt in zip(NODE_ORDER, NODE_ORDER[1:]):
        builder.add_edge(current, nxt)
    builder.add_edge(NODE_ORDER[-1], END)
    return builder.compile(checkpointer=checkpointer)
