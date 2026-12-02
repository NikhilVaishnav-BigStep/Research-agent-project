"""Research graph: planner -> [approve_outline] -> search -> reader -> writer -> verify
-> request_rewrites -> (writer -> verify -> request_rewrites, while rewrites are queued) -> END.

    from agents.research.graph import build_research_graph
    from agents.research.state import new_research_state

    result = run_research("EVs in India")        # traced run, tagged via core.tracing

    graph = build_research_graph()               # or build and invoke it yourself
    result = graph.invoke(new_research_state("EVs in India"))

All nodes are real: planner (T007), search (T008), reader (T009), writer (T010)
and verify (T014). Pass `nodes=` to override any node, e.g. `{"planner":
stubs.planner, "search": stubs.search, "writer": stubs.writer, "verify":
stubs.verify}` to run without an LLM or network. Compile the finished state into a
report with `agents.research.compile.report_markdown(result)` (T011).

Verify loop (T015): after verify, `request_rewrites` (agents/research/rewrite.py)
sends sections with rejected claims back to the writer, which rewrites only those
claims; verify checks only the corrected ones. Each section gets at most MAX_REWRITES
(1) rewrite round; what verify still rejects stays dropped and logged. Normally that is
one loop pass; a section whose first verify call failed can get its round on a later
pass (see agents/research/rewrite.py).

Feedback (T018, agents/research/feedback.py): a finished run takes change requests
on the same thread. START routes to `route_feedback` instead of the planner when
`feedback` has unhandled entries; the router classifies the request and finds its
target sections, and `update_sections` re-runs search -> reader -> writer -> verify
for those sections only (a subgraph on a sub-state), leaving the rest unchanged:

    submit_feedback(graph, "run-1", "Make section 3 more detailed")

The router is overridable like the main-path nodes (`nodes={"route_feedback": ...}`);
the update subgraph uses the same search/reader/writer/verify nodes as the main path.

With `outline_approval=True` (opt-in; it needs a checkpointer), the run pauses after
the planner for outline approval (T017, see agents/research/approval.py) and
resumes on the same thread_id:

    graph = build_research_graph(checkpointer=get_checkpointer(), outline_approval=True)
    start_research(graph, "EVs in India", thread_id="run-1")      # pauses
    submit_outline_decision(graph, "run-1")                        # approve and continue
"""

import uuid
from collections.abc import Callable, Mapping
from itertools import pairwise
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from agents.research.approval import approve_outline
from agents.research.feedback import (
    ROUTER_NODE,
    UPDATE_NODE,
    build_update_subgraph,
    make_update_node,
    route_feedback,
    route_start,
)
from agents.research.planner import PlannerError, planner
from agents.research.reader import reader
from agents.research.rewrite import NODE_NAME as REWRITE_GATE
from agents.research.rewrite import request_rewrites
from agents.research.search import search
from agents.research.state import ResearchState, new_research_state
from agents.research.verify import verify
from agents.research.writer import writer
from core.tracing import run_config

# Nodes take the state and may also take LangGraph's RunnableConfig (e.g. to inject an LLM).
NodeFn = Callable[..., dict[str, Any]]

APPROVAL_NODE = "approve_outline"

# Execution order of the main path (overridable nodes; approval is inserted after the planner).
NODE_ORDER: tuple[str, ...] = ("planner", "search", "reader", "writer", "verify")

DEFAULT_NODES: dict[str, NodeFn] = {
    "planner": planner,
    "search": search,
    "reader": reader,
    "writer": writer,
    "verify": verify,
    ROUTER_NODE: route_feedback,
}

# Every node `nodes=` / `retry_policies=` may name: the main path plus the feedback router.
OVERRIDABLE_NODES: tuple[str, ...] = (*NODE_ORDER, ROUTER_NODE)

# The planner retries only on PlannerError (unusable LLM output). Provider errors
# (rate limits, 5xx) are already retried with backoff by the provider SDK
# (`LLM_MAX_RETRIES`, see core/llm.py), and auth/bad-request
# errors (401/400/404) must fail fast, so the graph does not retry them again.
DEFAULT_RETRY_POLICIES: dict[str, RetryPolicy] = {
    "planner": RetryPolicy(max_attempts=3, retry_on=PlannerError),
}


def _check_node_names(arg: str, mapping: Mapping[str, Any]) -> None:
    """Reject typos: an unknown key would otherwise be silently ignored."""
    unknown = sorted(set(mapping) - set(OVERRIDABLE_NODES))
    if unknown:
        raise ValueError(f"{arg}: unknown node(s) {unknown}; expected some of {list(OVERRIDABLE_NODES)}")


def build_research_graph(
    nodes: Mapping[str, NodeFn] | None = None,
    *,
    retry_policies: Mapping[str, RetryPolicy] | None = None,
    checkpointer: Any = None,
    outline_approval: bool = False,
):
    """Compile the research graph.

    Args:
        nodes: Overrides for any of OVERRIDABLE_NODES; the rest use DEFAULT_NODES.
        retry_policies: Per-node LangGraph retry policies, merged over DEFAULT_RETRY_POLICIES.
        checkpointer: LangGraph checkpointer (persistence; required for outline approval).
        outline_approval: Pause after the planner for the user to approve or edit
            the outline. Off by default: a checkpointer alone only adds persistence.

    Raises:
        ValueError: `nodes` or `retry_policies` names a node not in OVERRIDABLE_NODES, or
            `outline_approval=True` without a checkpointer.
    """
    if outline_approval and checkpointer is None:
        raise ValueError("outline_approval needs a checkpointer to pause and resume the run")
    overrides = dict(nodes or {})
    retry_policies = dict(retry_policies or {})
    _check_node_names("nodes", overrides)
    _check_node_names("retry_policies", retry_policies)
    resolved = {**DEFAULT_NODES, **overrides}
    retry_policies = {**DEFAULT_RETRY_POLICIES, **retry_policies}

    builder = StateGraph(ResearchState)
    for name in NODE_ORDER:
        builder.add_node(name, resolved[name], retry_policy=retry_policies.get(name))
    path = list(NODE_ORDER)
    if outline_approval:
        builder.add_node(APPROVAL_NODE, approve_outline)
        path.insert(path.index("planner") + 1, APPROVAL_NODE)

    # The gate after verify routes back to the writer (verify loop) or ends the run.
    builder.add_node(REWRITE_GATE, request_rewrites, destinations=("writer", END))
    path.append(REWRITE_GATE)

    # Feedback on a finished report (T018): router -> section update -> router -> ... -> END.
    update_graph = build_update_subgraph(resolved, retry_policies)
    builder.add_node(
        ROUTER_NODE,
        resolved[ROUTER_NODE],
        retry_policy=retry_policies.get(ROUTER_NODE),
        destinations=(UPDATE_NODE, ROUTER_NODE, END),
    )
    builder.add_node(UPDATE_NODE, make_update_node(update_graph))
    builder.add_edge(UPDATE_NODE, ROUTER_NODE)

    builder.add_conditional_edges(START, route_start, {path[0]: path[0], ROUTER_NODE: ROUTER_NODE})
    for current, nxt in pairwise(path):
        builder.add_edge(current, nxt)
    return builder.compile(checkpointer=checkpointer)


def run_research(topic: str, *, thread_id: str | None = None, graph: Any = None) -> ResearchState:
    """Run the research graph for `topic`, tagged for LangSmith (module, version, topic, thread_id).

    Args:
        topic: The research topic.
        thread_id: Thread to tag (and resume, with a checkpointer). Defaults to a new UUID.
        graph: A compiled graph to run instead of `build_research_graph()`.

    Raises:
        RuntimeError: The graph paused (built with `outline_approval=True`). Drive
            such runs with `start_research` / `submit_outline_decision` instead.
    """
    state = new_research_state(topic)
    graph = graph or build_research_graph()
    config = run_config("research", topic=state["topic"], thread_id=thread_id or str(uuid.uuid4()))
    result = graph.invoke(state, config=config)
    if "__interrupt__" in result:
        # A paused run is not a finished report; don't let it pass as one.
        raise RuntimeError(
            "run paused for outline approval; use start_research/submit_outline_decision"
        )
    return result
