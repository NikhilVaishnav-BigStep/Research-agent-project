"""The real ResearchPilot API, with offline stub research nodes, for end-to-end tests.

    uv run uvicorn tests.e2e.stub_app:app --port 8765

Everything except the agent nodes is real: FastAPI routes, error handlers, the run
registry, the SQLite checkpointer (in memory), outline approval and the background
resume. The nodes write a small, properly cited report without any LLM, search or
network call. A marker in the topic picks a path, so the browser tests can reach every
UI state:

* `[fail-planner]`: the planner raises `OSError` -> 502 PROVIDER_ERROR on POST /research.
* `[fail-run]`: the writer raises -> the run ends `failed` (RUN_FAILED).
* `[empty]`: the writer writes nothing citable -> the run completes with no report.
* `[slow]`: the writer waits SLOW_SECONDS, so the "running" progress state is visible.

The knowledge base and chat (T036, used by the Chat page, T037) are real too, offline:
keyword embeddings (tests/test_store.py) in a Chroma under `CHROMA_DIR`, chat history in
`CHAT_DB`, and `StubChatLLM`, which answers from the passages it is given. Questions
match passages by the keywords "sales", "subsidy", "charging" and "bread": "How fast are
sales growing?" is answered from "Market overview", "Any bread?" matches nothing ("I
don't know").

Change requests (T020) and the analysis (T030) are real routes on stubs as well:

* `StubRouterLLM` classifies a change request by keyword: "detail"/"expand" ->
  expand_section, "subtopic" -> add_subtopic ("battery recycling"), "weak"/"replace" ->
  replace_sources, anything else -> unsupported. "section N" picks the section (default 1).
  The stub writer then adds a paragraph to (or, for replace_sources, rewrites) the target.
* The analysis nodes return fixed results: "Market overview" positive, "Charging and
  risks" negative, overall neutral, one item per recommendation list, and per-source scores.
"""

import html
import os
import re
import time
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableLambda
from langgraph.types import Overwrite

from agents.analysis import stubs as analysis_stubs
from agents.analysis.state import (
    OverallSentiment,
    RecommendationItem,
    Recommendations,
    SentimentScores,
)
from agents.research import stubs
from agents.research.feedback import ChangeClassification, make_feedback_router
from agents.research.state import Outline, OutlineSection, ResearchState
from api.analysis import ReportAnalyses
from api.kb import ReportKnowledgeBase
from api.main import create_app
from api.runs import ResearchRuns
from core.models import Claim, SectionStatus, Source
from kb.answer import AnswerDraft
from kb.chat import StandaloneQuestion
from kb.sessions import ChatSessions
from kb.store import get_chroma_client
from tests.test_store import KeywordEmbeddings

SLOW_SECONDS = 4
SOURCES = {
    "S1": Source(
        id="S1",
        url="https://example.com/ev-market",
        title="EV market report",
        content="Electric two-wheeler sales grew 40% in 2025.",
    ),
    "S2": Source(
        id="S2",
        url="https://example.org/charging",
        title="Charging infrastructure survey",
        content="Public chargers remain scarce outside large cities.",
    ),
}
SECTION_TITLES = ("Market overview", "Charging and risks")


def planner(state: ResearchState) -> dict[str, Any]:
    topic = state["topic"]
    if "[fail-planner]" in topic:
        raise OSError("stub provider is down")
    outline = Outline(
        topic=topic,
        sections=[
            OutlineSection(title=SECTION_TITLES[0], description="Sales and growth.", subtopics=["Sales", "Models"]),
            OutlineSection(title=SECTION_TITLES[1], description="Infrastructure and risks."),
        ],
    )
    return {**stubs.planner(state), "outline": outline, "sections": Overwrite(outline.to_sections())}


def search(state: ResearchState) -> dict[str, Any]:
    return {"sources": SOURCES}


def writer(state: ResearchState) -> dict[str, Any]:
    topic = state["topic"]
    if "[fail-run]" in topic:
        raise RuntimeError("stub writer failed")
    if "[slow]" in topic:
        time.sleep(SLOW_SECONDS)
    change = state.get("pending_change")
    drafted = {}
    for sid, section in state["sections"].items():
        if section.status != SectionStatus.PLANNED:
            continue
        claims = []
        if change is not None:
            # A change request (T019): keep the paragraphs the flow keeps, add one that says what changed.
            kept = list(change.base_claims.get(sid, []))
            note = Claim(text=f"Updated after the request ({change.change_type}) [S2].", source_ids=["S2"])
            claims = [*kept, note]
        elif "[empty]" not in topic:
            if section.title == SECTION_TITLES[0]:
                claims = [
                    Claim(text="Electric two-wheeler sales grew 40% in 2025 [S1].", source_ids=["S1"]),
                    Claim(text=f"Topic as written: {topic} [S1].", source_ids=["S1"]),
                ]
            else:
                claims = [Claim(text="Public chargers remain scarce outside large cities [S2].", source_ids=["S2"])]
        drafted[sid] = section.model_copy(update={"status": SectionStatus.DRAFTED, "claims": claims})
    return {"sections": drafted, "version": 1} if drafted else {}


def verify(state: ResearchState) -> dict[str, Any]:
    """Verified if it has claims; a section with nothing citable goes back to PLANNED, like the real node."""
    out = {}
    for sid, section in state["sections"].items():
        if section.status == SectionStatus.DRAFTED:
            status = SectionStatus.VERIFIED if section.claims else SectionStatus.PLANNED
            out[sid] = section.model_copy(update={"status": status})
    return {"sections": out} if out else {}


class StubRouterLLM:
    """Classifies a change request by keyword (see module docstring)."""

    def with_structured_output(self, schema):
        def run(messages):
            text = messages[-1].content
            request = re.search(r"<request>(.*?)</request>", text, re.DOTALL)
            instruction = html.unescape(request.group(1) if request else text).lower()
            number = re.search(r"section (\d+)", instruction)
            numbers = [int(number.group(1))] if number else [1]
            if "detail" in instruction or "expand" in instruction:
                return ChangeClassification(change_type="expand_section", section_numbers=numbers, reason="as asked")
            if "subtopic" in instruction:
                return ChangeClassification(
                    change_type="add_subtopic", section_numbers=numbers, subtopic="battery recycling", reason="as asked"
                )
            if "weak" in instruction or "replace" in instruction:
                return ChangeClassification(change_type="replace_sources", section_numbers=numbers, reason="as asked")
            return ChangeClassification(change_type="unsupported", reason="Only section changes are supported.")

        return RunnableLambda(run, name="stub_router_llm")


NODES = {
    "planner": planner,
    "search": search,
    "reader": stubs.reader,
    "writer": writer,
    "verify": verify,
    "route_feedback": make_feedback_router(StubRouterLLM()),
}


# ----------------------------------------------------------------------------- analysis


def sentiment(state) -> dict[str, Any]:
    update = analysis_stubs.sentiment(state)
    labels = {"market-overview": ("positive", "Sales grew 40% in 2025."), "charging-and-risks": ("negative", "Chargers remain scarce.")}
    update["section_sentiments"] = {
        sid: s.model_copy(update=dict(zip(("label", "justification"), labels.get(sid, ("neutral", "Mixed evidence.")))))
        for sid, s in update["section_sentiments"].items()
    }
    update["overall_sentiment"] = OverallSentiment(label="neutral", justification="Growth is offset by charging gaps.")
    return update


def source_sentiment(state) -> dict[str, Any]:
    update = analysis_stubs.source_sentiment(state)
    scores = {
        "S1": ("positive", SentimentScores(negative=0.1, neutral=0.2, positive=0.7)),
        "S2": ("negative", SentimentScores(negative=0.6, neutral=0.3, positive=0.1)),
    }
    update["source_sentiments"] = {
        sid: s.model_copy(update={"label": scores[sid][0], "scores": scores[sid][1], "passages": 3}) if sid in scores else s
        for sid, s in update["source_sentiments"].items()
    }
    return update


def recommendations(state) -> dict[str, Any]:
    ids = [s.id for s in state["report"].sections if s.claims]
    first, last = ids[0], ids[-1]
    return {
        "recommendations": Recommendations(
            takeaways=[RecommendationItem(text="EV sales are growing fast.", section_ids=[first])],
            opportunities=[RecommendationItem(text="Demand supports new models.", section_ids=[first])],
            risks=[RecommendationItem(text="Charging gaps may slow adoption.", section_ids=[last])],
            next_steps=[RecommendationItem(text="Track the charging build-out.", section_ids=[first, last])],
        )
    }


ANALYSIS_NODES = {"sentiment": sentiment, "source_sentiment": source_sentiment, "recommendations": recommendations}


class StubChatLLM:
    """Chat model for the knowledge base: a follow-up is kept as asked, and an answer
    cites the first passage it was given (`<passage id="C1" section="...">`)."""

    def with_structured_output(self, schema):
        def run(messages):
            prompt = messages[-1].content
            if schema is StandaloneQuestion:
                question = re.search(r"<question>(.*?)</question>", prompt, re.DOTALL)
                return StandaloneQuestion(question=html.unescape(question.group(1)) if question else "question")
            passage = re.search(r'<passage id="([^"]+)" section="([^"]*)"', prompt)
            if passage is None:
                return AnswerDraft(found=False)
            section = html.unescape(passage.group(2))
            return AnswerDraft(found=True, paragraphs=[f"The report covers this in {section} [{passage.group(1)}]."])

        return RunnableLambda(run, name=f"stub_{schema.__name__}")


runs = ResearchRuns.in_memory(nodes=NODES)
kb = ReportKnowledgeBase(
    runs, ChatSessions.from_settings(), embeddings=KeywordEmbeddings(), client=get_chroma_client(), llm=StubChatLLM()
)
# The Evaluation page reads CSV files from here; the e2e tests write fixture results into it.
app = create_app(
    runs,
    kb,
    ReportAnalyses.in_memory(runs, ANALYSIS_NODES),
    results_dir=Path(os.environ["EVAL_RESULTS_DIR"]) if "EVAL_RESULTS_DIR" in os.environ else None,
)
