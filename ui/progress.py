"""Turn a run's status into a progress bar value and label for the UI.

    from ui.progress import progress

    value, label = progress(client.get(thread_id))   # e.g. (0.55, "Researching: 2 of 4 sections written")

Progress while running = sections in the report that already have claims (written and
verified) out of the sections in the approved outline.
"""

from api.schemas import RunResponse

# Where the bar sits once the outline is approved, before any section is written.
STARTED = 0.1


def sections_done(run: RunResponse) -> tuple[int, int]:
    """(sections with written claims, sections planned in the outline)."""
    total = len(run.outline.sections) if run.outline else 0
    done = sum(1 for section in run.report.sections if section.claims) if run.report else 0
    return min(done, total), total


def progress(run: RunResponse) -> tuple[float, str]:
    """(value 0-1, label) for `st.progress`."""
    done, total = sections_done(run)
    if run.status == "awaiting_approval":
        return 0.0, "Outline ready: review it and approve to start the research."
    if run.status == "completed":
        return 1.0, f"Done: {done} of {total} sections written."
    share = STARTED + (1 - STARTED) * done / total if total else STARTED
    if run.status == "failed":
        reason = run.error.message if run.error else "unknown error"
        return share, f"Failed after {done} of {total} sections: {reason}"
    return share, f"Researching: {done} of {total} sections written (searching, reading, writing, verifying)."
