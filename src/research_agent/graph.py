"""Research graph assembly.

Currently: START -> planner -> END. Search / read / write / verify nodes and
the outline-approval interrupt are added by later tickets.
"""

from __future__ import annotations

from langchain_core.language_models import BaseChatModel
from langgraph.cache.base import BaseCache
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy, default_retry_on

from research_agent.cache import get_cache, planner_cache_ttl
from research_agent.llm import get_chat_model, get_model_id
from research_agent.nodes.planner import PlannerError, make_planner_node
from research_agent.state import ResearchState


def _retry_planner(exc: Exception) -> bool:
    # LangGraph's default never retries RuntimeError/ValueError subclasses,
    # but a malformed outline is worth another LLM attempt.
    return isinstance(exc, PlannerError) or default_retry_on(exc)


PLANNER_RETRY_POLICY = RetryPolicy(max_attempts=3, retry_on=_retry_planner)


def build_research_graph(
    llm: BaseChatModel | None = None,
    *,
    model_id: str | None = None,
    cache: BaseCache | None = None,
    use_cache: bool = True,
    retry_policy: RetryPolicy = PLANNER_RETRY_POLICY,
    checkpointer=None,
):
    """Compile the research graph.

    Without ``llm`` the model comes from ``RESEARCH_LLM_MODEL``. When passing
    ``llm`` you must pass its ``model_id`` too: it is part of the cache key,
    and guessing it from the object can make different models share entries.
    """
    if llm is None:
        model_id = model_id or get_model_id()
        llm = get_chat_model(model_id)
    elif not model_id:
        raise ValueError("model_id is required when llm is given (it is part of the cache key)")

    if use_cache and cache is None:
        cache = get_cache()

    builder = StateGraph(ResearchState)
    builder.add_node(
        "planner",
        make_planner_node(
            llm,
            model_id=model_id,
            cache=cache if use_cache else None,
            cache_ttl=planner_cache_ttl(),
        ),
        retry_policy=retry_policy,
    )
    builder.add_edge(START, "planner")
    builder.add_edge("planner", END)

    return builder.compile(checkpointer=checkpointer)
