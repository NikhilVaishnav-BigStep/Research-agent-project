"""Analysis graph (Module 2): finished report -> sentiment -> source sentiment -> recommendations.

    from agents.research.compile import compile_report
    from agents.analysis.graph import run_analysis

    result = run_analysis(compile_report(research_state))   # traced as module "analysis"
    result["section_sentiments"], result["overall_sentiment"], result["source_sentiments"]
    result["recommendations"]

Why a separate graph (the brief asks to justify this; the full reasoning, with trade-offs
and rejected alternatives, is in docs/ARCHITECTURE.md, "Module 2"):

* **Different input and lifecycle.** Research works on a topic and pauses for the user
  (outline approval, section edits); analysis starts only from a *finished* report and
  runs straight through. Folding it into the research graph would re-run it on every
  section edit, or need extra routing to skip it while the report is still changing.
* **Own, small state.** `AnalysisState` holds the `Report` and the analysis results.
  The research state's working data (outline, search queries, verification verdicts)
  is not needed and stays out, so the two states can change independently.
* **Re-runnable on demand.** The user can ask for analysis again after editing a
  section, or analyse a saved report, without touching the research run. One
  `compile_report(state)` call connects the two.
* **Separate traces.** Runs are tagged `module:analysis` in LangSmith, so their cost
  and quality can be evaluated apart from research runs.

Each `run_analysis` / `new_analysis_state` input resets the previous results on the
thread. The recommendations node's output is checked against the report
(`Recommendations.check_sections`): an item citing an unknown section fails the run.

Nodes run in NODE_ORDER: sentiment (T027, agents/analysis/sentiment.py, LLM), source
sentiment (T028, agents/analysis/source_sentiment.py, local Hugging Face model) and
recommendations (T029, agents/analysis/recommendations.py, LLM). Pass `nodes=` to
override any node, e.g. `{"sentiment": stubs.sentiment, "source_sentiment":
stubs.source_sentiment, "recommendations": stubs.recommendations}` to run without an
LLM or model.
"""

import inspect
import uuid
from collections.abc import Callable, Mapping
from itertools import pairwise
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from agents.analysis.recommendations import recommendations
from agents.analysis.sentiment import sentiment
from agents.analysis.source_sentiment import source_sentiment
from agents.analysis.state import AnalysisState, Recommendations, new_analysis_state
from core.models import Report
from core.tracing import run_config

# Nodes take the state and may also take LangGraph's RunnableConfig.
NodeFn = Callable[..., dict[str, Any]]

NODE_ORDER: tuple[str, ...] = ("sentiment", "source_sentiment", "recommendations")

DEFAULT_NODES: dict[str, NodeFn] = {
    "sentiment": sentiment,
    "source_sentiment": source_sentiment,
    "recommendations": recommendations,
}


def _traceable(node: NodeFn) -> NodeFn:
    """Wrap the recommendations node so its items must cite sections of the report."""
    takes_config = "config" in inspect.signature(node).parameters

    def recommendations(state: AnalysisState, config: RunnableConfig) -> dict[str, Any]:
        update = node(state, config=config) if takes_config else node(state)
        recs = (update or {}).get("recommendations")
        if recs is not None:
            Recommendations.model_validate(recs).check_sections(state["report"])
        return update

    return recommendations


def build_analysis_graph(nodes: Mapping[str, NodeFn] | None = None, *, checkpointer: Any = None):
    """Compile the analysis graph.

    Args:
        nodes: Overrides for any of NODE_ORDER; the rest use DEFAULT_NODES.
        checkpointer: LangGraph checkpointer, built with
            `agents.analysis.state.checkpoint_serde()`.

    Raises:
        ValueError: `nodes` names a node not in NODE_ORDER.
    """
    overrides = dict(nodes or {})
    unknown = sorted(set(overrides) - set(NODE_ORDER))
    if unknown:
        raise ValueError(f"nodes: unknown node(s) {unknown}; expected some of {list(NODE_ORDER)}")
    resolved = {**DEFAULT_NODES, **overrides}

    builder = StateGraph(AnalysisState)
    resolved["recommendations"] = _traceable(resolved["recommendations"])
    for name in NODE_ORDER:
        builder.add_node(name, resolved[name])
    builder.add_edge(START, NODE_ORDER[0])
    for current, nxt in pairwise(NODE_ORDER):
        builder.add_edge(current, nxt)
    builder.add_edge(NODE_ORDER[-1], END)
    return builder.compile(checkpointer=checkpointer)


def run_analysis(report: Report, *, thread_id: str | None = None, graph: Any = None) -> AnalysisState:
    """Analyse a finished report, tagged for LangSmith (module "analysis", topic, thread_id).

    Args:
        report: The finished report, e.g. `compile_report(research_state)`.
        thread_id: Thread to tag (and resume, with a checkpointer). Defaults to a new UUID.
        graph: A compiled graph to run instead of `build_analysis_graph()`.

    Raises:
        ValueError: The report has nothing to analyse (see `new_analysis_state`).
    """
    state = new_analysis_state(report)
    graph = graph or build_analysis_graph()
    config = run_config("analysis", topic=report.topic, thread_id=thread_id or str(uuid.uuid4()))
    return graph.invoke(state, config=config)
