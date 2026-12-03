"""T037 Chat page: client calls, answer/chip rendering and the page. Offline."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from api.kb import ReportKnowledgeBase
from api.main import create_app
from api.runs import ResearchRuns
from api.schemas import ChatResponse, ErrorDetail, IngestResponse
from core.config import PROJECT_ROOT
from core.models import Source
from kb.answer import NOT_FOUND, Citation
from kb.chat import StandaloneQuestion
from kb.sessions import ChatSessions
from tests.test_chat import FakeLLM, answered
from tests.test_kb_api import NODES
from tests.test_store import KeywordEmbeddings
from tests.test_ui import INTEGRITY, SOURCE, run_response
from ui import client as ui_client
from ui.chat_view import answer_markdown, citation_chips, not_found_note
from ui.client import CHAT_TIMEOUT, INGEST_TIMEOUT, TIMEOUT, ApiError, ResearchClient

PAGE = str(PROJECT_ROOT / "ui" / "views" / "chat.py")

MARKET = Citation(
    number=1, chunk_id="market#0", section_id="market", section_title="Market",
    source_ids=["S1"], source_urls=["https://example.com/ev"],
)


def reply(question="How fast are sales growing?", text="Sales grew 40% [1].", citations=(MARKET,), session_id="s-1",
          status="answered", reason=None, standalone=None) -> ChatResponse:
    return ChatResponse(
        session_id=session_id, question=question, standalone_question=standalone or question,
        status=status, answer=text, citations=list(citations), reason=reason,
    )


# ------------------------------------------------------------------ rendering helpers


def test_answer_text_is_escaped_and_keeps_its_markers():
    assert answer_markdown("Sales *grew* <b>40%</b> [1, 2].") == "Sales \\*grew\\* \\<b\\>40%\\</b\\> \\[1, 2\\]."
    assert answer_markdown("First [1].\nSecond [2].") == "First \\[1\\].\n\nSecond \\[2\\]."


def test_chip_shows_section_badge_and_source_links_with_report_titles():
    (chip,) = citation_chips([MARKET], {"S1": SOURCE})
    assert chip == "**[1]** :blue-badge[Market] · [EV market](https://example.com/ev)"


def test_chip_falls_back_to_the_citation_url_for_an_unknown_source():
    citation = MARKET.model_copy(update={"source_ids": ["S9"], "source_urls": ["https://x.example/a (b)"]})
    (chip,) = citation_chips([citation], {})
    assert chip.endswith("[S9](https://x.example/a%28b%29)")


def test_chip_escapes_section_and_source_titles():
    citation = MARKET.model_copy(update={"section_title": "Costs [high] *really*"})
    source = Source(id="S1", url="https://example.com/ev", title="Report](https://evil.example)")
    (chip,) = citation_chips([citation], {"S1": source})
    # The whole line, so any change to the escaping fails: "]" in the source title is
    # escaped, so the link text ends only at the real one and its target is the real URL.
    assert chip == (
        "**[1]** :blue-badge[Costs \\[high\\] \\*really\\*] · "
        "[Report\\](https://evil.example)](https://example.com/ev)"
    )


def test_not_found_notes():
    assert not_found_note("no_relevant_chunks").startswith("Nothing in the report matched")
    assert not_found_note("not_in_passages").startswith("The closest parts of the report")
    assert not_found_note(None) == "The report doesn't cover that."


# ------------------------------------------------------------------ client against the real API


@pytest.fixture
def chroma(tmp_path):
    from chromadb.api.client import SharedSystemClient

    from kb.store import get_chroma_client

    yield get_chroma_client(path=tmp_path / "chroma")
    SharedSystemClient.clear_system_cache()


def live(chroma, llm) -> tuple[ResearchClient, str]:
    runs = ResearchRuns.in_memory(nodes=NODES)
    kb = ReportKnowledgeBase(runs, ChatSessions(":memory:"), embeddings=KeywordEmbeddings(), client=chroma, llm=llm)
    client = ResearchClient("http://testserver", http=TestClient(create_app(runs, kb)))
    started = client.start("EVs in India")
    client.approve(started.thread_id)  # TestClient finishes the background run
    return client, started.thread_id


def test_client_ingests_and_chats_through_the_real_api(chroma):
    llm = FakeLLM(
        answers=[answered("EV sales grew 40% in 2025 [C1].")],
        rewrites=[StandaloneQuestion(question="Any bread?")],  # the follow-up is rewritten first
    )
    client, thread_id = live(chroma, llm)

    ingested = client.ingest(thread_id)
    assert isinstance(ingested, IngestResponse) and ingested.sections == 2

    first = client.chat(thread_id, "How fast are sales growing?")
    assert first.status == "answered" and first.answer == "EV sales grew 40% in 2025 [1]."
    assert [(c.number, c.section_id, c.source_ids) for c in first.citations] == [(1, "market", ["S1"])]

    unknown = client.chat(thread_id, "Any bread?", first.session_id)  # nothing retrieved: no LLM call
    assert (unknown.status, unknown.answer, unknown.session_id) == ("not_found", NOT_FOUND, first.session_id)


def test_client_chat_before_ingest_is_not_ingested(chroma):
    client, thread_id = live(chroma, FakeLLM())
    with pytest.raises(ApiError) as exc:
        client.chat(thread_id, "How fast are sales growing?")
    assert (exc.value.status_code, exc.value.code) == (409, "NOT_INGESTED")


def test_chat_body_and_timeouts(monkeypatch):
    calls = []

    class RecordingClient(httpx.Client):
        def __init__(self, *args, timeout, **kwargs):
            def handler(request):
                calls.append((request.url.path, json.loads(request.content or b"null"), timeout))
                if request.url.path.endswith("/ingest"):
                    return httpx.Response(200, json={"report_id": "t", "sections": 1, "chunks": 1, "embeddings": "e"})
                return httpx.Response(200, json=reply().model_dump(mode="json"))

            super().__init__(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(ui_client.httpx, "Client", RecordingClient)
    client = ResearchClient("http://x")
    client.ingest("t-1")
    client.chat("t-1", "Q?")
    client.chat("t-1", "And?", session_id="s-1")
    assert calls == [
        ("/kb/t-1/ingest", None, INGEST_TIMEOUT),
        ("/chat/t-1", {"question": "Q?"}, CHAT_TIMEOUT),
        ("/chat/t-1", {"question": "And?", "session_id": "s-1"}, CHAT_TIMEOUT),
    ]
    assert INGEST_TIMEOUT.read > TIMEOUT.read and CHAT_TIMEOUT.read > TIMEOUT.read


# ------------------------------------------------------------------ page


class FakeClient:
    def __init__(self):
        self.status = "completed"
        self.written: int | None = None  # verified sections; default 2 when completed, else 0
        self.error: ErrorDetail | None = None
        self.version = 1
        self.ingested: list[str] = []
        self.asked: list[tuple] = []
        self.replies: list[ChatResponse | ApiError] = []

    def get(self, thread_id):
        written = self.written if self.written is not None else (2 if self.status == "completed" else 0)
        run = run_response(self.status, written=written, error=self.error)
        return run.model_copy(update={"version": self.version, "thread_id": thread_id})

    def ingest(self, thread_id):
        self.ingested.append(thread_id)
        return IngestResponse(report_id=thread_id, sections=2, chunks=3, embeddings="e")

    def chat(self, thread_id, question, session_id=None):
        self.asked.append((thread_id, question, session_id))
        out = self.replies.pop(0) if self.replies else reply(question=question)
        if isinstance(out, ApiError):
            raise out
        return out


@pytest.fixture
def fake(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(ui_client, "get_client", lambda: fake)
    return fake


def open_page(**session) -> AppTest:
    at = AppTest.from_file(PAGE)
    for key, value in {"thread_id": "t-1", **session}.items():
        at.session_state[key] = value
    return at.run()


def texts(at) -> str:
    kinds = ("markdown", "caption", "info", "warning", "error", "success")
    return "\n".join(str(e.value) for kind in kinds for e in getattr(at, kind))


def ask(at, question):
    at.chat_input[0].set_value(question).run()


def test_without_a_run_the_page_explains_itself(fake):
    at = AppTest.from_file(PAGE).run()
    assert "Ask questions about a finished report here" in texts(at)


def test_unfinished_run_cannot_be_chatted_with(fake):
    fake.status = "running"
    at = open_page()
    assert "Chat needs a finished report" in texts(at)
    assert not at.chat_input


RUN_FAILED = ErrorDetail(code="RUN_FAILED", message="The run failed; details are in the server log.")


@pytest.mark.parametrize(
    "status, written, error, kind, message",
    [
        ("failed", 0, RUN_FAILED, "error", "The run failed; details are in the server log."),
        ("completed", 2, INTEGRITY, "error", "report failed citation integrity"),
        ("completed", 0, None, "warning", "no section passed verification, so there is no report to chat about"),
    ],
)
def test_finished_runs_without_a_report_say_why(fake, status, written, error, kind, message):
    fake.status, fake.written, fake.error = status, written, error
    at = open_page()
    assert message in " ".join(e.value for e in getattr(at, kind))
    assert "Follow the run on the Research page" not in texts(at)  # it isn't still running
    assert not at.chat_input


@pytest.mark.parametrize(
    "session, expected",
    [
        # A newer run was started on the Research page after run-A was opened on Report.
        ({"thread_id": "run-B", "report_thread_id": "run-A", "report_research_id": "run-A"}, "run-B"),
        # Run-A was opened on Report while Research still followed run-B: Report's run.
        ({"thread_id": "run-B", "report_thread_id": "run-A", "report_research_id": "run-B"}, "run-A"),
        ({"thread_id": "run-B"}, "run-B"),
    ],
)
def test_chat_opens_the_same_run_as_the_report_page(fake, session, expected):
    at = open_page(**session)
    assert at.text_input[0].value == expected


def test_ingest_button_adds_the_report(fake):
    at = open_page()
    assert "Add the report to the knowledge base before asking" in texts(at)
    at.button(key="ingest").click().run()
    assert fake.ingested == ["t-1"]
    assert "Added 2 sections (3 passages) to the knowledge base." in texts(at)
    assert at.button(key="ingest").label == "Add the report again"


def test_report_changed_since_ingest_suggests_adding_it_again(fake):
    at = open_page()
    at.button(key="ingest").click().run()
    fake.version = 2
    at.run()
    assert "The report has changed since it was added" in texts(at)


def test_answers_show_history_chips_and_follow_ups_keep_the_session(fake):
    at = open_page()
    ask(at, "How fast are sales growing?")
    fake.replies = [reply(question="And in 2024?", standalone="How fast did sales grow in 2024?", text="Slower [1].")]
    ask(at, "And in 2024?")

    assert fake.asked == [("t-1", "How fast are sales growing?", None), ("t-1", "And in 2024?", "s-1")]
    shown = texts(at)
    assert shown.index("How fast are sales growing?") < shown.index("And in 2024?")  # history in order
    assert "Sales grew 40% \\[1\\]." in shown
    assert "**[1]** :blue-badge[Market] · [EV market](https://example.com/ev)" in shown
    assert "Understood as: How fast did sales grow in 2024?" in shown
    assert len(at.chat_message) == 4


def test_i_dont_know_answer_explains_why(fake):
    fake.replies = [reply(question="Any bread?", text=NOT_FOUND, citations=(), status="not_found",
                          reason="no_relevant_chunks")]
    at = open_page()
    ask(at, "Any bread?")
    shown = texts(at)
    assert "I don't know: the report doesn't cover that." in shown
    assert "Nothing in the report matched the question closely enough." in shown


def test_question_text_is_escaped(fake):
    at = open_page()
    ask(at, "**bold** <b>tag</b>")
    assert "\\*\\*bold\\*\\* \\<b\\>tag\\</b\\>" in texts(at)


UNKNOWN_NOTE = "this page can't tell which one (it forgets after a reload)"


def test_answer_without_an_ingest_here_leaves_the_version_unknown(fake):
    # Some version is in the knowledge base, but which one isn't known, so it must not
    # be taken for the current one.
    at = open_page()
    ask(at, "How fast are sales growing?")
    shown = texts(at)
    assert "before asking" not in shown
    assert UNKNOWN_NOTE in shown
    assert "wasn't added from this page" not in shown  # it may well have been, before a reload
    assert at.button(key="ingest").label == "Add the report again"

    at.button(key="ingest").click().run()  # added from here: now the version is known
    assert UNKNOWN_NOTE not in texts(at)
    fake.version = 2
    at.run()
    assert "The report has changed since it was added" in texts(at)


def test_reload_after_adding_the_report_says_the_version_is_unknown(fake):
    # The reviewer's case: add on this page, reload (session_state is cleared), ask.
    at = open_page()
    at.button(key="ingest").click().run()
    reloaded = open_page()  # a fresh session, like a browser reload
    ask(reloaded, "How fast are sales growing?")
    assert fake.ingested == ["t-1"] and UNKNOWN_NOTE in texts(reloaded)


def test_not_ingested_after_an_ingest_here_asks_to_add_it(fake):
    # e.g. the API restarted with an empty knowledge base after the report was added
    at = open_page()
    at.button(key="ingest").click().run()
    fake.replies = [ApiError("api message", 409, "NOT_INGESTED")]
    ask(at, "How fast are sales growing?")
    assert "doesn't hold this report. Add it with the button above" in " ".join(w.value for w in at.warning)
    assert at.button(key="ingest").label == "Add the report to the knowledge base"


@pytest.mark.parametrize(
    "code, message",
    [
        ("NOT_INGESTED", "The knowledge base doesn't hold this report"),
        ("REINGEST_REQUIRED", "built with another embeddings model"),
    ],
)
def test_knowledge_base_errors_are_explained(fake, code, message):
    fake.replies = [ApiError("api message", 409, code)]
    at = open_page()
    ask(at, "How fast are sales growing?")
    assert message in " ".join(w.value for w in at.warning)
    assert not at.chat_message


def test_session_of_another_report_starts_a_new_conversation(fake):
    at = open_page()
    ask(at, "How fast are sales growing?")
    fake.replies = [ApiError("api message", 409, "SESSION_CONFLICT")]
    ask(at, "And?")
    assert "a new one was started" in " ".join(w.value for w in at.warning)
    ask(at, "And again?")
    assert fake.asked[-1] == ("t-1", "And again?", None)


def test_other_api_errors_are_shown(fake):
    fake.replies = [ApiError("The LLM provider failed or is unavailable. Try again later.", 502, "PROVIDER_ERROR")]
    at = open_page()
    ask(at, "How fast are sales growing?")
    assert "provider failed" in " ".join(e.value for e in at.error)


def test_new_conversation_clears_the_history_and_session(fake):
    at = open_page()
    ask(at, "How fast are sales growing?")
    at.button(key="new_chat").click().run()
    assert not at.chat_message
    ask(at, "Fresh question")
    assert fake.asked[-1] == ("t-1", "Fresh question", None)


def test_each_run_has_its_own_conversation(fake):
    at = open_page()
    ask(at, "About run one")
    at.text_input[0].input("t-2").run()
    assert not at.chat_message
    at.text_input[0].input("t-1").run()
    assert len(at.chat_message) == 2


def test_page_never_writes_the_run_keys(fake):
    at = open_page(report_thread_id="t-1", thread_id="research-run")
    ask(at, "How fast are sales growing?")
    assert at.session_state["thread_id"] == "research-run" and at.session_state["report_thread_id"] == "t-1"
