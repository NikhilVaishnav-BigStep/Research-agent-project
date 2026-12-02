"""Knowledge base and chat over finished research runs, for the API (T036).

    from api.kb import ReportKnowledgeBase

    kb = ReportKnowledgeBase(runs, sessions)      # or ReportKnowledgeBase.from_settings(runs)
    kb.ingest(thread_id)                          # IngestResult; run again to replace it
    reply = kb.chat(thread_id, "How fast are EV sales growing?")
    kb.chat(thread_id, "And in 2024?", session_id=reply.session_id)

A run's report is ingested only once the run has completed, and only its verified
sections (`ResearchRuns.verified_report`, the same rule as `compile_report`), so the
chatbot never answers from unchecked text. The report id in the knowledge base is the
run's thread_id. Chat turns are tagged for LangSmith as module `chatbot`, with the
session id as thread and the report topic as topic.

Errors (mapped by api/errors.py): unknown run -> RunNotFoundError; run not finished /
nothing verified -> RunConflictError; chat before ingest -> ReportNotIngestedError;
collection built with another embeddings model -> EmbeddingsMismatchError; session of
another report -> SessionConflictError; malformed LLM answer -> AnswerError; provider
failures -> ProviderError / ProviderRateLimitedError / ProviderAuthError. Logs use
named events with ids only (`kb.ingested`, `chat.answered`, `chat.failed`); question and
answer text are never logged.
"""

import logging
import uuid
from typing import TYPE_CHECKING, Any

from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel

from api.runs import ResearchRuns, provider_failure
from api.schemas import IngestResponse
from core.config import ConfigError
from core.tracing import run_config
from kb.answer import AnswerError
from kb.chat import ChatReply, chat
from kb.sessions import ChatSessions, SessionConflictError
from kb.store import KnowledgeBaseError, ingest_report

if TYPE_CHECKING:
    from chromadb.api import ClientAPI

logger = logging.getLogger(__name__)

# Our own errors pass through unchanged; only provider failures are mapped.
_OWN_ERRORS = (AnswerError, ConfigError, KnowledgeBaseError, SessionConflictError, ValueError)


class ReportKnowledgeBase:
    """Ingests finished runs' reports and answers chat questions about them."""

    def __init__(
        self,
        runs: ResearchRuns,
        sessions: ChatSessions,
        *,
        embeddings: Embeddings | None = None,
        client: "ClientAPI | None" = None,
        llm: BaseChatModel | None = None,
    ) -> None:
        """`embeddings`, `client` and `llm` default to the configured ones (tests inject fakes)."""
        self._runs = runs
        self._sessions = sessions
        self._kb_kwargs: dict[str, Any] = {k: v for k, v in (("embeddings", embeddings), ("client", client)) if v}
        self._llm = llm

    @classmethod
    def from_settings(cls, runs: ResearchRuns) -> "ReportKnowledgeBase":
        """Chat history in `CHAT_DB`; Chroma and embeddings from config."""
        return cls(runs, ChatSessions.from_settings())

    def close(self) -> None:
        self._sessions.close()

    def ingest(self, thread_id: str) -> IngestResponse:
        """Ingest the run's verified report, replacing any earlier version.

        Raises:
            RunNotFoundError, RunConflictError: see `ResearchRuns.verified_report`.
            ProviderError (and subclasses): the embeddings provider failed.
        """
        report = self._runs.verified_report(thread_id)
        try:
            result = ingest_report(report, thread_id, **self._kb_kwargs)
        except _OWN_ERRORS:
            raise
        except Exception as exc:
            mapped = provider_failure(exc)
            if mapped is None:
                raise
            logger.error("kb.ingest_failed thread_id=%s error_type=%s", thread_id, type(exc).__name__)
            raise mapped from exc
        logger.info(
            "kb.ingested thread_id=%s sections=%d chunks=%d", thread_id, len(report.sections), result.chunk_count
        )
        return IngestResponse(
            report_id=result.report_id,
            sections=len(report.sections),
            chunks=result.chunk_count,
            embeddings=result.embeddings,
        )

    def chat(self, thread_id: str, question: str, session_id: str | None = None) -> ChatReply:
        """Answer one chat turn about the run's ingested report (see `kb.chat.chat`).

        Raises:
            RunNotFoundError: unknown run.
            ReportNotIngestedError, EmbeddingsMismatchError, SessionConflictError, AnswerError.
            ProviderError (and subclasses): the LLM or embeddings provider failed.
        """
        topic = self._runs.topic(thread_id)
        session_id = session_id or str(uuid.uuid4())
        config = run_config("chatbot", topic=topic, thread_id=session_id)
        try:
            reply = chat(
                thread_id,
                question,
                sessions=self._sessions,
                session_id=session_id,
                llm=self._llm,
                config=config,
                **self._kb_kwargs,
            )
        except _OWN_ERRORS as exc:
            logger.info("chat.failed thread_id=%s session_id=%s error_type=%s", thread_id, session_id, type(exc).__name__)
            raise
        except Exception as exc:
            mapped = provider_failure(exc)
            logger.error(
                "chat.failed thread_id=%s session_id=%s error_type=%s",
                thread_id,
                session_id,
                type(exc).__name__,
                exc_info=mapped is None,
            )
            if mapped is None:
                raise
            raise mapped from exc
        logger.info(
            "chat.answered thread_id=%s session_id=%s status=%s citations=%d",
            thread_id,
            session_id,
            reply.answer.status,
            len(reply.answer.citations),
        )
        return reply


__all__ = ["ReportKnowledgeBase"]
