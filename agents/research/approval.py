"""Human-in-the-loop outline approval (runs right after the planner).

The `approve_outline` node pauses the run with LangGraph's `interrupt()` and
shows the planned outline. The run resumes on the same `thread_id` with one of:

* `{"decision": "approve"}`: continue with the outline as planned.
* `{"decision": "edit", "sections": [...]}`: continue with an edited outline.
  Sections can be added, removed, renamed or reordered; each item is an
  `OutlineSection` (title, description, subtopics, optional id). The edited
  outline replaces the planned one for the rest of the run.

An invalid decision does not fail the run: the node pauses again with the same
outline and an `error` message.

The resume value always carries a `decision`. Never resume with `{}`: LangGraph
reads a dict whose keys all look like interrupt IDs (vacuously true for `{}`) as
an ID -> value map, so `{}` resumes nothing and the run stays paused.

    result = start_research(graph, "EVs in India", thread_id="run-1")
    result["__interrupt__"][0].value      # {"type": "outline_approval", "outline": {...}}
    submit_outline_decision(graph, "run-1")                    # approve
    submit_outline_decision(graph, "run-1", sections=[...])    # or edit
"""

from collections.abc import Sequence
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command, Overwrite, interrupt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agents.research.state import Outline, OutlineSection, ResearchState, new_research_state

INTERRUPT_TYPE = "outline_approval"


class OutlineDecision(BaseModel):
    """What the user sends back to resume the run."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "edit"]
    sections: list[OutlineSection] | None = Field(
        default=None,
        description="The edited outline; required for 'edit', not allowed for 'approve'.",
    )

    @model_validator(mode="after")
    def _check_sections(self) -> "OutlineDecision":
        if self.decision == "edit" and not self.sections:
            raise ValueError("an edited outline needs at least one section")
        if self.decision == "approve" and self.sections is not None:
            raise ValueError(
                "'approve' takes no sections; use decision 'edit' to change the outline"
            )
        return self


def _decide(outline: Outline, raw: Any) -> Outline | None:
    """Return the edited outline, or None when the planned one is approved.

    Raises ValueError (incl. pydantic ValidationError) for an invalid decision.
    """
    decision = OutlineDecision.model_validate(raw)
    if decision.decision == "approve":
        return None
    return Outline(topic=outline.topic, sections=decision.sections)


def approve_outline(state: ResearchState) -> dict[str, Any]:
    outline = state["outline"]
    if outline is None:
        raise ValueError("approve_outline needs an outline; the planner must run first")

    request: dict[str, Any] = {
        "type": INTERRUPT_TYPE,
        "topic": state["topic"],
        "outline": outline.model_dump(mode="json"),
    }
    while True:
        raw = interrupt(request)
        try:
            edited = _decide(outline, raw)
            break
        except (ValidationError, ValueError) as exc:
            # Ask again with the reason; the run stays paused instead of failing.
            request = {**request, "error": str(exc)}

    if edited is None:
        return {}
    # Editing the outline is still planning (see state.py): replace the sections so
    # removed or renamed ones don't survive. No section has content yet.
    return {
        "outline": edited,
        "sections": Overwrite(edited.to_sections()),
        "section_sources": Overwrite({}),
        "verification": Overwrite({}),
        "rewrites": Overwrite({}),
        "feedback": Overwrite([]),
        "changes": Overwrite([]),
        "pending_change": None,
    }


def thread_config(thread_id: str, config: RunnableConfig | None = None) -> RunnableConfig:
    """Config that targets `thread_id`; `config` (e.g. `core.tracing.run_config(...)`) is kept,
    so tags and metadata still reach LangSmith."""
    config = dict(config or {})
    config["configurable"] = {**config.get("configurable", {}), "thread_id": thread_id}
    return config


def start_research(
    graph, topic: str, thread_id: str, *, config: RunnableConfig | None = None
) -> dict[str, Any]:
    """Start a run; it pauses at outline approval (see `result["__interrupt__"]`)."""
    return graph.invoke(new_research_state(topic), thread_config(thread_id, config))


def submit_outline_decision(
    graph,
    thread_id: str,
    sections: Sequence[OutlineSection | dict[str, Any]] | None = None,
    *,
    config: RunnableConfig | None = None,
) -> dict[str, Any]:
    """Resume a paused run: approve (`sections=None`) or continue with the edited sections."""
    resume: dict[str, Any] = {"decision": "approve"}
    if sections is not None:
        resume = {
            "decision": "edit",
            "sections": [
                s.model_dump() if isinstance(s, OutlineSection) else dict(s) for s in sections
            ],
        }
    return graph.invoke(Command(resume=resume), thread_config(thread_id, config))


def pending_outline_request(graph, thread_id: str) -> dict[str, Any] | None:
    """The outline-approval request a thread is waiting on, or None."""
    for item in graph.get_state(thread_config(thread_id)).interrupts:
        if isinstance(item.value, dict) and item.value.get("type") == INTERRUPT_TYPE:
            return item.value
    return None
