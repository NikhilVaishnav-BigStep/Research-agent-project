"""Search a report's knowledge base: top-k chunks above a minimum score (T033).

    from kb.retriever import ReportRetriever, retrieve

    hits = retrieve(thread_id, "How fast are EV sales growing?")  # k, min_score from config
    for chunk, score in hits:                                     # most relevant first
        chunk.section_title, chunk.source_urls, score

    retriever = ReportRetriever(report_id=thread_id, k=6)         # a LangChain retriever
    documents = retriever.invoke("...")                           # metadata has "score"

The score is the cosine similarity between the query and the chunk, clipped to [0, 1]:
`score = clamp(1 - d, 0, 1)` with `d` Chroma's cosine distance (`1 - cos`). 1 means the
same direction, 0 unrelated (or opposite). It is the same as LangChain's Chroma relevance
score for cosine collections, so thresholds carry over. A chunk is returned when
`score >= min_score`; an empty list means nothing in the report is close enough to the
question, which the chatbot should answer with "not in the knowledge base".

Default `RETRIEVER_MIN_SCORE=0.5` suits bge-small-en-v1.5, whose unrelated pairs score
about 0.25-0.45 and matching ones about 0.65-0.8. Another model needs its own threshold.
"""

from typing import TYPE_CHECKING, Any, NamedTuple

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.retrievers import BaseRetriever
from pydantic import ConfigDict

from core.config import Settings, get_settings
from kb.chunker import Chunk
from kb.embeddings import get_embeddings
from kb.store import EmbeddingsMismatchError, get_chroma_client, report_collection

if TYPE_CHECKING:
    from chromadb.api import ClientAPI


class ScoredChunk(NamedTuple):
    """A retrieved chunk and its relevance score (0-1, higher is closer)."""

    chunk: Chunk
    score: float

    def to_document(self) -> Document:
        """The chunk as a Document (see `Chunk.to_document`) with `score` in its metadata."""
        document = self.chunk.to_document()
        document.metadata["score"] = self.score
        return document


def relevance_score(distance: float) -> float:
    """Cosine distance (0-2) -> relevance score (0-1): cosine similarity, negatives as 0."""
    return min(1.0, max(0.0, 1.0 - distance))


def retrieve(
    report_id: str,
    query: str,
    *,
    k: int | None = None,
    min_score: float | None = None,
    embeddings: Embeddings | None = None,
    client: "ClientAPI | None" = None,
    settings: Settings | None = None,
) -> list[ScoredChunk]:
    """The report's chunks most relevant to `query`: at most `k`, each scoring at least
    `min_score`, most relevant first. May be empty.

    Args:
        report_id: The report, as given to `kb.store.ingest_report`.
        query: The question.
        k: Most chunks to return (default `RETRIEVER_K`), at least 1.
        min_score: Lowest score returned, 0-1 (default `RETRIEVER_MIN_SCORE`).
        embeddings: Model to embed the query with (default `get_embeddings()`); it must
            be the one the report was ingested with.
        client: Chroma client (default `get_chroma_client()` on `CHROMA_DIR`).
        settings: Settings to use instead of `get_settings()`.

    Raises:
        ValueError: Blank query or report_id, `k` < 1, or `min_score` outside 0-1.
        ReportNotIngestedError: The report was never ingested (or was deleted).
        EmbeddingsMismatchError: The report was ingested with another model.
    """
    if not query.strip():
        raise ValueError("query must not be empty")
    if k is None or min_score is None or embeddings is None or client is None:
        settings = settings or get_settings()
    k = settings.retriever_k if k is None else k
    min_score = settings.retriever_min_score if min_score is None else min_score
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    if not 0.0 <= min_score <= 1.0:
        raise ValueError(f"min_score must be between 0 and 1, got {min_score}")
    embeddings = embeddings or get_embeddings(settings=settings)
    client = client or get_chroma_client(settings)

    collection = report_collection(report_id, embeddings, client=client)
    count = collection.count()
    if count == 0:
        return []
    vector = embeddings.embed_query(query)
    dim = (collection.metadata or {}).get("embedding_dim")
    if dim is not None and len(vector) != dim:
        raise EmbeddingsMismatchError(
            f"report {report_id!r} holds {dim}-d vectors but the query embedding is {len(vector)}-d; "
            "ingest it again with the current model"
        )

    result = collection.query(
        query_embeddings=[vector],
        n_results=min(k, count),
        include=["documents", "metadatas", "distances"],
    )
    hits = [
        ScoredChunk(
            Chunk.from_document(Document(id=chunk_id, page_content=text, metadata=dict(metadata))),
            relevance_score(distance),
        )
        for chunk_id, text, metadata, distance in zip(
            result["ids"][0],
            result["documents"][0],
            result["metadatas"][0],
            result["distances"][0],
            strict=True,
        )
    ]
    hits = [hit for hit in hits if hit.score >= min_score]
    hits.sort(key=lambda hit: hit.score, reverse=True)  # stable: Chroma's order breaks ties
    return hits


class ReportRetriever(BaseRetriever):
    """`retrieve` as a LangChain retriever (a Runnable: `invoke`, `batch`, chains).

    Documents come back most relevant first, with the chunk metadata plus `score`.
    `k` / `min_score` left as None use the settings.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    report_id: str
    k: int | None = None
    min_score: float | None = None
    embeddings: Embeddings | None = None
    client: Any = None
    settings: Settings | None = None

    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> list[Document]:
        hits = retrieve(
            self.report_id,
            query,
            k=self.k,
            min_score=self.min_score,
            embeddings=self.embeddings,
            client=self.client,
            settings=self.settings,
        )
        return [hit.to_document() for hit in hits]


__all__ = ["ReportRetriever", "ScoredChunk", "relevance_score", "retrieve"]
