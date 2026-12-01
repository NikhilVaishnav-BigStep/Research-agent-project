"""Swappable text embeddings for the knowledge base (T032).

    from kb.embeddings import get_embeddings

    embeddings = get_embeddings()                       # provider + model from config
    embeddings.embed_documents(["chunk one", "chunk two"])  # list[list[float]]
    embeddings.embed_query("What drives EV sales?")      # list[float]

Everything downstream (vector store, retriever, chatbot) depends only on LangChain's
`Embeddings` interface, so switching model or provider is a config change
(`EMBEDDINGS_PROVIDER`, `HF_EMBEDDINGS_MODEL`, `GEMINI_EMBEDDINGS_MODEL`), not a code
change. Vectors from different models live in different spaces: after switching, the
knowledge base has to be built again with the new model.

Default: `BAAI/bge-small-en-v1.5` through sentence-transformers. It runs locally (no
key, no quota), gives 384-dimensional vectors and reads up to 512 tokens. The model is
downloaded from the Hugging Face Hub on first use (about 130 MB) and cached there.
BGE English models were trained with an instruction in front of short queries, so
queries get it and documents don't. Vectors are L2-normalised, so cosine similarity
and dot product rank the same.

To add a provider: add it to `EmbeddingsProvider` and `Settings` in core/config.py,
write a `_build_<name>(model, settings)` function below and register it in `_BUILDERS`.
"""

import logging
import threading
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any

from langchain_core.embeddings import Embeddings

from core.config import EmbeddingsProvider, Settings, get_settings

logger = logging.getLogger(__name__)

# The query instruction BGE English models (v1 and v1.5) were trained with.
BGE_QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "
DEFAULT_BATCH_SIZE = 32


def query_instruction_for(model_name: str) -> str:
    """The prefix `model_name` expects in front of queries ("" if none)."""
    name = model_name.lower()
    return BGE_QUERY_INSTRUCTION if "bge-" in name and "-en" in name else ""


_load_lock = threading.Lock()


@lru_cache(maxsize=4)
def _cached_model(model_name: str, device: str | None) -> Any:
    from sentence_transformers import SentenceTransformer  # lazy: torch is slow to import

    logger.info("Loading embeddings model %s", model_name)
    return SentenceTransformer(model_name, device=device)


def _load_model(model_name: str, device: str | None = None) -> Any:
    """Load (once per process) and return the sentence-transformers model. Tests replace it."""
    with _load_lock:  # parallel first calls must not load the model twice
        return _cached_model(model_name, device)


class SentenceTransformerEmbeddings(Embeddings):
    """A local sentence-transformers model behind LangChain's `Embeddings` interface.

    The model is loaded on first use, not at construction, and shared by every instance
    with the same name, so creating one is cheap.
    """

    def __init__(
        self,
        model_name: str,
        *,
        query_instruction: str = "",
        batch_size: int = DEFAULT_BATCH_SIZE,
        device: str | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        self.model_name = model_name
        self.query_instruction = query_instruction
        self.batch_size = batch_size
        self.device = device

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """One normalised vector per text, in order."""
        return self._encode(list(texts)) if texts else []

    def embed_query(self, text: str) -> list[float]:
        """The query's vector, with the model's query instruction in front."""
        return self._encode([self.query_instruction + text])[0]

    def _encode(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = _load_model(self.model_name, self.device).encode(
            list(texts),
            batch_size=self.batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return [[float(x) for x in vector] for vector in vectors]

    def __repr__(self) -> str:
        return f"SentenceTransformerEmbeddings(model_name={self.model_name!r})"


def embeddings_id(embeddings: Embeddings) -> str:
    """A name for the vector space `embeddings` produces, e.g. "huggingface:BAAI/bge-small-en-v1.5".

    The vector store records it with every collection, so a collection built with one
    model is never searched with another (T033). Our providers give `<provider>:<model>`;
    any other `Embeddings` gives its class path, plus `:<model>` when it has a
    `model_name` or `model` attribute. (Models of the same name with a different vector
    size are told apart by the vector store's dimension check.)
    """
    if isinstance(embeddings, SentenceTransformerEmbeddings):
        return f"huggingface:{embeddings.model_name}"
    cls = type(embeddings)
    model = getattr(embeddings, "model_name", None) or getattr(embeddings, "model", None)
    model = model if isinstance(model, str) else ""
    if cls.__module__.startswith("langchain_google_genai") and model:
        return f"gemini:{model.removeprefix('models/')}"
    name = f"{cls.__module__}.{cls.__qualname__}"
    return f"{name}:{model}" if model else name


def _build_huggingface(model: str, settings: Settings) -> Embeddings:
    return SentenceTransformerEmbeddings(model, query_instruction=query_instruction_for(model))


def _build_gemini(model: str, settings: Settings) -> Embeddings:
    from langchain_google_genai import GoogleGenerativeAIEmbeddings  # imported lazily

    # It embeds documents and queries with the matching retrieval task types itself.
    return GoogleGenerativeAIEmbeddings(model=model, google_api_key=settings.api_key_for("gemini"))


_BUILDERS: dict[str, Callable[[str, Settings], Embeddings]] = {
    "huggingface": _build_huggingface,
    "gemini": _build_gemini,
}


def get_embeddings(
    provider: EmbeddingsProvider | None = None,
    *,
    model: str | None = None,
    settings: Settings | None = None,
) -> Embeddings:
    """Return the embeddings model for `provider` (default: `EMBEDDINGS_PROVIDER`).

    Args:
        provider: "huggingface" (local sentence-transformers) or "gemini".
        model: Model name. Defaults to the provider's configured model.
        settings: Settings to use instead of `get_settings()` (handy in tests).

    Raises:
        ValueError: Unknown provider.
        ConfigError: The provider needs an API key that is not set (gemini).
    """
    settings = settings or get_settings()
    provider = provider or settings.embeddings_provider
    if provider not in _BUILDERS:
        raise ValueError(
            f"Unknown embeddings provider {provider!r}. Choose one of: {', '.join(_BUILDERS)}"
        )
    return _BUILDERS[provider](model or settings.embeddings_model_for(provider), settings)


__all__ = [
    "BGE_QUERY_INSTRUCTION",
    "SentenceTransformerEmbeddings",
    "embeddings_id",
    "get_embeddings",
    "query_instruction_for",
]
