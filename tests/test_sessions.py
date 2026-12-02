"""kb/sessions.py: chat sessions bound to one report, turns kept in order. Offline."""

import threading

import pytest

from core.config import Settings
from kb.answer import NOT_FOUND, Answer
from kb.sessions import ChatSessions, ChatTurn, SessionConflictError


def turn(question: str, text: str = "An answer [1].") -> ChatTurn:
    answer = Answer(question=question, status="answered", text=text)
    return ChatTurn(question=question, standalone_question=f"standalone {question}", answer=answer)


@pytest.fixture
def sessions(tmp_path):
    store = ChatSessions(tmp_path / "chat.sqlite")
    yield store
    store.close()


def test_turns_are_kept_in_order(sessions):
    assert sessions.append("s1", "run-1", turn("q1")) == 1
    assert sessions.append("s1", "run-1", turn("q2")) == 2

    history = sessions.history("s1")

    assert [t.question for t in history] == ["q1", "q2"]
    assert history[0].standalone_question == "standalone q1"
    assert history[0].answer.text == "An answer [1]."


def test_context_text_is_not_stored(sessions):
    from kb.answer import Context

    context = Context(chunk_id="market#0", section_id="market", score=0.8, text="Market\n\n" + "x" * 1000)
    answer = Answer(question="q", status="answered", text="An answer [1].", contexts=[context])
    sessions.append("s1", "run-1", ChatTurn(question="q", standalone_question="q", answer=answer))

    stored = sessions.history("s1")[0].answer.contexts

    assert [(c.chunk_id, c.score, c.text) for c in stored] == [("market#0", 0.8, "")]
    raw = sessions._conn.execute("SELECT answer FROM turns").fetchone()[0]
    assert "xxxx" not in raw


def test_history_limit_keeps_the_last_turns(sessions):
    for n in range(1, 6):
        sessions.append("s1", "run-1", turn(f"q{n}"))
    assert [t.question for t in sessions.history("s1", 2)] == ["q4", "q5"]
    assert sessions.history("s1", 0) == []


def test_unknown_session_is_empty(sessions):
    assert sessions.history("nope") == [] and sessions.report_of("nope") is None
    sessions.check("nope", "run-1")  # a new session: no conflict


def test_session_is_bound_to_its_report(sessions):
    sessions.append("s1", "run-1", turn("q1"))

    assert sessions.report_of("s1") == "run-1"
    with pytest.raises(SessionConflictError):
        sessions.check("s1", "run-2")
    with pytest.raises(SessionConflictError):
        sessions.append("s1", "run-2", turn("q2"))
    assert [t.question for t in sessions.history("s1")] == ["q1"]


def test_sessions_are_separate(sessions):
    sessions.append("a", "run-1", turn("qa"))
    sessions.append("b", "run-1", turn("qb"))
    assert [t.question for t in sessions.history("a")] == ["qa"]
    assert [t.question for t in sessions.history("b")] == ["qb"]


def test_history_survives_reopening(tmp_path):
    path = tmp_path / "chat.sqlite"
    first = ChatSessions(path)
    first.append("s1", "run-1", turn("q1", NOT_FOUND))
    first.close()

    reopened = ChatSessions(path)
    [kept] = reopened.history("s1")
    reopened.close()

    assert kept.answer.text == NOT_FOUND and kept.created_at.tzinfo is not None


def test_delete_forgets_the_session_and_its_turns(sessions):
    sessions.append("s1", "run-1", turn("q1"))
    assert sessions.delete("s1") is True
    assert sessions.history("s1") == [] and sessions.report_of("s1") is None
    assert sessions.delete("s1") is False
    sessions.append("s1", "run-2", turn("q2"))  # the id can start over with another report


def test_concurrent_appends_get_distinct_numbers(sessions):
    numbers = []

    def add(i):
        numbers.append(sessions.append("s1", "run-1", turn(f"q{i}")))

    threads = [threading.Thread(target=add, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(numbers) == list(range(1, 21))
    assert len(sessions.history("s1")) == 20


def test_in_memory_store():
    store = ChatSessions(":memory:")
    store.append("s1", "run-1", turn("q1"))
    assert len(store.history("s1")) == 1
    store.close()


def test_from_settings_uses_chat_db(tmp_path):
    store = ChatSessions.from_settings(Settings(chat_db=tmp_path / "x" / "chat.sqlite"))
    store.append("s1", "run-1", turn("q1"))
    store.close()
    assert (tmp_path / "x" / "chat.sqlite").exists()


def test_chat_settings_defaults_and_bounds(monkeypatch):
    from pydantic import ValidationError

    settings = Settings()
    assert settings.chat_history_turns == 4
    assert settings.chat_db_path().name == "chat.sqlite"  # conftest points it at a temp file
    for bad in ("-1", "21"):
        monkeypatch.setenv("CHAT_HISTORY_TURNS", bad)
        with pytest.raises(ValidationError):
            Settings()
