"""POST /kb/{id}/ingest and POST /chat/{id} (T036): ingest a finished run, chat with it.

Offline: runs use stub nodes that write one cited claim per section, the knowledge base
uses keyword embeddings in a temp Chroma, and the LLM is scripted.
"""

import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from agents.research import stubs
from agents.research.state import Outline, OutlineSection, SectionSources
from api import kb as kb_api
from api.errors import ANSWER_ERROR, NOT_INGESTED, REINGEST_REQUIRED, SESSION_CONFLICT
from api.kb import ReportKnowledgeBase
from api.main import create_app
from api.runs import ResearchRuns
from core.models import Claim, SectionStatus, Source
from kb.answer import NOT_FOUND
from kb.chat import StandaloneQuestion
from kb.sessions import ChatSessions
from tests.test_api import approve, error_of, start
from tests.test_chat import FakeLLM, answered
from tests.test_store import KeywordEmbeddings

CLAIMS = {
    "market": ("EV sales grew 40% in 2025 [S1].", ["S1"]),
    "policy": ("A subsidy cut scooter prices [S2].", ["S2"]),
}


def planner(state):
    outline = Outline(topic=state["topic"], sections=[OutlineSection(title="Market"), OutlineSection(title="Policy")])
    return {"outline": outline, "sections": outline.to_sections()}


def search(state):
    sources = {
        sid: Source(id=sid, url=f"https://example.com/{sid.lower()}", title=sid, content=f"Text of {sid}.")
        for sid in ("S1", "S2")
    }
    entries = {"market": SectionSources(queries=["q"], source_ids=["S1"]), "policy": SectionSources(queries=["q"], source_ids=["S2"])}
    return {"sources": sources, "section_sources": entries}


def writer(state):
    drafted = {}
    for sid, section in state["sections"].items():
        if section.status == SectionStatus.PLANNED:
            text, ids = CLAIMS[sid]
            drafted[sid] = section.model_copy(
                update={"claims": [Claim(text=text, source_ids=ids)], "status": SectionStatus.DRAFTED}
            )
    return {"sections": drafted, "version": 1} if drafted else {}


NODES = {"planner": planner, "search": search, "reader": stubs.reader, "writer": writer, "verify": stubs.verify}


@pytest.fixture
def chroma(tmp_path):
    from chromadb.api.client import SharedSystemClient

    from kb.store import get_chroma_client

    yield get_chroma_client(path=tmp_path / "chroma")
    SharedSystemClient.clear_system_cache()


@pytest.fixture
def llm():
    return FakeLLM()


@pytest.fixture
def runs():
    return ResearchRuns.in_memory(nodes=NODES)


def make_client(runs, chroma, llm, embeddings=None, nodes=None):
    kb = ReportKnowledgeBase(
        runs, ChatSessions(":memory:"), embeddings=embeddings or KeywordEmbeddings(), client=chroma, llm=llm
    )
    return TestClient(create_app(runs, kb), raise_server_exceptions=False)


@pytest.fixture
def client(runs, chroma, llm):
    return make_client(runs, chroma, llm)


def finished_run(client) -> str:
    thread_id = start(client)
    assert approve(client, thread_id).status_code == 202
    assert client.get(f"/research/{thread_id}").json()["status"] == "completed"
    return thread_id


def ask(client, thread_id, question, session_id=None):
    body = {"question": question} | ({"session_id": session_id} if session_id else {})
    return client.post(f"/chat/{thread_id}", json=body)


# ------------------------------------------------------------------ ingest


def test_ingest_a_finished_run(client):
    thread_id = finished_run(client)

    response = client.post(f"/kb/{thread_id}/ingest")

    assert response.status_code == 200, response.text
    assert response.json() == {"report_id": thread_id, "sections": 2, "chunks": 2, "embeddings": response.json()["embeddings"]}
    assert "keywords-v1" in response.json()["embeddings"]


def test_reingest_replaces_and_succeeds(client):
    thread_id = finished_run(client)
    assert client.post(f"/kb/{thread_id}/ingest").status_code == 200
    again = client.post(f"/kb/{thread_id}/ingest")
    assert again.status_code == 200 and again.json()["chunks"] == 2


def test_ingest_unknown_run_is_404(client):
    error_of(client.post("/kb/nope/ingest"), 404, "NOT_FOUND")


def test_ingest_unfinished_run_is_409(client):
    thread_id = start(client)  # awaiting outline approval

    error = error_of(client.post(f"/kb/{thread_id}/ingest"), 409, "RUN_CONFLICT")

    assert "only a completed run can be ingested" in error["message"]


def test_ingest_run_with_no_verified_section_is_409(chroma, llm):
    nodes = {**NODES, "writer": stubs.writer}  # drafts sections without claims
    client = make_client(ResearchRuns.in_memory(nodes=nodes), chroma, llm)
    thread_id = finished_run(client)

    error = error_of(client.post(f"/kb/{thread_id}/ingest"), 409, "RUN_CONFLICT")

    assert error["message"] == "the run has no verified sections to ingest"


def test_only_verified_sections_are_ingested(chroma, llm):
    def verify_market_only(state):
        section = state["sections"]["market"]
        if section.status != SectionStatus.DRAFTED:
            return {}
        return {"sections": {"market": section.model_copy(update={"status": SectionStatus.VERIFIED})}}

    client = make_client(ResearchRuns.in_memory(nodes={**NODES, "verify": verify_market_only}), chroma, llm)
    thread_id = finished_run(client)

    body = client.post(f"/kb/{thread_id}/ingest").json()

    assert (body["sections"], body["chunks"]) == (1, 1)  # policy stayed DRAFTED: not ingested


# ------------------------------------------------------------------ chat


def test_chat_answers_with_citations_then_a_follow_up(client, llm):
    thread_id = finished_run(client)
    client.post(f"/kb/{thread_id}/ingest")
    llm.answers += [answered("EV sales grew 40% in 2025 [C1]."), answered("A subsidy cut prices [C1].")]
    llm.rewrites += [StandaloneQuestion(question="What subsidy cut scooter prices?")]

    first = ask(client, thread_id, "How are EV sales?")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["status"] == "answered" and body["answer"] == "EV sales grew 40% in 2025 [1]."
    assert body["citations"] == [
        {
            "number": 1,
            "chunk_id": "market#0",
            "section_id": "market",
            "section_title": "Market",
            "source_ids": ["S1"],
            "source_urls": ["https://example.com/s1"],
        }
    ]
    assert body["standalone_question"] == "How are EV sales?" and body["reason"] is None

    follow = ask(client, thread_id, "And the subsidy?", session_id=body["session_id"]).json()

    assert follow["session_id"] == body["session_id"]
    assert follow["question"] == "And the subsidy?"
    assert follow["standalone_question"] == "What subsidy cut scooter prices?"
    assert follow["citations"][0]["section_title"] == "Policy"


def test_off_topic_question_is_i_dont_know(client, llm):
    thread_id = finished_run(client)
    client.post(f"/kb/{thread_id}/ingest")

    body = ask(client, thread_id, "bread recipes?").json()

    assert (body["status"], body["answer"], body["reason"]) == ("not_found", NOT_FOUND, "no_relevant_chunks")
    assert body["citations"] == [] and llm.calls == []


def test_chat_before_ingest_is_409(client):
    thread_id = finished_run(client)
    assert error_of(ask(client, thread_id, "sales?"), 409, "NOT_INGESTED")["message"] == NOT_INGESTED


def test_chat_unknown_run_is_404(client):
    error_of(ask(client, "nope", "sales?"), 404, "NOT_FOUND")


def test_session_of_another_report_is_409(client, llm):
    one, two = finished_run(client), finished_run(client)
    for thread_id in (one, two):
        client.post(f"/kb/{thread_id}/ingest")
    llm.answers += [answered("x [C1].")]
    session_id = ask(client, one, "sales?").json()["session_id"]

    error = error_of(ask(client, two, "sales?", session_id=session_id), 409, "SESSION_CONFLICT")

    assert error["message"] == SESSION_CONFLICT


def test_other_embeddings_model_needs_reingest(runs, chroma, llm):
    thread_id = finished_run(make_client(runs, chroma, llm))
    make_client(runs, chroma, llm).post(f"/kb/{thread_id}/ingest")
    other = make_client(runs, chroma, llm, embeddings=KeywordEmbeddings(model_name="keywords-v2"))

    error = error_of(ask(other, thread_id, "sales?"), 409, "REINGEST_REQUIRED")

    assert error["message"] == REINGEST_REQUIRED


def test_malformed_answer_is_502(client, llm):
    thread_id = finished_run(client)
    client.post(f"/kb/{thread_id}/ingest")
    llm.answers += [None]

    assert error_of(ask(client, thread_id, "sales?"), 502, "ANSWER_ERROR")["message"] == ANSWER_ERROR


def _groq_429():
    from groq import RateLimitError

    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(429, headers={"retry-after": "7"}, request=request)
    return RateLimitError("rate limited", response=response, body=None)


@pytest.mark.parametrize(
    "error, status, code",
    [
        (httpx.ConnectError("down"), 502, "PROVIDER_ERROR"),
        (_groq_429(), 503, "PROVIDER_RATE_LIMITED"),
    ],
    ids=["network", "rate-limit"],
)
def test_provider_failures_use_the_common_codes(client, llm, error, status, code):
    thread_id = finished_run(client)
    client.post(f"/kb/{thread_id}/ingest")
    llm.answers += [error]

    response = ask(client, thread_id, "sales?")

    error_of(response, status, code)
    if code == "PROVIDER_RATE_LIMITED":
        assert response.headers["retry-after"] == "7"


def test_failed_turn_leaves_no_history(client, llm):
    thread_id = finished_run(client)
    client.post(f"/kb/{thread_id}/ingest")
    llm.answers += [httpx.ConnectError("down"), answered("x [C1].")]

    ask(client, thread_id, "sales?", session_id="s-1")
    ask(client, thread_id, "sales?", session_id="s-1")

    assert [kind for kind, _ in llm.calls] == ["answer", "answer"]  # no rewrite: the failed turn wasn't kept


@pytest.mark.parametrize(
    "body",
    [
        {"question": "   "},
        {"question": "x" * 501},
        {"question": "q", "session_id": "bad id!"},
        {"question": "q", "extra": 1},
        {},
    ],
    ids=["blank", "too-long", "bad-session", "extra-field", "missing"],
)
def test_invalid_chat_body_is_422(client, body):
    error_of(client.post("/chat/any", json=body), 422, "VALIDATION_ERROR")


def test_chat_is_traced_as_chatbot_with_the_session(client, monkeypatch):
    thread_id = finished_run(client)
    seen = {}

    def fake_chat(report_id, question, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop here")

    monkeypatch.setattr(kb_api, "chat", fake_chat)
    ask(client, thread_id, "sales?", session_id="s-7")

    config = seen["config"]
    assert "module:chatbot" in config["tags"]
    assert config["metadata"]["thread_id"] == "s-7" and config["metadata"]["topic"] == "EVs in India"


def test_logs_carry_ids_not_text(client, llm, caplog):
    thread_id = finished_run(client)
    client.post(f"/kb/{thread_id}/ingest")
    llm.answers += [answered("Sales grew [C1].")]

    with caplog.at_level(logging.INFO, logger="api.kb"):
        ask(client, thread_id, "a secret-ish question about sales", session_id="s-9")

    assert "chat.answered" in caplog.text and "session_id=s-9" in caplog.text
    assert "secret-ish" not in caplog.text and "Sales grew" not in caplog.text


def test_openapi_documents_the_kb_routes(client):
    paths = client.get("/openapi.json").json()["paths"]
    for path in ("/kb/{thread_id}/ingest", "/chat/{thread_id}"):
        responses = paths[path]["post"]["responses"]
        assert {"404", "409", "422", "500", "502", "503"} <= set(responses)
        assert responses["409"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
