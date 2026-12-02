"""Analysis page (T030): run the analysis of a finished report and show sentiment badges,
recommendation cards and per-source sentiment.

The run is the one open on the Report page (`report_thread_id`) or followed on the
Research page (`thread_id`); paste another ID to analyse an earlier run. This page reads
those keys but never writes them. The analysis is stored by the API: opening the page
shows the last result (`GET /analysis/{id}`) without spending LLM calls, and warns when
the report has changed since; "Run the analysis" (`POST /analysis/{id}`) redoes it.
"""

import streamlit as st

from core.markdown import escape_markdown
from ui import client as api
from ui.analysis_view import badge, recommendation_cards, section_list, section_rows, source_lines
from ui.progress import outcome

st.title("Analysis")

client = api.get_client()

thread_id = st.text_input(
    "Run ID",
    value=st.session_state.get("report_thread_id") or st.session_state.get("thread_id", ""),
    help="Filled in from the Report or Research page. Paste an ID to analyse an earlier run.",
).strip()
if not thread_id:
    st.info(
        "Sentiment and recommendations for a finished report appear here. "
        "Start a run on the Research page first, or paste a run ID."
    )
    st.stop()

try:
    run = client.get(thread_id)
except api.ApiError as exc:
    st.error(str(exc))
    st.stop()
if outcome(run) != "ready":
    st.info("The analysis needs a finished report with verified sections. Follow the run on the Research page.")
    st.stop()

try:
    analysis = client.get_analysis(thread_id)
except api.ApiError as exc:
    st.error(str(exc))
    st.stop()

if analysis is None:
    st.info("This report hasn't been analysed yet.")
elif analysis.stale:
    st.warning("The report has changed since this analysis (e.g. after a change request). Run it again to update it.")

fresh = analysis is not None and not analysis.stale
if st.button(
    "Run the analysis again" if analysis is not None else "Run the analysis",
    type="secondary" if fresh else "primary",
    key="analyse",
):
    with st.spinner(
        "Analysing: sentiment per section and per source, then recommendations. This can take a few "
        "minutes; the first run also downloads the sentiment model."
    ):
        try:
            client.analyse(thread_id)
        except api.ApiError as exc:
            st.error(str(exc))
        else:
            st.rerun()

if analysis is None:
    st.stop()

# --- overall + sections
st.subheader("Overall sentiment")
if analysis.overall_sentiment is not None:
    st.markdown(badge(analysis.overall_sentiment.label))
    st.caption(escape_markdown(analysis.overall_sentiment.justification))
else:
    st.caption("Not available: not every section got a sentiment (see the analysis notes).")

st.subheader("Sentiment per section")
for title, label, justification in section_rows(analysis):
    st.markdown(f"**{escape_markdown(title)}** {badge(label)}")
    st.caption(escape_markdown(justification))

# --- recommendations
st.subheader("Recommendations")
cards = recommendation_cards(analysis)
if not cards:
    st.caption("No recommendations.")
columns = st.columns(2)
for index, (heading, items) in enumerate(cards):
    with columns[index % 2].container(border=True):
        st.markdown(f"**{heading}**")
        for text, titles in items:
            st.markdown(f"- {escape_markdown(text)}")
            st.caption(f"Based on: {section_list(titles)}")

# --- sources
lines = source_lines(analysis)
if lines:
    st.subheader("Sentiment per source")
    st.caption(
        "Each cited source's text, classified by a local sentiment model and averaged over its "
        "passages. The model was trained on tweets, so on factual articles “neutral” often means "
        "“factual”; the scores show how close the other labels came."
    )
    for line in lines:
        st.markdown(line)

if analysis.errors:
    with st.expander(f"Analysis notes ({len(analysis.errors)})"):
        for record in analysis.errors:
            st.text(f"{record.node}: {record.message}")
