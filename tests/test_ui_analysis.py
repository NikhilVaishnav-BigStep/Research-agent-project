"""T030 UI: the client's analysis calls and the Analysis page. Offline."""

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from agents.analysis.state import (
    OverallSentiment,
    RecommendationItem,
    Recommendations,
    SectionSentiment,
    SentimentScores,
    SourceSentiment,
)
from agents.research.state import ErrorRecord
from api.analysis import ReportAnalyses
from api.main import create_app
from api.schemas import AnalysisResponse
from core.config import PROJECT_ROOT
from tests.test_analysis_api import NO_LLM
from tests.test_feedback import classified
from tests.test_feedback_api import Setup
from tests.test_ui import report, run_response
from ui import client as ui_client
from ui.analysis_view import badge, recommendation_cards, section_rows, source_lines
from ui.client import ANALYSIS_TIMEOUT, TIMEOUT, ApiError, ResearchClient

PAGE = str(PROJECT_ROOT / "ui" / "views" / "analysis.py")


def analysis(stale=False, errors=()) -> AnalysisResponse:
    return AnalysisResponse(
        thread_id="t-1",
        report=report(),
        stale=stale,
        section_sentiments=[
            SectionSentiment(section_id="market", label="positive", justification="*Strong* sales growth."),
            SectionSentiment(section_id="policy", label="negative", justification="Subsidies were cut."),
        ],
        overall_sentiment=OverallSentiment(label="neutral", justification="Mixed signals."),
        source_sentiments=[
            SourceSentiment(
                source_id="S1", label="positive", passages=3, model="m",
                scores=SentimentScores(negative=0.05, neutral=0.15, positive=0.8),
            )
        ],
        recommendations=Recommendations(
            takeaways=[RecommendationItem(text="Sales <b>grow</b>", section_ids=["market"])],
            risks=[RecommendationItem(text="Policy risk", section_ids=["policy", "market"])],
        ),
        errors=list(errors),
    )


# ------------------------------------------------------------------ view helpers


def test_badges_per_label():
    assert badge("positive") == ":green-badge[Positive]"
    assert badge("negative") == ":red-badge[Negative]"
    assert badge("neutral") == ":gray-badge[Neutral]"


def test_section_rows_use_report_titles_in_order():
    assert section_rows(analysis()) == [
        ("Market", "positive", "*Strong* sales growth."),
        ("Policy", "negative", "Subsidies were cut."),
    ]


def test_recommendation_cards_skip_empty_categories():
    cards = recommendation_cards(analysis())
    assert [heading for heading, _ in cards] == ["Key takeaways", "Risks"]
    assert cards[1][1] == [("Policy risk", ["Policy", "Market"])]
    assert recommendation_cards(analysis().model_copy(update={"recommendations": None})) == []


def test_source_lines_link_the_source_with_its_badge_and_scores():
    (line,) = source_lines(analysis())
    assert line.startswith("1. [EV market](https://example.com/ev)")
    assert ":green-badge[Positive]" in line
    assert "positive 0.80 · neutral 0.15 · negative 0.05 · 3 passages" in line


# ------------------------------------------------------------------ client


def test_client_analyses_and_reads_back_through_the_real_api():
    setup = Setup(classified("replace_sources", 2))
    thread_id = setup.finished()
    app = create_app(setup.runs, analyses=ReportAnalyses.in_memory(setup.runs, NO_LLM))
    client = ResearchClient("http://testserver", http=setup.client.__class__(app))

    assert client.get_analysis(thread_id) is None  # NOT_ANALYSED -> None
    result = client.analyse(thread_id)
    assert isinstance(result, AnalysisResponse) and not result.stale
    assert client.get_analysis(thread_id) == result


def test_get_analysis_still_raises_other_errors():
    def not_found(request):
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "research run not found"}})

    client = ResearchClient("http://x", http=httpx.Client(base_url="http://x", transport=httpx.MockTransport(not_found)))
    with pytest.raises(ApiError, match="research run not found"):
        client.get_analysis("nope")


def test_analyse_waits_longer_than_other_calls(monkeypatch):
    timeouts = []
    body = analysis().model_dump(mode="json")

    class RecordingClient(httpx.Client):
        def __init__(self, *args, timeout, **kwargs):
            timeouts.append(timeout)
            super().__init__(*args, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)), **kwargs)

    monkeypatch.setattr(ui_client.httpx, "Client", RecordingClient)
    ResearchClient("http://x").analyse("t-1")
    assert timeouts == [ANALYSIS_TIMEOUT] and ANALYSIS_TIMEOUT.read > TIMEOUT.read


# ------------------------------------------------------------------ page


class FakeClient:
    def __init__(self):
        self.status = "completed"
        self.stored: AnalysisResponse | None = None
        self.next = analysis()
        self.analysed: list[str] = []
        self.fetched: list[str] = []

    def get(self, thread_id):
        self.fetched.append(thread_id)
        return run_response(self.status, written=2 if self.status == "completed" else 0)

    def get_analysis(self, thread_id):
        return self.stored

    def analyse(self, thread_id):
        self.analysed.append(thread_id)
        self.stored = self.next
        return self.stored


@pytest.fixture
def fake(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(ui_client, "get_client", lambda: fake)
    return fake


def open_page(fake, **session) -> AppTest:
    at = AppTest.from_file(PAGE)
    for key, value in {"thread_id": "t-1", **session}.items():
        at.session_state[key] = value
    return at.run()


def texts(at) -> str:
    kinds = ("markdown", "caption", "info", "warning", "error", "subheader")
    return "\n".join(str(e.value) for kind in kinds for e in getattr(at, kind))


def test_without_a_run_the_page_explains_itself(fake):
    at = AppTest.from_file(PAGE).run()
    assert "Sentiment and recommendations for a finished report appear here" in texts(at)
    assert fake.fetched == []


def test_unfinished_run_cannot_be_analysed(fake):
    fake.status = "running"
    at = open_page(fake)
    assert "needs a finished report" in texts(at)
    assert not [b for b in at.button if b.key == "analyse"]


def test_not_analysed_yet_offers_to_run_it(fake):
    at = open_page(fake)
    assert "hasn't been analysed yet" in texts(at)
    assert at.button(key="analyse").label == "Run the analysis"

    at.button(key="analyse").click().run()
    assert fake.analysed == ["t-1"] and not at.exception
    shown = texts(at)
    assert "Overall sentiment" in shown and ":gray-badge[Neutral]" in shown


def test_results_show_badges_cards_and_sources_escaped(fake):
    fake.stored = analysis()
    at = open_page(fake)
    shown = texts(at)
    assert "**Market** :green-badge[Positive]" in shown and "**Policy** :red-badge[Negative]" in shown
    assert "\\*Strong\\* sales growth." in shown  # LLM text escaped
    assert "**Key takeaways**" in shown and "**Risks**" in shown
    assert "- Sales \\<b\\>grow\\</b\\>" in shown
    assert "Based on: Policy, Market" in shown
    assert "[EV market](https://example.com/ev)" in shown
    assert at.button(key="analyse").label == "Run the analysis again"
    assert fake.analysed == []  # opening the page spends no LLM calls


def test_stale_analysis_warns(fake):
    fake.stored = analysis(stale=True)
    at = open_page(fake)
    assert "changed since this analysis" in " ".join(w.value for w in at.warning)


def test_analysis_notes_are_listed(fake):
    fake.stored = analysis(errors=[ErrorRecord(node="source_sentiment", message="[S2] no page text")])
    at = open_page(fake)
    assert "Analysis notes (1)" in [e.label for e in at.expander]


def test_api_error_on_analyse_is_shown(fake):
    def down(thread_id):
        raise ApiError("The LLM provider failed or is unavailable. Try again later.", 502, "PROVIDER_ERROR")

    fake.analyse = down
    at = open_page(fake)
    at.button(key="analyse").click().run()
    assert "provider failed" in " ".join(e.value for e in at.error)


def test_page_prefers_the_report_page_run_and_never_writes_run_keys(fake):
    at = open_page(fake, report_thread_id="t-1", thread_id="research-run")
    assert fake.fetched == ["t-1"]
    assert at.session_state["thread_id"] == "research-run" and at.session_state["report_thread_id"] == "t-1"
