"""kb/embeddings.py: swappable embeddings behind LangChain's interface.

The local model is replaced by a fake, so no model is downloaded. One test runs the
real bge-small, but only when it is already in the Hugging Face cache (offline).
"""

import math

import pytest
from langchain_core.embeddings import Embeddings
from langchain_google_genai import GoogleGenerativeAIEmbeddings

from core.config import ConfigError, Settings
from kb import embeddings as emb_mod
from kb.embeddings import (
    BGE_QUERY_INSTRUCTION,
    SentenceTransformerEmbeddings,
    get_embeddings,
    query_instruction_for,
)

BGE = "BAAI/bge-small-en-v1.5"


class FakeModel:
    """Shaped like a SentenceTransformer: `encode` returns one vector per text."""

    def __init__(self):
        self.calls = []

    def encode(self, texts, **kwargs):
        self.calls.append((list(texts), kwargs))
        return [[float(len(t)), 1.0] for t in texts]


@pytest.fixture
def fake_model(monkeypatch):
    model = FakeModel()
    loads = []

    def load(name, device=None):
        loads.append(name)
        return model

    monkeypatch.setattr(emb_mod, "_load_model", load)
    model.loads = loads
    return model


@pytest.fixture
def settings():
    return Settings(google_api_key="google-test-key")


# ------------------------------------------------------------------ factory


def test_default_is_local_bge_small(settings, fake_model):
    embeddings = get_embeddings(settings=settings)

    assert isinstance(embeddings, Embeddings)
    assert isinstance(embeddings, SentenceTransformerEmbeddings)
    assert embeddings.model_name == BGE
    assert embeddings.query_instruction == BGE_QUERY_INSTRUCTION
    assert fake_model.loads == []  # nothing is loaded until it is used


def test_provider_and_model_come_from_config(monkeypatch, fake_model):
    monkeypatch.setenv("HF_EMBEDDINGS_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
    embeddings = get_embeddings()
    assert embeddings.model_name == "sentence-transformers/all-MiniLM-L6-v2"
    assert embeddings.query_instruction == ""  # not a BGE model


def test_switch_to_gemini_by_config(monkeypatch):
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "gemini")
    monkeypatch.setenv("GOOGLE_API_KEY", "google-test-key")

    embeddings = get_embeddings()

    assert isinstance(embeddings, GoogleGenerativeAIEmbeddings)
    assert embeddings.model.endswith("gemini-embedding-001")
    assert embeddings.google_api_key.get_secret_value() == "google-test-key"


def test_explicit_provider_and_model_override_config(settings):
    embeddings = get_embeddings("gemini", model="text-embedding-004", settings=settings)
    assert isinstance(embeddings, GoogleGenerativeAIEmbeddings)
    assert embeddings.model.endswith("text-embedding-004")


def test_gemini_without_key_is_a_config_error():
    with pytest.raises(ConfigError, match="GOOGLE_API_KEY"):
        get_embeddings("gemini", settings=Settings())


def test_unknown_provider_rejected(settings):
    with pytest.raises(ValueError, match="Unknown embeddings provider 'openai'"):
        get_embeddings("openai", settings=settings)  # type: ignore[arg-type]


def test_unknown_provider_in_env_is_a_validation_error(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "openai")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    "model, instruction",
    [
        (BGE, BGE_QUERY_INSTRUCTION),
        ("BAAI/bge-base-en", BGE_QUERY_INSTRUCTION),
        ("BAAI/bge-m3", ""),  # multilingual: no instruction
        ("sentence-transformers/all-MiniLM-L6-v2", ""),
    ],
)
def test_query_instruction_for(model, instruction):
    assert query_instruction_for(model) == instruction


# ------------------------------------------------------------------ local model


def test_documents_are_embedded_as_is_and_normalised(fake_model):
    embeddings = SentenceTransformerEmbeddings(BGE, query_instruction=BGE_QUERY_INSTRUCTION, batch_size=8)

    vectors = embeddings.embed_documents(["abc", "de"])

    assert vectors == [[3.0, 1.0], [2.0, 1.0]]
    [(texts, kwargs)] = fake_model.calls
    assert texts == ["abc", "de"]  # no instruction on documents
    assert kwargs["normalize_embeddings"] is True and kwargs["batch_size"] == 8
    assert fake_model.loads == [BGE]


def test_query_gets_the_instruction(fake_model):
    embeddings = SentenceTransformerEmbeddings(BGE, query_instruction=BGE_QUERY_INSTRUCTION)

    vector = embeddings.embed_query("EV sales")

    assert fake_model.calls[0][0] == [BGE_QUERY_INSTRUCTION + "EV sales"]
    assert vector == [float(len(BGE_QUERY_INSTRUCTION) + 8), 1.0]


def test_no_texts_means_no_model_call(fake_model):
    assert SentenceTransformerEmbeddings(BGE).embed_documents([]) == []
    assert fake_model.calls == [] and fake_model.loads == []


def test_numpy_output_becomes_plain_floats(monkeypatch):
    np = pytest.importorskip("numpy")

    class NumpyModel:
        def encode(self, texts, **kwargs):
            return np.ones((len(texts), 3), dtype=np.float32)

    monkeypatch.setattr(emb_mod, "_load_model", lambda name, device=None: NumpyModel())
    [vector] = SentenceTransformerEmbeddings(BGE).embed_documents(["a"])
    assert vector == [1.0, 1.0, 1.0] and all(type(x) is float for x in vector)


def test_bad_batch_size_rejected():
    with pytest.raises(ValueError, match="batch_size"):
        SentenceTransformerEmbeddings(BGE, batch_size=0)


def test_model_is_loaded_once_per_name(monkeypatch):
    import sentence_transformers

    created = []

    class FakeSentenceTransformer:
        def __init__(self, name, device=None):
            created.append(name)

    monkeypatch.setattr(sentence_transformers, "SentenceTransformer", FakeSentenceTransformer)
    emb_mod._cached_model.cache_clear()
    try:
        first = emb_mod._load_model(BGE)
        assert emb_mod._load_model(BGE) is first
        emb_mod._load_model("other/model")
        assert created == [BGE, "other/model"]
    finally:
        emb_mod._cached_model.cache_clear()  # don't leave fakes behind for other tests


# ------------------------------------------------------------------ real model (opt-in)


def _bge_is_cached() -> bool:
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return False
    return isinstance(try_to_load_from_cache(BGE, "config.json"), str)


@pytest.mark.skipif(not _bge_is_cached(), reason="bge-small not in the local Hugging Face cache")
def test_real_bge_small_ranks_the_relevant_chunk_first(monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")  # never download in tests
    emb_mod._cached_model.cache_clear()
    embeddings = get_embeddings("huggingface", settings=Settings())

    docs = embeddings.embed_documents(
        [
            "Market size\n\nElectric two-wheeler sales in India grew 40% in 2025 [S1].",
            "Recipes\n\nKnead the dough and let it rest for an hour [S2].",
        ]
    )
    query = embeddings.embed_query("How fast are EV scooter sales growing in India?")

    assert len(query) == 384
    assert math.isclose(sum(x * x for x in query), 1.0, rel_tol=1e-3)  # normalised
    scores = [sum(q * d for q, d in zip(query, doc)) for doc in docs]
    assert scores[0] > scores[1]


# ------------------------------------------------------------------ embeddings_id (T033)


def test_embeddings_id_names_provider_and_model(settings, fake_model):
    from langchain_core.embeddings import DeterministicFakeEmbedding

    from kb.embeddings import embeddings_id

    assert embeddings_id(get_embeddings(settings=settings)) == f"huggingface:{BGE}"
    assert embeddings_id(get_embeddings("gemini", settings=settings)) == "gemini:gemini-embedding-001"
    assert embeddings_id(DeterministicFakeEmbedding(size=4)) == "langchain_core.embeddings.fake.DeterministicFakeEmbedding"

    class Named(Embeddings):
        model = "tiny-v2"

        def embed_documents(self, texts):
            return []

        def embed_query(self, text):
            return []

    assert embeddings_id(Named()).endswith("Named:tiny-v2")
