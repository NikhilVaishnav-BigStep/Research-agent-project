"""Chroma vector store for the knowledge base: one collection per report (T033).

    from kb.store import delete_report, ingest_report

    result = ingest_report(report, report_id=thread_id)  # chunk, embed, store
    result.collection, result.chunk_count
    delete_report(thread_id)                             # True if there was one

Search it with `kb.retriever.retrieve` (or `ReportRetriever`).

Rules:

* **One collection per report**, named `collection_name(report_id)`: a readable,
  Chroma-safe slug of the id plus a hash of the raw id, so the name is deterministic,
  always valid and two ids never share a collection.
* **Re-ingesting replaces the old version.** Every chunk is embedded first, in memory;
  then a staging collection is filled, the old collection deleted and the staging one
  renamed into its place. If embedding fails nothing in Chroma has changed; if writing
  fails the staging collection is dropped and the old version stays. Only a crash in
  the moment between delete and rename leaves no collection (ingest again).
* **Cosine space**, so `kb.retriever` can turn distances into a 0-1 score.
* **The embeddings model is recorded** in the collection metadata (`embeddings`,
  `embedding_dim`). Searching with another model raises `EmbeddingsMismatchError`;
  ingesting with another model simply rebuilds the collection with it.
* Chunk ids (`<section_id>#<n>`) and the chunk metadata (section id and title, source
  ids and URLs) are stored as they are, so a hit becomes a `Chunk` again.
* Chroma's anonymized telemetry is switched off on every client we create.

Chroma is imported lazily: importing this module doesn't load it.
"""

import hashlib
import logging
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from langchain_core.embeddings import Embeddings

from core.config import Settings, get_settings
from core.models import Report
from kb.chunker import DEFAULT_MAX_CHARS, Chunk, chunk_report
from kb.embeddings import embeddings_id, get_embeddings

if TYPE_CHECKING:
    from chromadb.api import ClientAPI
    from chromadb.api.models.Collection import Collection

logger = logging.getLogger(__name__)

KB_SCHEMA_VERSION = 1
STAGING_SUFFIX = ".staging"
_COLLECTION_PREFIX = "report-"
_MAX_SLUG = 48
_HNSW_CONFIG = {"hnsw": {"space": "cosine"}}

# One ingest/delete at a time in this process, so two ingests of the same report can't
# share a staging collection. Embedding happens outside it. (One API worker: CLAUDE.md.)
_write_lock = threading.Lock()


class KnowledgeBaseError(RuntimeError):
    """The knowledge base can't do what was asked (see the message)."""


class ReportNotIngestedError(KnowledgeBaseError, LookupError):
    """No collection exists for this report: ingest it first."""


class EmbeddingsMismatchError(KnowledgeBaseError):
    """The report's collection was built with a different embeddings model."""


@dataclass(frozen=True)
class IngestResult:
    """What `ingest_report` stored."""

    report_id: str
    collection: str
    chunk_count: int
    embeddings: str  # `kb.embeddings.embeddings_id` of the model used


def collection_name(report_id: str) -> str:
    """The Chroma collection name for `report_id` (e.g. the API's thread_id).

    `report-<slug>-<12 hex of sha1(report_id)>`: the slug keeps letters, digits, `_` and
    `-` (other runs of characters become `-`, at most 48 kept), the hash makes it unique.
    Always within Chroma's rules (3-512 characters from [a-zA-Z0-9._-], alphanumeric at
    both ends, no `..`, not an IP address).

    Raises:
        ValueError: `report_id` is empty or blank.
    """
    if not isinstance(report_id, str) or not report_id.strip():
        raise ValueError("report_id must be a non-empty string")
    digest = hashlib.sha1(report_id.encode("utf-8")).hexdigest()[:12]
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", report_id).strip("-_")[:_MAX_SLUG].strip("-_")
    return f"{_COLLECTION_PREFIX}{slug}-{digest}" if slug else f"{_COLLECTION_PREFIX}{digest}"


def get_chroma_client(settings: Settings | None = None, *, path: str | Path | None = None) -> "ClientAPI":
    """A persistent Chroma client on `path` (default `CHROMA_DIR`), telemetry off."""
    import chromadb  # lazy: a heavy import
    from chromadb.config import Settings as ChromaSettings

    if path is None:
        path = (settings or get_settings()).chroma_dir_path()
    return chromadb.PersistentClient(path=str(path), settings=ChromaSettings(anonymized_telemetry=False))


def _get_collection(client: "ClientAPI", name: str) -> "Collection | None":
    from chromadb.errors import NotFoundError

    try:
        # No embedding function: we always pass vectors (and never load Chroma's default model).
        return client.get_collection(name, embedding_function=None)
    except NotFoundError:
        return None


def _delete_if_exists(client: "ClientAPI", name: str) -> bool:
    from chromadb.errors import NotFoundError

    try:
        client.delete_collection(name)
    except NotFoundError:
        return False
    return True


def _add_in_batches(
    collection: "Collection", chunks: Sequence[Chunk], vectors: Sequence[Sequence[float]], batch_size: int
) -> None:
    for start in range(0, len(chunks), batch_size):
        batch = chunks[start : start + batch_size]
        documents = [chunk.to_document() for chunk in batch]
        collection.add(
            ids=[chunk.id for chunk in batch],
            embeddings=[list(v) for v in vectors[start : start + batch_size]],
            documents=[d.page_content for d in documents],
            metadatas=[d.metadata for d in documents],
        )


def ingest_report(
    report: Report,
    report_id: str,
    *,
    embeddings: Embeddings | None = None,
    client: "ClientAPI | None" = None,
    settings: Settings | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> IngestResult:
    """Chunk, embed and store `report` as the collection for `report_id`, replacing any
    earlier version of it (no chunk of the old version is left).

    A report without claims gives an empty collection: it counts as ingested and every
    search finds nothing.

    Args:
        report: The report to ingest.
        report_id: Its id, e.g. the research run's thread_id.
        embeddings: Model to embed with (default `get_embeddings()`).
        client: Chroma client (default `get_chroma_client()` on `CHROMA_DIR`).
        settings: Settings to use instead of `get_settings()`.
        max_chars: Chunk size, passed to `chunk_report`.

    Raises:
        ValueError: Blank `report_id`, or the chunker rejects the report.
        KnowledgeBaseError: The embeddings model returned the wrong number of vectors or
            vectors of different sizes. Nothing was changed.
        Exception: Whatever the embeddings model or Chroma raised. The old version, if
            any, is still in place.
    """
    name = collection_name(report_id)
    if embeddings is None or client is None:
        settings = settings or get_settings()
    embeddings = embeddings or get_embeddings(settings=settings)
    client = client or get_chroma_client(settings)
    model = embeddings_id(embeddings)

    chunks = chunk_report(report, max_chars=max_chars)
    vectors = embeddings.embed_documents([chunk.text for chunk in chunks]) if chunks else []
    if len(vectors) != len(chunks):
        raise KnowledgeBaseError(f"{model} returned {len(vectors)} vectors for {len(chunks)} chunks")
    dims = {len(v) for v in vectors}
    if len(dims) > 1 or 0 in dims:
        raise KnowledgeBaseError(f"{model} returned vectors of sizes {sorted(dims)}")

    metadata: dict[str, Any] = {
        "kb_schema": KB_SCHEMA_VERSION,
        "report_id": report_id,
        "embeddings": model,
        "chunk_count": len(chunks),
        "ingested_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if dims:
        metadata["embedding_dim"] = dims.pop()

    staging = name + STAGING_SUFFIX
    with _write_lock:
        old = _get_collection(client, name)
        previous = (old.metadata or {}).get("embeddings") if old is not None else None
        if previous is not None and previous != model:  # a model switch: rebuild with the new one
            logger.info("kb.rebuild report_id=%s from=%s to=%s", report_id, previous, model)
        _delete_if_exists(client, staging)  # left over from a crashed ingest
        try:
            collection = client.create_collection(
                staging, configuration=_HNSW_CONFIG, metadata=metadata, embedding_function=None
            )
            _add_in_batches(collection, chunks, vectors, client.get_max_batch_size())
        except BaseException:
            _delete_if_exists(client, staging)
            logger.exception("kb.ingest_failed report_id=%s", report_id)
            raise
        _delete_if_exists(client, name)
        collection.modify(name=name)

    logger.info(
        "kb.ingested report_id=%s collection=%s chunks=%d embeddings=%s", report_id, name, len(chunks), model
    )
    return IngestResult(report_id=report_id, collection=name, chunk_count=len(chunks), embeddings=model)


def delete_report(
    report_id: str, *, client: "ClientAPI | None" = None, settings: Settings | None = None
) -> bool:
    """Delete the report's collection. Returns False if it had none."""
    name = collection_name(report_id)
    client = client or get_chroma_client(settings)
    with _write_lock:
        deleted = _delete_if_exists(client, name)
        _delete_if_exists(client, name + STAGING_SUFFIX)
    return deleted


def report_collection(report_id: str, embeddings: Embeddings, *, client: "ClientAPI") -> "Collection":
    """The report's collection, checked against the embeddings model about to search it.

    Raises:
        ReportNotIngestedError: The report has no collection.
        EmbeddingsMismatchError: It was built with another model (re-ingest the report).
    """
    collection = _get_collection(client, collection_name(report_id))
    if collection is None:
        raise ReportNotIngestedError(f"report {report_id!r} is not in the knowledge base; ingest it first")
    built_with = (collection.metadata or {}).get("embeddings")
    model = embeddings_id(embeddings)
    if built_with != model:
        raise EmbeddingsMismatchError(
            f"report {report_id!r} was ingested with embeddings {built_with!r}, not {model!r}; "
            "ingest it again with the current model"
        )
    return collection


__all__ = [
    "KB_SCHEMA_VERSION",
    "EmbeddingsMismatchError",
    "IngestResult",
    "KnowledgeBaseError",
    "ReportNotIngestedError",
    "collection_name",
    "delete_report",
    "get_chroma_client",
    "ingest_report",
    "report_collection",
]
