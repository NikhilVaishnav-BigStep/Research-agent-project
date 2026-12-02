"""Report page: the verified report with clickable citations and a Markdown download.

Only sections that passed verification are shown (see `ui.progress.verified_report`);
the download is offered only once the run is ready. The run viewed here is kept under
its own key (`report_thread_id`), stored only after the API confirms it exists, so a
typo never replaces the run being followed on the Research page (`thread_id`). It is
remembered together with the Research run of that moment (`report_research_id`): when
a new run is started on the Research page, this page switches to it.
"""

import streamlit as st

from core.markdown import render_markdown
from ui import client as api
from ui.progress import outcome, progress, verified_report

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

if state == "ready":
    st.download_button(
        "Download Markdown",
        data=render_markdown(report),
        file_name=f"report-{thread_id}.md",
        mime="text/markdown",
    )
else:
    st.caption("Partial report: only sections verified so far are shown.")
st.caption("Click a citation number to open its source.")
st.markdown(render_markdown(report, link_citations=True))
