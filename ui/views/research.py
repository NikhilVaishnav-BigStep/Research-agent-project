"""Research page: topic -> outline approval -> live progress until the report is ready."""

import time

import streamlit as st

from core.markdown import escape_markdown
from ui import client as api
from ui.progress import progress

POLL_SECONDS = 2  # how often a running run is re-checked

st.title("Research")
st.caption(
    "Enter a topic. ResearchPilot plans an outline for you to approve, then searches, "
    "reads, writes and verifies a cited report."
)

client = api.get_client()

with st.form("topic_form"):
    topic = st.text_input("Topic", max_chars=500, placeholder="e.g. State of electric two-wheelers in India")
    submitted = st.form_submit_button("Plan report", type="primary")

if submitted:
    if not topic.strip():
        st.warning("Enter a topic first.")
    else:
        with st.spinner("Planning the outline..."):
            try:
                started = client.start(topic)
            except api.ApiError as exc:
                st.error(str(exc))
            else:
                st.session_state["thread_id"] = started.thread_id

thread_id = st.session_state.get("thread_id")
if not thread_id:
    st.stop()

try:
    run = client.get(thread_id)
except api.ApiError as exc:
    st.error(str(exc))
    st.stop()

st.subheader(escape_markdown(run.topic))
st.caption(f"Run ID: `{thread_id}`")
value, label = progress(run)
st.progress(value, text=label)

if run.outline:
    with st.expander("Outline", expanded=run.status == "awaiting_approval"):
        # Outline text comes from the LLM, so it is escaped like report text.
        for number, section in enumerate(run.outline.sections, start=1):
            st.markdown(f"**{number}. {escape_markdown(section.title)}**")
            if section.description:
                st.caption(escape_markdown(section.description))
            if section.subtopics:
                st.markdown("\n".join(f"- {escape_markdown(s)}" for s in section.subtopics))

if run.errors:
    with st.expander(f"Run notes ({len(run.errors)})"):
        for record in run.errors:
            st.text(f"{record.node}: {record.message}")

if run.status == "awaiting_approval":
    if st.button("Approve outline and start research", type="primary", key="approve"):
        try:
            client.approve(thread_id)
        except api.ApiError as exc:
            st.error(str(exc))
        else:
            st.rerun()
elif run.status == "running":
    time.sleep(POLL_SECONDS)
    st.rerun()
elif run.status == "completed":
    st.success("The report is ready. Open the **Report** page in the sidebar.")
else:
    st.error(run.error.message if run.error else "The run failed.")
