"""Report page: the verified report with clickable citations and a Markdown download.

Only sections that passed verification are shown (see `ui.progress.verified_report`);
the download is offered only once the run is ready. The run viewed here is kept under
its own key (`report_thread_id`), stored only after the API confirms it exists, so a
typo never replaces the run being followed on the Research page (`thread_id`). It is
remembered together with the Research run of that moment (`report_research_id`): when
a new run is started on the Research page, this page switches to it.

Once the report is ready, "Request a change" (T021) sends a change request to the API
(T020), which re-researches only the affected sections. The result is kept in
`last_change` (run ID, report version, change) and shown as a banner, with the updated
sections marked in the report, until the report changes again.
"""

import streamlit as st

from agents.research.state import ChangeRequest
from core.markdown import render_markdown
from ui import client as api
from ui.editing import describe_change, mark_updated
from ui.progress import outcome, progress, verified_report

AUTO_SECTION = ""  # let the API find the target section from the instruction

st.title("Report")

client = api.get_client()

research_id = st.session_state.get("thread_id", "")
# A run opened here stays open only while the Research page follows the same run it
# followed then; once a new run is started there, this page shows the new run.
if st.session_state.get("report_research_id") == research_id and st.session_state.get("report_thread_id"):
    default_id = st.session_state["report_thread_id"]
else:
    default_id = research_id

thread_id = st.text_input(
    "Run ID",
    value=default_id,
    help="Filled in from the Research page. Paste an ID to open an earlier run.",
).strip()
if not thread_id:
    st.info("Start a run on the Research page first, or paste a run ID.")
    st.stop()

try:
    run = client.get(thread_id)
except api.ApiError as exc:
    st.error(str(exc))
    st.stop()
st.session_state["report_thread_id"] = thread_id  # only a run the API knows
st.session_state["report_research_id"] = research_id  # ...chosen while Research followed this run

state = outcome(run)
report = verified_report(run)

if state == "failed":
    st.error(run.error.message if run.error else "The run failed.")
    st.stop()
if state == "empty":
    st.warning("The run finished, but no section passed verification, so there is no report.")
    st.stop()
if state != "ready":
    value, label = progress(run)
    st.progress(value, text=label)
if report is None:
    st.info("No section has been verified yet. Follow the run on the Research page.")
    st.stop()

# The result of the last change request on this run (T021), while the report is still
# the version it produced: a banner, and the updated sections marked in the report.
shown = report
last = st.session_state.get("last_change")
if last and last["thread_id"] == thread_id and last["version"] == run.version:
    change = ChangeRequest.model_validate(last["change"])
    kind, message = describe_change(change, report)
    getattr(st, kind)(message)
    shown = mark_updated(report, change.updated)

if state == "ready":
    st.download_button(
        "Download Markdown",
        data=render_markdown(report),
        file_name=f"report-{thread_id}.md",
        mime="text/markdown",
    )
    # Change requests on the finished report (T020 API): only affected sections are redone.
    with st.expander("Request a change"):
        sections = {s.id: s.title for s in report.sections}
        with st.form(f"feedback_{thread_id}"):
            instruction = st.text_area(
                "What should change?",
                max_chars=1000,
                placeholder=(
                    "e.g. “Make section 2 more detailed”, “Add a subtopic on battery recycling to "
                    "Market”, “Replace the weak sources in section 3”"
                ),
            )
            target = st.selectbox(
                "Section",
                [AUTO_SECTION, *sections],
                format_func=lambda sid: "Find it from my request" if sid == AUTO_SECTION else sections[sid],
            )
            submitted = st.form_submit_button("Request change", type="primary")
        if submitted:
            if not instruction.strip():
                st.warning("Describe the change first.")
            else:
                with st.spinner("Updating the report: the affected sections are researched again, which can take a few minutes..."):
                    try:
                        result = client.feedback(
                            thread_id, instruction, None if target == AUTO_SECTION else target
                        )
                    except api.ApiError as exc:
                        st.error(str(exc))
                    else:
                        st.session_state["last_change"] = {
                            "thread_id": thread_id,
                            "version": result.run.version,
                            "change": result.change.model_dump(mode="json"),
                        }
                        st.rerun()
else:
    st.caption("Partial report: only sections verified so far are shown.")
st.caption("Click a citation number to open its source.")
st.markdown(render_markdown(shown, link_citations=True))
