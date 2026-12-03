"""Chat page (T037): add a finished report to the knowledge base and ask about it, with
the conversation kept and every answer's citations shown as section/source chips.

The run is picked like on the Report page (`ui.progress.open_run_id`): the run open
there, unless a newer run was started on the Research page since; paste another ID to
chat about an earlier run. This page reads those keys but never writes them. Per run,
`session_state["chats"][thread_id]` keeps the API's `session_id` (so follow-ups like
"and in 2024?" are understood), the turns shown so far, and the report version this page
last added to the knowledge base (to suggest adding it again after the report changed).
The API doesn't say which version the knowledge base holds, and a reload clears
`session_state`, so when a question is answered with no ingest recorded in this browser
session (most often: added here, then the page was reloaded) the version is `UNKNOWN`,
never assumed current. Answers are the API's plain text, escaped; "I don't
know" answers say why.
"""

import streamlit as st

from api.schemas import ChatResponse
from core.markdown import escape_markdown
from ui import client as api
from ui.chat_view import answer_markdown, citation_chips, not_found_note
from ui.progress import open_run_id, outcome

UNKNOWN = "unknown"  # some version is ingested, but none was recorded in this session (e.g. after a reload)

st.title("Chat")

client = api.get_client()

thread_id = st.text_input(
    "Run ID",
    value=open_run_id(st.session_state),
    help="Filled in from the Report or Research page. Paste an ID to chat about an earlier run.",
).strip()
if not thread_id:
    st.info(
        "Ask questions about a finished report here; answers cite its sections and sources. "
        "Start a run on the Research page first, or paste a run ID."
    )
    st.stop()

try:
    run = client.get(thread_id)
except api.ApiError as exc:
    st.error(str(exc))
    st.stop()
state = outcome(run)
if state == "failed":
    st.error(run.error.message if run.error else "The run failed, so there is no report to chat about.")
    st.stop()
if state == "empty":
    st.warning("The run finished, but no section passed verification, so there is no report to chat about.")
    st.stop()
if state != "ready" or run.report is None:
    st.info("Chat needs a finished report with verified sections. Follow the run on the Research page.")
    st.stop()

chats = st.session_state.setdefault("chats", {})
chat = chats.setdefault(thread_id, {"session_id": None, "turns": [], "ingested_version": None})

# --- knowledge base
ingested = chat["ingested_version"]
if ingested is None:
    st.info("Add the report to the knowledge base before asking (once per report version).")
elif ingested == UNKNOWN:
    st.info(
        "The knowledge base holds a version of this report, but this page can't tell which one "
        "(it forgets after a reload). If the report changed since it was added, add it again so "
        "answers use the latest version."
    )
elif ingested != run.version:
    st.warning("The report has changed since it was added. Add it again so answers use the latest version.")
ingest_label = "Add the report to the knowledge base" if ingested is None else "Add the report again"
if st.button(ingest_label, key="ingest", type="primary" if ingested != run.version else "secondary"):
    with st.spinner(
        "Adding the report: its verified sections are chunked and embedded "
        "(the first time also downloads the embeddings model)..."
    ):
        try:
            result = client.ingest(thread_id)
        except api.ApiError as exc:
            st.error(str(exc))
        else:
            chat["ingested_version"] = run.version
            chat["notice"] = ("success", f"Added {result.sections} sections ({result.chunks} passages) to the knowledge base.")
            st.rerun()
if notice := chat.pop("notice", None):  # shown once, after the rerun that set it
    kind, message = notice
    getattr(st, kind)(message)

if chat["turns"] and st.button("New conversation", key="new_chat"):
    chat["session_id"], chat["turns"] = None, []
    st.rerun()

# --- conversation
sources = run.report.sources
for turn in chat["turns"]:
    reply = ChatResponse.model_validate(turn)
    with st.chat_message("user"):
        st.markdown(escape_markdown(reply.question))
    with st.chat_message("assistant"):
        st.markdown(answer_markdown(reply.answer))
        if reply.status == "not_found":
            st.caption(not_found_note(reply.reason))
        for chip in citation_chips(reply.citations, sources):
            st.markdown(chip)
        if reply.standalone_question.strip() != reply.question.strip():
            st.caption(f"Understood as: {escape_markdown(reply.standalone_question)}")

question = st.chat_input("Ask about the report", max_chars=500)
if question and question.strip():
    with st.spinner("Searching the report and writing an answer..."):
        try:
            reply = client.chat(thread_id, question, chat["session_id"])
        except api.ApiError as exc:
            if exc.code == "NOT_INGESTED":
                # Whatever this page added is gone (e.g. the API's knowledge base was reset):
                # rerun so the button and hint say "add", not "add again".
                chat["ingested_version"] = None
                chat["notice"] = (
                    "warning",
                    "The knowledge base doesn't hold this report. Add it with the button above, then ask again.",
                )
                st.rerun()
            elif exc.code == "REINGEST_REQUIRED":
                st.warning(
                    "The knowledge base was built with another embeddings model. "
                    "Add the report again with the button above, then ask again."
                )
            elif exc.code == "SESSION_CONFLICT":
                chat["session_id"] = None
                st.warning("That conversation belonged to another report, so a new one was started. Ask again.")
            else:
                st.error(str(exc))
        else:
            chat["session_id"] = reply.session_id
            chat["turns"].append(reply.model_dump(mode="json"))
            if chat["ingested_version"] is None:  # it answered, so some version is in the knowledge base
                chat["ingested_version"] = UNKNOWN
            st.rerun()
