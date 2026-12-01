"""kb/store.py: one Chroma collection per report, replaced on re-ingest, model recorded.

Offline: a keyword-count fake embeddings model (no download) and a Chroma directory
under pytest's tmp_path.
"""

import re

import pytest
from langchain_core.embeddings import Embeddings

from core.config import PROJECT_ROOT, Settings
from core.models import Claim, Report, Section, SectionStatus, Source
from kb import store
from kb.chunker import chunk_report
from kb.store import (
    STAGING_SUFFIX,
    EmbeddingsMismatchError,
    KnowledgeBaseError,
    ReportNotIngestedError,
    collection_name,
    delete_report,
    get_chroma_client,
    ingest_report,
    report_collection,
)

KEYWORDS = ("sales", "subsidy", "charging", "bread")


class KeywordEmbeddings(Embeddings):
    """Counts each keyword (one axis each) plus an "other" axis for texts with none,
    normalised: cosine similarities are exact and known in advance."""

    def __init__(self, model_name: str = "keywords-v1", extra_dims: int = 0):
        self.model_name = model_name
        self.extra_dims = extra_dims
        self.document_calls: list[list[str]] = []

    def _vector(self, text: str) -> list[float]:
        words = re.findall(r"[a-z]+", text.lower())
        counts = [float(words.count(k)) for k in KEYWORDS]
        vector = counts + [0.0 if any(counts) else 1.0] + [0.0] * self.extra_dims
        norm = sum(x * x for x in vector) ** 0.5
        return [x / norm for x in vector]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.document_calls.append(list(texts))
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


class FailingEmbeddings(KeywordEmbeddings):
    def embed_documents(self, texts):
        raise RuntimeError("embedding service down")


def src(n: int) -> Source:
    return Source(id=f"S{n}", url=f"https://example{n}.com/page", title=f"Source {n}")


def section(title: str, *claims: tuple[str, list[str]]) -> Section:
    return Section(
        title=title,
        claims=[Claim(text=text, source_ids=ids) for text, ids in claims],
        status=SectionStatus.VERIFIED,
    )


def make_report(*sections: Section, topic: str = "EV two-wheelers in India") -> Report:
    return Report(topic=topic, sections=list(sections), sources={s.id: s for s in (src(1), src(2), src(3))})


MARKET = section("Market", ("EV sales grew 40% in 2025 [S1].", ["S1"]))
POLICY = section("Policy", ("A subsidy cut prices [S2].", ["S2"]))
OUTLOOK = section("Outlook", ("Both sales and subsidy matter [S1][S3].", ["S1", "S3"]))


@pytest.fixture
def client(tmp_path):
    from chromadb.api.client import SharedSystemClient

    yield get_chroma_client(path=tmp_path / "chroma")
    SharedSystemClient.clear_system_cache()  # close it; each test gets its own directory


@pytest.fixture
def embeddings():
    return KeywordEmbeddings()


def stored_ids(client, report_id):
    return sorted(client.get_collection(collection_name(report_id)).get()["ids"])


# ------------------------------------------------------------------ naming


def test_collection_name_is_deterministic_and_unique():
    tid = "3f2a8c1e-7b4d-4e2a-9c1f-0a1b2c3d4e5f"
    assert collection_name(tid) == collection_name(tid)
    assert collection_name(tid).startswith("report-3f2a8c1e-7b4d-4e2a-9c1f-0a1b2c3d4e5f-")
    # Sanitising alone would merge these; the hash keeps them apart.
    assert len({collection_name(x) for x in ("a b", "a-b", "a/b", "a_b", "A b")}) == 5


@pytest.mark.parametrize(
    "report_id",
    ["x", "1.2.3.4", "a..b", "..", "-lead", "trail-", "  spaced id  ", "ünïcødé 报告", "#/?", "y" * 600],
)
def test_collection_name_is_always_valid_for_chroma(client, report_id):
    name = collection_name(report_id)
    assert 3 <= len(name) <= 512 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]", name)
    assert ".." not in name
    client.create_collection(name)  # Chroma accepts it
    client.create_collection(name + STAGING_SUFFIX)  # and its staging name


@pytest.mark.parametrize("report_id", ["", "   "])
def test_blank_report_id_rejected(report_id):
    with pytest.raises(ValueError, match="report_id"):
        collection_name(report_id)


# ------------------------------------------------------------------ ingest


def test_ingest_stores_every_chunk_with_its_metadata(client, embeddings):
    report = make_report(MARKET, POLICY)

    result = ingest_report(report, "run-1", embeddings=embeddings, client=client)

    assert result.collection == collection_name("run-1")
    assert result.chunk_count == 2 and result.embeddings.endswith("KeywordEmbeddings:keywords-v1")
    got = client.get_collection(result.collection).get(include=["documents", "metadatas"])
    expected = {c.id: c for c in chunk_report(report)}
    assert sorted(got["ids"]) == sorted(expected) == ["market#0", "policy#0"]
    for chunk_id, text, meta in zip(got["ids"], got["documents"], got["metadatas"]):
        chunk = expected[chunk_id]
        assert text == chunk.text
        assert meta == chunk.to_document().metadata  # section id/title, source ids and URLs


def test_collection_records_model_dimension_and_cosine_space(client, embeddings):
    ingest_report(make_report(MARKET), "run-1", embeddings=embeddings, client=client)

    collection = client.get_collection(collection_name("run-1"))

    assert collection.metadata["report_id"] == "run-1"
    assert collection.metadata["embeddings"].endswith("KeywordEmbeddings:keywords-v1")
    assert collection.metadata["embedding_dim"] == len(KEYWORDS) + 1
    assert collection.metadata["chunk_count"] == 1
    assert collection.configuration_json["hnsw"]["space"] == "cosine"


def test_one_collection_per_report(client, embeddings):
    ingest_report(make_report(MARKET), "run-a", embeddings=embeddings, client=client)
    ingest_report(make_report(POLICY), "run-b", embeddings=embeddings, client=client)

    assert stored_ids(client, "run-a") == ["market#0"]
    assert stored_ids(client, "run-b") == ["policy#0"]
    assert sorted(c.name for c in client.list_collections()) == sorted(
        [collection_name("run-a"), collection_name("run-b")]
    )


def test_reingest_replaces_the_old_version(client, embeddings):
    ingest_report(make_report(MARKET, POLICY, OUTLOOK), "run-1", embeddings=embeddings, client=client)
    edited_market = section("Market", ("EV sales doubled [S1].", ["S1"]))

    result = ingest_report(make_report(edited_market, OUTLOOK), "run-1", embeddings=embeddings, client=client)

    assert result.chunk_count == 2
    got = client.get_collection(collection_name("run-1")).get()
    assert sorted(got["ids"]) == ["market#0", "outlook#0"]  # the removed section's chunk is gone
    assert "Market\n\nEV sales doubled [S1]." in got["documents"]  # the edited one is new
    assert [c.name for c in client.list_collections()] == [collection_name("run-1")]  # no staging left


def test_failed_embedding_leaves_the_old_version(client, embeddings):
    ingest_report(make_report(MARKET), "run-1", embeddings=embeddings, client=client)

    with pytest.raises(RuntimeError, match="embedding service down"):
        ingest_report(make_report(POLICY), "run-1", embeddings=FailingEmbeddings(), client=client)

    assert stored_ids(client, "run-1") == ["market#0"]


def test_failed_write_drops_staging_and_keeps_the_old_version(client, embeddings, monkeypatch):
    ingest_report(make_report(MARKET), "run-1", embeddings=embeddings, client=client)

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(store, "_add_in_batches", broken)
    with pytest.raises(OSError, match="disk full"):
        ingest_report(make_report(POLICY), "run-1", embeddings=embeddings, client=client)

    assert stored_ids(client, "run-1") == ["market#0"]
    assert [c.name for c in client.list_collections()] == [collection_name("run-1")]


def test_leftover_staging_collection_is_replaced(client, embeddings):
    client.create_collection(collection_name("run-1") + STAGING_SUFFIX).add(ids=["junk"], embeddings=[[1.0, 0.0]])

    ingest_report(make_report(MARKET), "run-1", embeddings=embeddings, client=client)

    assert stored_ids(client, "run-1") == ["market#0"]
    assert [c.name for c in client.list_collections()] == [collection_name("run-1")]


@pytest.mark.parametrize("vectors", [[], [[1.0], [1.0, 0.0]]])
def test_bad_vectors_are_rejected_before_writing(client, vectors):
    class Bad(KeywordEmbeddings):
        def embed_documents(self, texts):
            return vectors

    with pytest.raises(KnowledgeBaseError, match="vectors"):
        ingest_report(make_report(MARKET, POLICY), "run-1", embeddings=Bad(), client=client)
    assert client.list_collections() == []


def test_report_without_claims_gives_an_empty_collection(client, embeddings):
    result = ingest_report(make_report(section("Empty")), "run-1", embeddings=embeddings, client=client)

    assert result.chunk_count == 0
    assert embeddings.document_calls == []  # nothing to embed
    assert client.get_collection(collection_name("run-1")).count() == 0


def test_large_reports_are_added_in_batches(client, embeddings, monkeypatch):
    sections = [section(f"Part {i}", (f"Sales point {i} [S1].", ["S1"])) for i in range(7)]
    monkeypatch.setattr(client, "get_max_batch_size", lambda: 3)
    calls = []
    original = store._add_in_batches

    def spy(collection, chunks, vectors, batch_size):
        calls.append(batch_size)
        original(collection, chunks, vectors, batch_size)

    monkeypatch.setattr(store, "_add_in_batches", spy)
    ingest_report(make_report(*sections), "run-1", embeddings=embeddings, client=client)

    assert calls == [3]
    assert len(stored_ids(client, "run-1")) == 7


def test_ingest_uses_configured_dir_and_embeddings(monkeypatch, tmp_path):
    from chromadb.api.client import SharedSystemClient

    fake = KeywordEmbeddings()
    monkeypatch.setattr(store, "get_embeddings", lambda settings=None: fake)

    result = ingest_report(make_report(MARKET), "run-1")  # CHROMA_DIR = tmp_path/chroma (conftest)

    assert fake.document_calls and result.chunk_count == 1
    assert (tmp_path / "chroma" / "chroma.sqlite3").exists()
    SharedSystemClient.clear_system_cache()


def test_client_has_telemetry_off(client):
    assert client.get_settings().anonymized_telemetry is False


# ------------------------------------------------------------------ delete / guard


def test_delete_report(client, embeddings):
    ingest_report(make_report(MARKET), "run-1", embeddings=embeddings, client=client)
    ingest_report(make_report(POLICY), "run-2", embeddings=embeddings, client=client)

    assert delete_report("run-1", client=client) is True
    assert delete_report("run-1", client=client) is False
    assert [c.name for c in client.list_collections()] == [collection_name("run-2")]


def test_report_collection_unknown_report(client, embeddings):
    with pytest.raises(ReportNotIngestedError, match="ingest it first"):
        report_collection("never", embeddings, client=client)


def test_report_collection_rejects_another_model(client, embeddings):
    ingest_report(make_report(MARKET), "run-1", embeddings=embeddings, client=client)

    with pytest.raises(EmbeddingsMismatchError, match="keywords-v1.*keywords-v2"):
        report_collection("run-1", KeywordEmbeddings("keywords-v2"), client=client)


def test_reingest_with_another_model_rebuilds(client, embeddings):
    ingest_report(make_report(MARKET), "run-1", embeddings=embeddings, client=client)
    v2 = KeywordEmbeddings("keywords-v2", extra_dims=2)

    ingest_report(make_report(MARKET), "run-1", embeddings=v2, client=client)

    collection = report_collection("run-1", v2, client=client)
    assert collection.metadata["embedding_dim"] == len(KEYWORDS) + 3
    with pytest.raises(EmbeddingsMismatchError):
        report_collection("run-1", embeddings, client=client)


# ------------------------------------------------------------------ settings


def test_settings_defaults(monkeypatch):
    for name in ("CHROMA_DIR", "RETRIEVER_K", "RETRIEVER_MIN_SCORE"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings()
    assert settings.chroma_dir_path() == PROJECT_ROOT / "data" / "chroma"
    assert (settings.retriever_k, settings.retriever_min_score) == (4, 0.5)


def test_settings_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CHROMA_DIR", "data/other-kb")
    monkeypatch.setenv("RETRIEVER_K", "8")
    monkeypatch.setenv("RETRIEVER_MIN_SCORE", "0.35")
    settings = Settings()
    assert settings.chroma_dir_path() == PROJECT_ROOT / "data" / "other-kb"
    assert (settings.retriever_k, settings.retriever_min_score) == (8, 0.35)
    assert Settings(chroma_dir=tmp_path).chroma_dir_path() == tmp_path
    assert Settings(chroma_dir="").chroma_dir_path() == PROJECT_ROOT / "data" / "chroma"


@pytest.mark.parametrize(
    "name, value",
    [("RETRIEVER_K", "0"), ("RETRIEVER_K", "51"), ("RETRIEVER_K", "many"),
     ("RETRIEVER_MIN_SCORE", "-0.1"), ("RETRIEVER_MIN_SCORE", "1.5"), ("RETRIEVER_MIN_SCORE", "high")],
)
def test_settings_are_validated(monkeypatch, name, value):
    from pydantic import ValidationError

    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings()


def test_default_chroma_dir_is_git_ignored():
    import subprocess

    probe = PROJECT_ROOT / "data" / "chroma" / "chroma.sqlite3"
    result = subprocess.run(["git", "check-ignore", "-q", str(probe)], cwd=PROJECT_ROOT)
    assert result.returncode == 0, "data/chroma/ must be git-ignored"
    hnsw = PROJECT_ROOT / "data" / "chroma" / "some-uuid" / "data_level0.bin"
    assert subprocess.run(["git", "check-ignore", "-q", str(hnsw)], cwd=PROJECT_ROOT).returncode == 0
