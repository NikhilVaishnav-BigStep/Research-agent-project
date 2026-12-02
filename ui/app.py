"""ResearchPilot Streamlit UI (T013): Research, Report, Analysis, Chat, Evaluation pages.

Start the API first, then the UI (two terminals):

    uv run uvicorn api.main:app
    uv run streamlit run ui/app.py

The UI only talks to the API (`API_URL`, default http://127.0.0.1:8000); it never runs
agents itself, so it needs no LLM or search keys.
"""

import sys
from pathlib import Path

# `streamlit run ui/app.py` puts ui/ on sys.path, not the project root that `ui.*`,
# `api.*` and `core.*` imports need.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

VIEWS = Path(__file__).resolve().parent / "views"

st.set_page_config(page_title="ResearchPilot", page_icon=":material/travel_explore:", layout="wide")

pages = [
    st.Page(VIEWS / "research.py", title="Research", icon=":material/search:", default=True),
    st.Page(VIEWS / "report.py", title="Report", icon=":material/article:"),
    st.Page(VIEWS / "analysis.py", title="Analysis", icon=":material/insights:"),
    st.Page(VIEWS / "chat.py", title="Chat", icon=":material/chat:"),
    st.Page(VIEWS / "evaluation.py", title="Evaluation", icon=":material/fact_check:"),
]
st.navigation(pages).run()
