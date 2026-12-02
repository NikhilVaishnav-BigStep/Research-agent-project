"""kb/retriever.py: top-k chunks above a minimum cosine score, most relevant first. Offline.

`KeywordEmbeddings` (from test_store) gives one axis per keyword, so the scores are
known: a query for "sales" scores 1.0 against Market (only "sales"), 0.707 against
Outlook ("sales" and "subsidy") and 0.0 against Policy (only "subsidy").
"""

import math

import pytest
from langchain_core.documents import Document

from kb.retriever import ReportRetriever, ScoredChunk, relevance_score, retrieve
from kb.store import EmbeddingsMismatchError, ReportNotIngestedError, ingest_report
from kb import retriever as retriever_mod
from tests.test_store import MARKET, OUTLOOK, POLICY, KeywordEmbeddings, make_report, section

HALF = 1 / math.sqrt(2)


@pytest.fixture
def client(tmp_path):
    from chromadb.api.client import SharedSystemClient

    from kb.store import get_chroma_client

    yield get_chroma_client(path=tmp_path / "chroma")
    SharedSystemClient.clear_system_cache()


@pytest.fixture
def embeddings():
    return KeywordEmbeddings()


@pytest.fixture
def ingested(client, embeddings):
    ingest_report(make_report(MARKET, POLICY, OUTLOOK), "run-1", embeddings=embeddings, client=client)
    return client


def ask(client, embeddings, query, **kwargs):
    return retrieve("run-1", query, embeddings=embeddings, client=client, **kwargs)


def ranked(hits):
    return [(hit.chunk.id, round(hit.score, 3)) for hit in hits]


# ------------------------------------------------------------------ scores


@pytest.mark.parametrize(
    "distance, score", [(0.0, 1.0), (0.25, 0.75), (1.0, 0.0), (1.5, 0.0), (2.0, 0.0), (-1e-7, 1.0)]
)
def test_relevance_score_is_clipped_cosine_similarity(distance, score):
    assert relevance_score(distance) == pytest.approx(score)


def test_hits_are_ranked_with_cosine_scores(ingested, embeddings):
    hits = ask(ingested, embeddings, "sales", k=3, min_score=0.0)

    assert ranked(hits) == [("market#0", 1.0), ("outlook#0", round(HALF, 3)), ("policy#0", 0.0)]
    assert all(isinstance(hit, ScoredChunk) for hit in hits)


def test_k_is_honoured(ingested, embeddings):
    assert ranked(ask(ingested, embeddings, "sales", k=1, min_score=0.0)) == [("market#0", 1.0)]
    assert len(ask(ingested, embeddings, "sales", k=2, min_score=0.0)) == 2
    assert len(ask(ingested, embeddings, "sales", k=50, min_score=0.0)) == 3  # more than stored


def test_min_score_filters(ingested, embeddings):
    assert ranked(ask(ingested, embeddings, "sales", k=3, min_score=0.9)) == [("market#0", 1.0)]
    assert [h.chunk.id for h in ask(ingested, embeddings, "sales", k=3, min_score=0.5)] == [
        "market#0",
        "outlook#0",
    ]
    assert [h.chunk.id for h in ask(ingested, embeddings, "sales", k=3, min_score=HALF - 1e-6)] == [
        "market#0",
        "outlook#0",
    ]  # the threshold is inclusive


def test_nothing_above_threshold_returns_empty(ingested, embeddings):
    assert ask(ingested, embeddings, "how do I bake bread", k=3, min_score=0.1) == []
    assert ask(ingested, embeddings, "who won the world cup", k=3, min_score=0.1) == []


def test_defaults_come_from_settings(ingested, embeddings, monkeypatch):
    monkeypatch.setenv("RETRIEVER_K", "1")
    monkeypatch.setenv("RETRIEVER_MIN_SCORE", "0.0")
    assert ranked(ask(ingested, embeddings, "subsidy")) == [("policy#0", 1.0)]

    monkeypatch.setenv("RETRIEVER_K", "3")
    monkeypatch.setenv("RETRIEVER_MIN_SCORE", "0.9")
    from core.config import get_settings

    get_settings.cache_clear()
    assert ranked(ask(ingested, embeddings, "subsidy")) == [("policy#0", 1.0)]  # Outlook (0.707) cut


def test_builtin_defaults_k4_min_half(client, embeddings):
    sections = [section(f"Part {i}", (f"Sales note {i} [S1].", ["S1"])) for i in range(6)]
    ingest_report(make_report(*sections, POLICY), "run-1", embeddings=embeddings, client=client)

    hits = ask(client, embeddings, "sales")

    assert len(hits) == 4 and all(h.score == pytest.approx(1.0) for h in hits)


# ------------------------------------------------------------------ chunks back


def test_hits_round_trip_to_chunks(ingested, embeddings):
    [hit] = ask(ingested, embeddings, "subsidy", k=1, min_score=0.0)

    from kb.chunker import chunk_report

    expected = {c.id: c for c in chunk_report(make_report(MARKET, POLICY, OUTLOOK))}["policy#0"]
    assert hit.chunk == expected
    assert (hit.chunk.section_id, hit.chunk.section_title) == ("policy", "Policy")
    assert hit.chunk.source_ids == ["S2"] and hit.chunk.source_urls == ["https://example2.com/page"]


def test_reports_do_not_mix(ingested, embeddings):
    bakery = make_report(section("Bakery", ("Fresh bread daily [S3].", ["S3"])))
    ingest_report(bakery, "run-2", embeddings=embeddings, client=ingested)

    assert ask(ingested, embeddings, "bread", k=5, min_score=0.5) == []  # run-1 has no bread
    hits = retrieve("run-2", "bread", k=5, min_score=0.0, embeddings=embeddings, client=ingested)
    assert [h.chunk.id for h in hits] == ["bakery#0"]


def test_reingest_removes_old_chunks_from_results(ingested, embeddings):
    ingest_report(make_report(MARKET), "run-1", embeddings=embeddings, client=ingested)

    assert [h.chunk.id for h in ask(ingested, embeddings, "subsidy", k=5, min_score=0.0)] == ["market#0"]


def test_empty_collection_returns_empty(client, embeddings):
    ingest_report(make_report(section("Empty")), "run-1", embeddings=embeddings, client=client)
    assert ask(client, embeddings, "sales", min_score=0.0) == []


# ------------------------------------------------------------------ errors


def test_unknown_report(client, embeddings):
    with pytest.raises(ReportNotIngestedError):
        ask(client, embeddings, "sales")


def test_other_model_is_refused(ingested):
    with pytest.raises(EmbeddingsMismatchError, match="ingest it again"):
        ask(ingested, KeywordEmbeddings("keywords-v2"), "sales")


def test_other_dimension_is_refused(ingested):
    # Same model name, different vector size (e.g. a model with a configurable size).
    with pytest.raises(EmbeddingsMismatchError, match="5-d vectors but the query embedding is 8-d"):
        ask(ingested, KeywordEmbeddings(extra_dims=3), "sales")


@pytest.mark.parametrize(
    "query, kwargs, message",
    [("  ", {}, "query"), ("sales", {"k": 0}, "k must be"), ("sales", {"min_score": 1.1}, "min_score"),
     ("sales", {"min_score": -0.1}, "min_score")],
)
def test_bad_arguments(ingested, embeddings, query, kwargs, message):
    with pytest.raises(ValueError, match=message):
        ask(ingested, embeddings, query, **kwargs)


def test_uses_configured_embeddings_and_dir(monkeypatch, embeddings):
    from chromadb.api.client import SharedSystemClient

    from kb import store

    monkeypatch.setattr(store, "get_embeddings", lambda settings=None: embeddings)
    monkeypatch.setattr(retriever_mod, "get_embeddings", lambda settings=None: embeddings)
    ingest_report(make_report(MARKET), "run-1")  # CHROMA_DIR from conftest

    assert [h.chunk.id for h in retrieve("run-1", "sales")] == ["market#0"]
    SharedSystemClient.clear_system_cache()


# ------------------------------------------------------------------ LangChain retriever


def test_report_retriever_returns_documents_with_scores(ingested, embeddings):
    retriever = ReportRetriever(report_id="run-1", k=2, min_score=0.0, embeddings=embeddings, client=ingested)

    documents = retriever.invoke("sales")

    assert [d.id for d in documents] == ["market#0", "outlook#0"]
    assert all(isinstance(d, Document) for d in documents)
    assert documents[0].metadata["score"] == pytest.approx(1.0)
    assert documents[0].metadata["section_title"] == "Market"
    assert documents[1].metadata["source_urls"] == '["https://example1.com/page", "https://example3.com/page"]'


def test_report_retriever_empty_when_nothing_relevant(ingested, embeddings):
    retriever = ReportRetriever(report_id="run-1", min_score=0.5, embeddings=embeddings, client=ingested)
    assert retriever.invoke("bread") == []


# ------------------------------------------------------------------ real model (opt-in)


def _bge_is_cached() -> bool:
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return False
    return isinstance(try_to_load_from_cache("BAAI/bge-small-en-v1.5", "config.json"), str)


@pytest.mark.skipif(not _bge_is_cached(), reason="bge-small not in the local Hugging Face cache")
def test_real_bge_small_with_default_threshold(client, monkeypatch):
    """The default RETRIEVER_MIN_SCORE (0.5) keeps the matching chunk and drops
    off-topic questions with the default model."""
    from core.config import Settings
    from kb import embeddings as emb_mod
    from kb.embeddings import get_embeddings

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")  # never download in tests
    emb_mod._cached_model.cache_clear()
    bge = get_embeddings("huggingface", settings=Settings())
    report = make_report(
        section("Market size", ("Electric two-wheeler sales in India grew 40% in 2025 [S1].", ["S1"])),
        section("Government policy", ("The FAME-II subsidy cut electric scooter prices by up to 15% [S2].", ["S2"])),
    )
    ingest_report(report, "run-1", embeddings=bge, client=client)

    hits = retrieve("run-1", "How fast are EV scooter sales growing in India?", embeddings=bge, client=client)
    assert hits and hits[0].chunk.section_id == "market-size"
    assert retrieve("run-1", "Who won the 2022 football world cup?", embeddings=bge, client=client) == []
