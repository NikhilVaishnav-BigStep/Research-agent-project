"""Report chatbot: conversation memory and follow-up rewriting on top of grounded answers (T035).

    from kb.chat import chat
    from kb.sessions import ChatSessions

    sessions = ChatSessions.from_settings()
    reply = chat(thread_id, "How fast are EV sales growing?", sessions=sessions)
    reply.session_id, reply.answer.text, reply.answer.citations
    reply = chat(thread_id, "And in 2024?", sessions=sessions, session_id=reply.session_id)
    reply.standalone_question     # "How fast were EV sales growing in 2024?"

A turn:

1. The session (new if `session_id` is None) must belong to `report_id`
   (`SessionConflictError` otherwise).
2. With earlier turns, the question is rewritten into a standalone question from the
   last `CHAT_HISTORY_TURNS` turns (`rewrite_question`, prompt
   `prompts/rewrite_question.md`). The first question of a session is used as is, with
   no LLM call. The history shows each earlier turn's standalone question and answer
   (citation numbers removed, each capped at HISTORY_CHARS), tagged and escaped: it is
   user input and LLM output. If the rewrite comes back malformed or blank, the
   original question is used (logged); provider errors propagate.
3. The standalone question is answered from the report only (`kb.answer.answer_question`,
   T034): grounded with citations, or "I don't know".
4. The turn (question, standalone question, answer) is stored, so the next follow-up
   can refer to it. A failed turn stores nothing.
"""

import logging
import re
import uuid
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agents.research.prompting import escape_text, one_line
from core.config import PROJECT_ROOT, Settings, get_settings
from kb.answer import Answer, answer_question
from kb.sessions import ChatSessions, ChatTurn

logger = logging.getLogger(__name__)

PROMPT_PATH = PROJECT_ROOT / "prompts" / "rewrite_question.md"
HISTORY_CHARS = 600  # per question or answer in the rewrite prompt; bounds its size
MAX_QUESTION_CHARS = 500  # a rewritten question longer than this is cut
_NUMBER_MARKER = re.compile(r"\s*\[\d+(?:\s*,\s*\d+)*\]")


class StandaloneQuestion(BaseModel):
    """The rewritten question (structured output)."""

    question: str = Field(description="The latest question, rewritten to be understood without the conversation.")


class ChatReply(BaseModel):
    """One chat turn's result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    question: str
    standalone_question: str
    answer: Answer


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def _clip(text: str, limit: int = HISTORY_CHARS) -> str:
    text = one_line(text)
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def build_rewrite_prompt(question: str, history: Sequence[ChatTurn]) -> str:
    """User message: the earlier turns and the latest question, tagged and escaped."""
    turns = "\n".join(
        f'<turn n="{n}">\n<user>{escape_text(_clip(turn.standalone_question))}</user>\n'
        f"<assistant>{escape_text(_clip(_NUMBER_MARKER.sub('', turn.answer.text)))}</assistant>\n</turn>"
        for n, turn in enumerate(history, start=1)
    )
    return f"<history>\n{turns}\n</history>\n\n<question>{escape_text(one_line(question))}</question>"


def rewrite_question(
    question: str,
    history: Sequence[ChatTurn],
    *,
    llm: BaseChatModel | None,
    config: RunnableConfig | None = None,
) -> str:
    """The latest question as a standalone question (the question itself with no history).

    Falls back to the original question when the LLM's answer is malformed or blank;
    provider errors propagate.
    """
    if not history:
        return question
    if llm is None:
        raise ValueError("an LLM is needed to rewrite a follow-up question")
    messages = [SystemMessage(load_system_prompt()), HumanMessage(build_rewrite_prompt(question, history))]
    try:
        result = llm.with_structured_output(StandaloneQuestion).invoke(messages, config=config)
        if result is not None and not isinstance(result, StandaloneQuestion):
            result = StandaloneQuestion.model_validate(result)
    except (ValidationError, OutputParserException):
        logger.warning("Follow-up rewrite was malformed; answering the original question", exc_info=True)
        return question
    rewritten = one_line(result.question) if result is not None else ""
    if not rewritten:
        logger.warning("Follow-up rewrite was empty; answering the original question")
        return question
    return rewritten[:MAX_QUESTION_CHARS]


def chat(
    report_id: str,
    question: str,
    *,
    sessions: ChatSessions,
    session_id: str | None = None,
    llm: BaseChatModel | None = None,
    history_turns: int | None = None,
    settings: Settings | None = None,
    config: RunnableConfig | None = None,
    **answer_kwargs: Any,
) -> ChatReply:
    """Answer one chat turn about `report_id` (see module docstring).

    Args:
        report_id: The ingested report (`kb.store.ingest_report`).
        question: The user's question, possibly a follow-up.
        sessions: Where the conversation is kept.
        session_id: The conversation; None starts a new one (its id is in the reply).
        llm: Chat model for the rewrite and the answer (default `get_llm(temperature=0)`,
            created only when needed).
        history_turns: Earlier turns used for the rewrite (default `CHAT_HISTORY_TURNS`).
        settings: Settings to use instead of `get_settings()`.
        config: RunnableConfig for the LLM calls (e.g. `core.tracing.run_config("chat", ...)`).
        **answer_kwargs: `k`, `min_score`, `embeddings`, `client` for `answer_question`.

    Raises:
        ValueError: Blank question.
        SessionConflictError: The session belongs to another report.
        ReportNotIngestedError / EmbeddingsMismatchError: from retrieval.
        AnswerError: The answer LLM call was malformed.
    """
    if not question.strip():
        raise ValueError("question must not be empty")
    question = question.strip()
    settings = settings or get_settings()
    session_id = session_id or str(uuid.uuid4())
    sessions.check(session_id, report_id)

    turns = settings.chat_history_turns if history_turns is None else history_turns
    history = sessions.history(session_id, turns)
    if history and llm is None:
        from core.llm import get_llm  # here so importing this module needs no API key

        llm = get_llm(temperature=0)
    standalone = rewrite_question(question, history, llm=llm, config=config)
    answer = answer_question(report_id, standalone, llm=llm, config=config, settings=settings, **answer_kwargs)

    sessions.append(session_id, report_id, ChatTurn(question=question, standalone_question=standalone, answer=answer))
    return ChatReply(session_id=session_id, question=question, standalone_question=standalone, answer=answer)


__all__ = ["ChatReply", "StandaloneQuestion", "build_rewrite_prompt", "chat", "rewrite_question"]
