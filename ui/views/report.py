"""Report page: the finished report with clickable citations and a Markdown download."""

import streamlit as st

from core.markdown import render_markdown
from ui import client as api
from ui.progress import progress

st.title("Report")

client = api.get_client()

thread_id = st.text_input(
    "Run ID",
    value=st.session_state.get("thread_id", ""),
    help="Filled in from the Research page. Paste an ID to open an earlier run.",
).strip()
if not thread_id:
    st.info("Start a run on the Research page first, or paste a run ID.")
    st.stop()
st.session_state["thread_id"] = thread_id

try:
    run = client.get(thread_id)
except api.ApiError as exc:
    st.error(str(exc))
    st.stop()

if run.status != "completed":
    value, label = progress(run)
    st.progress(value, text=label)
if run.error:
    st.error(run.error.message)

written = run.report is not None and any(section.claims for section in run.report.sections)
if run.report is None or (not written and run.status != "completed"):
    st.info("No sections have been written yet. Follow the run on the Research page.")
    st.stop()

st.download_button(
    "Download Markdown",
    data=render_markdown(run.report),
    file_name=f"report-{thread_id}.md",
    mime="text/markdown",
)
st.caption("Click a citation number to open its source.")
st.markdown(render_markdown(run.report, link_citations=True))
