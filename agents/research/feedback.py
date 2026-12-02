"""Feedback router + section-level update subgraph (T018).

    from agents.research.feedback import submit_feedback

    graph = build_research_graph(checkpointer=get_checkpointer())
    ...                                          # a finished run on thread "run-1"
    state = submit_feedback(graph, "run-1", "Make section 3 more detailed")
    state["changes"][-1]                         # ChangeRequest: type, targets, outcome

Brief, human-in-the-loop: after the report is generated the user can ask for changes
("Add a subtopic on government policy.", "Make section 3 more detailed.", "Replace
the weak sources in section 2."), and the agent must update only the affected
section(s), not regenerate the whole report.

Flow, on the research graph itself (same thread, same state):

    START -> route_feedback -> update_sections -> route_feedback -> ... -> END
             (when `feedback` holds entries not yet in `changes`; else START -> planner)

1. **Router** (`route_feedback`): takes the oldest unhandled `Feedback` and asks the
   LLM (`core.llm.get_llm(temperature=0)`, prompt `prompts/feedback_router.md`) to
   classify it (`add_subtopic`, `expand_section`, `replace_sources` or `unsupported`)
   and find its target sections by number in report order. `Feedback.section_id`, when
   set, fixes the target. The result is a `ChangeRequest`; an `unsupported` request, or
   one that can't be classified (malformed answer, unknown section), is recorded in
   `changes` with that status and changes nothing.
2. **Update** (`update_sections`): runs the section-level update subgraph (search ->
   reader -> writer -> verify -> verify loop, the same node functions as the main
   graph) on a sub-state that holds *only* the target sections, prepared for the flow
   (see below), plus the report's sources (so new sources continue the
   `S<n>` numbering and known URLs keep their IDs). Other sections are not in the
   sub-state, so nothing can re-search, rewrite or re-verify them. The results are
   merged back for the targets only; a target that doesn't come back `VERIFIED` with
   claims, or comes back unchanged, keeps its previous version (logged, listed in `ChangeRequest.kept`).
   `version` goes up by one per change request that updated a section.

Each change type has its own flow (T019, agents/research/change_flows.py):
add_subtopic and expand_section keep a target's verified paragraphs and add new ones
(new queries, new sources, only the new paragraphs verified); replace_sources redoes
the target without its weak sources. `change_flows.prepare_change` builds the sub-state
for the flow, and search, writer and verify read the change from `pending_change`.

Failures: provider errors propagate (the run fails and can be resumed; the feedback
stays unhandled, or the update re-runs from `pending_change`). Bugs always propagate.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from itertools import pairwise
from typing import Any, Literal

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, RetryPolicy
from pydantic import BaseModel, Field, ValidationError

from agents.research import change_flows
from agents.research.approval import thread_config
from agents.research.prompting import escape_text, one_line
from agents.research.rewrite import NODE_NAME as REWRITE_GATE
from agents.research.rewrite import request_rewrites
from agents.research.state import (
    ChangeRequest,
    ErrorRecord,
    Feedback,
    Outline,
    OutlineSection,
    ResearchState,
    new_research_state,
)
from core.config import PROJECT_ROOT
from core.models import Section, SectionStatus

logger = logging.getLogger(__name__)

ROUTER_NODE = "route_feedback"
UPDATE_NODE = "update_sections"
PROMPT_PATH = PROJECT_ROOT / "prompts" / "feedback_router.md"
# The main-graph nodes the update subgraph re-runs, in order.
UPDATE_STEPS: tuple[str, ...] = ("search", "reader", "writer", "verify")

NodeFn = Callable[..., Any]


class ChangeClassification(BaseModel):
    """What the router LLM fills in for one change request."""

    change_type: Literal["add_subtopic", "expand_section", "replace_sources", "unsupported"]
    section_numbers: list[int] = Field(
        default_factory=list, description="Numbers of the targeted sections, as given (1-based)."
    )
    subtopic: str = Field(default="", description="For add_subtopic: the subtopic to add, as a short phrase.")
    reason: str = Field(default="", description="One sentence explaining the decision.")


class FeedbackError(Exception):
    """The router LLM did not return a usable classification."""


# --- router -------------------------------------------------------------------------


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def pending_feedback(state: ResearchState) -> Feedback | None:
    """The oldest `Feedback` entry without a `ChangeRequest` yet, or None."""
    feedback = state.get("feedback") or []
    handled = len(state.get("changes") or [])
    return feedback[handled] if handled < len(feedback) else None


def route_start(state: ResearchState) -> str:
    """Where a run starts: the feedback router if a planned report has feedback to handle,
    else the planner. A new run (`new_research_state` input, so no outline) always plans,
    even on a thread that still holds unhandled feedback from an earlier report."""
    if state.get("outline") is None:
        return "planner"
    if state.get("pending_change") is not None or pending_feedback(state) is not None:
        return ROUTER_NODE
    return "planner"


def report_sections(state: ResearchState) -> list[OutlineSection]:
    """The outline entries of the report's sections, in report (outline) order."""
    outline = state.get("outline")
    sections = state.get("sections") or {}
    return [entry for entry in (outline.sections if outline else []) if entry.id in sections]


def build_prompt(instruction: str, sections: Sequence[OutlineSection]) -> str:
    """User message: the request and the numbered sections, tagged and escaped."""
    blocks = []
    for number, entry in enumerate(sections, start=1):
        subtopics = "; ".join(one_line(s) for s in entry.subtopics) or "(none)"
        blocks.append(
            f'<section number="{number}">\n'
            f"title: {escape_text(one_line(entry.title))}\n"
            f"description: {escape_text(one_line(entry.description)) or '(none)'}\n"
            f"subtopics: {escape_text(subtopics)}\n</section>"
        )
    return (
        f"<request>{escape_text(one_line(instruction))}</request>\n\n"
        f"<sections>\n" + "\n".join(blocks) + "\n</sections>"
    )


def _classify(llm: BaseChatModel, instruction: str, sections: Sequence[OutlineSection]) -> ChangeClassification:
    messages = [SystemMessage(load_system_prompt()), HumanMessage(build_prompt(instruction, sections))]
    try:
        result = llm.with_structured_output(ChangeClassification).invoke(messages)
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise FeedbackError("LLM returned no structured classification")
        if not isinstance(result, ChangeClassification):
            result = ChangeClassification.model_validate(result)
        return result
    except (ValidationError, OutputParserException) as exc:
        raise FeedbackError(f"LLM returned a malformed classification: {exc}") from exc


def classify_feedback(
    llm: BaseChatModel | None, state: ResearchState, feedback: Feedback
) -> ChangeRequest:
    """Classify one change request and resolve its target section IDs.

    Returns a `pending` ChangeRequest to apply, or a final one (`unsupported` /
    `failed`) that changes nothing. Provider errors propagate.
    """
    sections = report_sections(state)
    request = ChangeRequest(instruction=feedback.instruction)
    if not sections:
        return request.model_copy(update={"status": "failed", "reason": "the report has no sections"})

    if llm is None:
        from core.llm import get_llm  # here so importing this module needs no API key

        llm = get_llm(temperature=0)
    try:
        decision = _classify(llm, feedback.instruction, sections)
    except FeedbackError as exc:
        return request.model_copy(update={"status": "failed", "reason": str(exc)})

    reason = one_line(decision.reason)
    if decision.change_type == "unsupported":
        return request.model_copy(update={"status": "unsupported", "reason": reason or "not a supported change"})

    ids = [entry.id for entry in sections]
    if feedback.section_id is not None:
        if feedback.section_id not in ids:
            why = f"unknown section {feedback.section_id!r}"
            return request.model_copy(update={"change_type": decision.change_type, "status": "failed", "reason": why})
        targets = [feedback.section_id]
    else:
        unknown = sorted({n for n in decision.section_numbers if not 1 <= n <= len(ids)})
        if unknown:
            why = f"LLM named unknown section number(s) {unknown}"
            return request.model_copy(update={"change_type": decision.change_type, "status": "failed", "reason": why})
        targets = list(dict.fromkeys(ids[n - 1] for n in decision.section_numbers))
    if not targets:
        why = "no target section found"
        return request.model_copy(update={"change_type": decision.change_type, "status": "failed", "reason": why})

    subtopic = one_line(decision.subtopic) if decision.change_type == "add_subtopic" else ""
    if decision.change_type == "add_subtopic" and not subtopic:
        why = "no subtopic given"
        return request.model_copy(update={"change_type": decision.change_type, "status": "failed", "reason": why})
    return request.model_copy(
        update={"change_type": decision.change_type, "section_ids": targets, "subtopic": subtopic, "reason": reason}
    )


def make_feedback_router(llm: BaseChatModel | None = None):
    """The router node: classify the next change request and route to the update, or end.

    The default LLM is `get_llm(temperature=0)`, created only when there is feedback.
    """

    def route_feedback(state: ResearchState) -> Command:
        if state.get("pending_change") is not None:
            return Command(goto=UPDATE_NODE)  # resuming an update that did not finish
        feedback = pending_feedback(state)
        if feedback is None:
            return Command(goto=END)
        change = classify_feedback(llm, state, feedback)
        if change.status == "pending":
            return Command(update={"pending_change": change}, goto=UPDATE_NODE)
        message = f"change request not applied ({change.status}): {change.reason}"
        log = ErrorRecord(node=ROUTER_NODE, message=message)
        return Command(update={"changes": [change], "errors": [log]}, goto=ROUTER_NODE)

    return route_feedback


route_feedback = make_feedback_router()


# --- section-level update subgraph ----------------------------------------------------------


def build_update_subgraph(
    nodes: Mapping[str, NodeFn], retry_policies: Mapping[str, RetryPolicy] | None = None
):
    """search -> reader -> writer -> verify -> verify loop, for the sections in its state.

    `nodes` must hold the UPDATE_STEPS node functions (the main graph passes its own,
    overrides included). Compiled without a checkpointer: it runs inside one node of
    the main graph, whose checkpoint covers it.
    """
    retry_policies = retry_policies or {}
    builder = StateGraph(ResearchState)
    for name in UPDATE_STEPS:
        builder.add_node(name, nodes[name], retry_policy=retry_policies.get(name))
    builder.add_node(REWRITE_GATE, request_rewrites, destinations=("writer", END))
    path = [*UPDATE_STEPS, REWRITE_GATE]
    builder.add_edge(START, path[0])
    for current, nxt in pairwise(path):
        builder.add_edge(current, nxt)
    return builder.compile(checkpointer=False, name="section_update")


def _written(section: Section | None) -> bool:
    return section is not None and section.status == SectionStatus.VERIFIED and bool(section.claims)


def make_update_node(subgraph: Any):
    """The node that applies `pending_change` with the update subgraph and merges the result."""

    def update_sections(state: ResearchState, config: RunnableConfig) -> dict[str, Any]:
        change = state.get("pending_change")
        if change is None:
            return {}
        outline = state.get("outline")
        known = {entry.id for entry in outline.sections} if outline else set()
        targets = [sid for sid in change.section_ids if sid in known and sid in state["sections"]]

        prepared, sub, notes = change_flows.prepare_change(state, change, targets) if targets else (change, None, [])
        result = subgraph.invoke(sub, config) if sub is not None else None
        errors = [ErrorRecord(node=UPDATE_NODE, message=note) for note in notes]
        errors += list(result["errors"]) if result else []
        update: dict[str, Any] = {"pending_change": None}
        updated: list[str] = []
        kept = [sid for sid in change.section_ids if sid not in targets]  # vanished since routing
        append = change.change_type in change_flows.APPEND_TYPES

        if result is not None:
            before = state.get("sources") or {}
            new_sources = {sid: s for sid, s in result["sources"].items() if before.get(sid) != s}
            if new_sources:
                update["sources"] = new_sources
            sections, found, verdicts, rewrites = {}, {}, {}, {}
            old_verdicts = state.get("verification") or {}
            for sid in targets:
                section = result["sections"].get(sid)
                if not _written(section) or section == state["sections"][sid]:
                    kept.append(sid)
                    message = f"[{sid}] the change gave no new verified text; kept the previous version"
                    errors.append(ErrorRecord(node=UPDATE_NODE, message=message))
                    continue
                updated.append(sid)
                sections[sid] = section
                # None deletes the old entry (merge_by_id): the section starts afresh.
                found[sid] = result["section_sources"].get(sid)
                verdict = result["verification"].get(sid)
                if append and verdict is not None and sid in old_verdicts:
                    # The kept claims' verdicts stay; the new paragraphs' follow as later
                    # rounds (T019), so `attempt` keeps ordering the history.
                    old = old_verdicts[sid].claims
                    offset = max((c.attempt for c in old), default=-1) + 1
                    new = [c.model_copy(update={"attempt": c.attempt + offset}) for c in verdict.claims]
                    verdict = verdict.model_copy(update={"claims": [*old, *new]})
                verdicts[sid] = verdict
                rewrites[sid] = result["rewrites"].get(sid)
            if sections:
                update.update(sections=sections, section_sources=found, verification=verdicts, rewrites=rewrites)
                update["version"] = 1  # one report version per applied change request
                outline = change_flows.updated_outline(state, change, updated)
                if outline is not None:
                    update["outline"] = outline

        status = "applied" if updated and not kept else "partial" if updated else "failed"
        record = prepared.model_copy(update={"status": status, "updated": updated, "kept": kept, "base_claims": {}})
        update["changes"] = [record]
        if errors:
            update["errors"] = errors
        logger.info("Change request %s: updated %s, kept %s", change.change_type, updated, kept)
        return update

    return update_sections


# --- driving it ----------------------------------------------------------------------------------


def submit_feedback(
    graph,
    thread_id: str,
    instruction: str,
    *,
    section_id: str | None = None,
    config: RunnableConfig | None = None,
) -> ResearchState:
    """Apply one change request to the finished run on `thread_id` and return the new state.

    `config` (e.g. `core.tracing.run_config(...)`) is kept, so the run is traced.

    Raises:
        ValueError: Unknown thread, or an empty instruction.
        RuntimeError: The run on the thread has not finished (paused or still running).
    """
    feedback = Feedback(instruction=instruction.strip(), section_id=section_id)
    target = thread_config(thread_id, config)
    snapshot = graph.get_state(target)
    if not snapshot.values:
        raise ValueError(f"no research run on thread {thread_id!r}")
    if snapshot.next:
        raise RuntimeError(f"the run on thread {thread_id!r} has not finished; feedback applies to a finished report")
    return graph.invoke({"feedback": [feedback]}, target)


def latest_change(state: ResearchState) -> ChangeRequest | None:
    """The most recent handled change request, or None."""
    changes = state.get("changes") or []
    return changes[-1] if changes else None
