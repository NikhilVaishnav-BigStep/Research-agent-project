"""What a run means for the UI: its outcome, its verified report, and a progress bar.

    from ui.progress import outcome, progress, verified_report

    outcome(run)          # "awaiting_approval" | "running" | "ready" | "empty" | "failed"
    verified_report(run)  # Report with only VERIFIED sections that have claims, or None
    progress(run)         # (0.55, "Researching: 2 of 4 sections verified ...")
    open_run_id(st.session_state)  # the run the Report and Chat pages start on

Only sections that passed verification (`VERIFIED` with claims, as `compile_report`
keeps them) count as written: a section verify left `DRAFTED` is unchecked and is
never shown. A run the API reports as `completed` is only `ready` when it has no
`error` (e.g. INTEGRITY_FAILED) and at least one verified section; with no error and
nothing verified it is `empty`.
"""

from collections.abc import Mapping
from typing import Any, Literal

from api.schemas import RunResponse
from core.models import Report, Section, SectionStatus

Outcome = Literal["awaiting_approval", "running", "ready", "empty", "failed"]

# Where the bar sits once the outline is approved, before any section is verified.
STARTED = 0.1


def open_run_id(state: Mapping[str, Any]) -> str:
    """The run open on the Report page (`report_thread_id`) while the Research page still
    follows the run it followed when that one was opened (`report_research_id`); else the
    Research page's run (`thread_id`). Once a new run is started there, it wins."""
    research_id = state.get("thread_id", "")
    if state.get("report_research_id") == research_id and state.get("report_thread_id"):
        return state["report_thread_id"]
    return research_id


def verified_sections(run: RunResponse) -> list[Section]:
    """Sections that passed verification and have claims, in report order."""
    if run.report is None:
        return []
    return [s for s in run.report.sections if s.status == SectionStatus.VERIFIED and s.claims]


def verified_report(run: RunResponse) -> Report | None:
    """The run's report cut down to its verified sections, or None if there are none."""
    sections = verified_sections(run)
    if run.report is None or not sections:
        return None
    # A subset of a valid report's sections: its citations are still held by `sources`.
    return run.report.model_copy(update={"sections": sections})


def sections_done(run: RunResponse) -> tuple[int, int]:
    """(verified sections, sections planned in the outline)."""
    total = len(run.outline.sections) if run.outline else 0
    return min(len(verified_sections(run)), total), total


def outcome(run: RunResponse) -> Outcome:
    """The run's state as the UI shows it (see module docstring)."""
    if run.status in ("awaiting_approval", "running"):
        return run.status
    if run.status == "failed" or run.error is not None:
        return "failed"
    return "ready" if verified_sections(run) else "empty"


def progress(run: RunResponse) -> tuple[float, str]:
    """(value 0-1, label) for `st.progress`."""
    done, total = sections_done(run)
    state = outcome(run)
    if state == "awaiting_approval":
        return 0.0, "Outline ready: review it and approve to start the research."
    if state == "ready":
        return 1.0, f"Done: {done} of {total} sections verified."
    if state == "empty":
        return 1.0, f"Finished, but none of the {total} sections passed verification."
    share = STARTED + (1 - STARTED) * done / total if total else STARTED
    if state == "failed":
        reason = run.error.message if run.error else "unknown error"
        return share, f"Failed after {done} of {total} sections: {reason}"
    return share, f"Researching: {done} of {total} sections verified (searching, reading, writing, verifying)."
