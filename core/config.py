"""Application configuration loaded from environment variables and `.env`.

Usage:
    from core.config import get_settings

    settings = get_settings()
    settings.llm_provider          # "groq" | "gemini"
    settings.api_key_for("groq")   # plain str, or raises ConfigError

API keys are stored as `SecretStr` so they never show up in logs or reprs.
Copy `.env.example` to `.env` and fill in your own values; `.env` is git-ignored.
"""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from dotenv import load_dotenv
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"

DEFAULT_CHECKPOINT_DB = Path("data/checkpoints.sqlite")
DEFAULT_CACHE_DB = Path("data/cache.sqlite")
DEFAULT_CHROMA_DIR = Path("data/chroma")
DEFAULT_CHAT_DB = Path("data/chat.sqlite")

LLMProvider = Literal["groq", "gemini"]
EmbeddingsProvider = Literal["huggingface", "gemini"]
SearchProviderName = Literal["tavily", "ddgs"]


class ConfigError(RuntimeError):
    """Raised when required configuration (e.g. an API key) is missing."""


class Settings(BaseSettings):
    """All runtime settings. Field names map to upper-case env vars (e.g. `groq_model` -> `GROQ_MODEL`)."""

    model_config = SettingsConfigDict(extra="ignore")

    # --- LLM selection ---
    llm_provider: LLMProvider = "groq"
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    llm_max_retries: int = Field(
        default=5,
        ge=0,
        le=10,
        description="Retries per LLM call on 429/5xx/timeouts; the provider SDK backs off exponentially.",
    )
    llm_rpm: int = Field(default=0, ge=0, description="Local requests-per-minute limit for the LLM (0 disables).")
    llm_tpm: int = Field(default=0, ge=0, description="Local tokens-per-minute limit for the LLM (0 disables).")
    llm_rpd: int = Field(default=0, ge=0, description="Local requests-per-day limit for the LLM (0 disables).")
    llm_tpd: int = Field(default=0, ge=0, description="Local tokens-per-day limit for the LLM (0 disables).")

    llm_fallback: bool = Field(
        default=False,
        description="When the main provider still fails after its retries (quota, outage), "
        "retry the call on the other provider, if its API key is set. Off by default; LLM_FALLBACK=true turns it on.",
    )

    # --- Groq ---
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"  # Groq retired its Llama 3.3 chat model

    # --- Google Gemini ---
    google_api_key: SecretStr | None = None
    gemini_model: str = "gemini-2.5-flash"

    # --- Embeddings for the knowledge base (T032) ---
    # huggingface: a local sentence-transformers model (no key, downloaded once on first use).
    # gemini: Google's embedding API (needs GOOGLE_API_KEY).
    embeddings_provider: EmbeddingsProvider = "huggingface"
    hf_embeddings_model: str = Field(default="BAAI/bge-small-en-v1.5", min_length=1)
    gemini_embeddings_model: str = Field(default="gemini-embedding-001", min_length=1)

    # --- Per-source sentiment (T028) ---
    # A local Hugging Face text-classification model (no key, downloaded once on first use)
    # with negative/neutral/positive labels.
    hf_sentiment_model: str = Field(default="cardiffnlp/twitter-roberta-base-sentiment-latest", min_length=1)
    # false skips the node in the analysis graph (no ~500 MB download, no CPU time, no results).
    source_sentiment_enabled: bool = True

    # --- Vector store and retriever for the knowledge base (T033) ---
    # One Chroma collection per report, persisted in this directory (relative paths are
    # resolved against the project root).
    chroma_dir: Path = DEFAULT_CHROMA_DIR
    retriever_k: int = Field(default=4, ge=1, le=50, description="Most chunks the retriever returns per query.")
    retriever_min_score: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Chunks scoring below this (cosine similarity, 0-1) are not returned.",
    )

    # --- Report chatbot (T035) ---
    # Chat history per session, in this SQLite file (relative paths are resolved against
    # the project root). Follow-up questions are rewritten from the last turns.
    chat_db: Path = DEFAULT_CHAT_DB
    chat_history_turns: int = Field(
        default=4, ge=0, le=20, description="Earlier turns used to rewrite a follow-up question (0 = none)."
    )

    # --- Web search ---
    # Providers tried in order; the next one is used when one fails or returns nothing.
    # In .env: comma-separated, e.g. SEARCH_PROVIDERS=tavily,ddgs
    # Sites where anyone can post. A "replace the weak sources" change (T019) treats the
    # report's sources on them as weak and doesn't use them as replacements.
    # In .env: comma-separated domains; a domain also covers its subdomains.
    low_trust_domains: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "reddit.com", "quora.com", "pinterest.com", "facebook.com", "instagram.com",
            "x.com", "twitter.com", "tiktok.com", "youtube.com", "fandom.com", "answers.com",
        ]
    )
    search_providers: Annotated[list[SearchProviderName], NoDecode] = Field(
        default_factory=lambda: ["tavily", "ddgs"], min_length=1
    )
    search_timeout: float = Field(
        default=10.0, gt=0, description="Max seconds each search provider gets before the next one is tried."
    )
    search_max_retries: int = Field(
        default=2,
        ge=0,
        le=10,
        description="Retries (exponential backoff) when a search provider answers 429, before the next one is tried.",
    )
    tavily_api_key: SecretStr | None = None

    # --- LangGraph checkpoints (pause/resume runs by thread_id) ---
    # Relative paths are resolved against the project root.
    checkpoint_db: Path = DEFAULT_CHECKPOINT_DB

    # --- Disk cache for search results and fetched pages (T016) ---
    # Saves free-tier search quota and page downloads when the same queries and URLs
    # come up again (re-runs during development, evaluation). Relative paths are
    # resolved against the project root. Clear it with `python -m tools.cache clear`.
    cache_enabled: bool = True
    cache_db: Path = DEFAULT_CACHE_DB
    cache_ttl_hours: float = Field(default=168.0, gt=0, description="Entries older than this are refetched.")

    # --- LangSmith tracing (the LangSmith SDK also reads these straight from the environment) ---
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr | None = None
    langsmith_project: str = "research-pilot"
    # System version tagged on every run, so runs can be compared in LangSmith (e.g. v1 vs v2).
    app_version: str = Field(default="v1", min_length=1)


    @field_validator("low_trust_domains", mode="before")
    @classmethod
    def _split_domains(cls, value: object) -> object:
        if isinstance(value, str):
            return [d.strip().lower().removeprefix("www.") for d in value.split(",") if d.strip()]
        return value

    @field_validator("search_providers", mode="before")
    @classmethod
    def _split_search_providers(cls, value: object) -> object:
        if isinstance(value, str):
            return [name.strip().lower() for name in value.split(",") if name.strip()]
        return value

    def api_key_for(self, provider: LLMProvider | Literal["tavily"]) -> str:
        """Return the API key for `provider`, or raise ConfigError if it is not set."""
        env_var, secret = {
            "groq": ("GROQ_API_KEY", self.groq_api_key),
            "gemini": ("GOOGLE_API_KEY", self.google_api_key),
            "tavily": ("TAVILY_API_KEY", self.tavily_api_key),
        }[provider]
        value = secret.get_secret_value().strip() if secret else ""
        if not value:
            raise ConfigError(f"{env_var} is not set. Add it to your .env file (see .env.example).")
        return value

    def checkpoint_db_path(self) -> Path:
        """Absolute path of the checkpoint database (relative paths are under the project root).

        An empty `CHECKPOINT_DB=` counts as unset, like the API keys: pydantic reads it
        as `Path(".")`, which would point at the project root directory itself.
        """
        return _resolve_db_path(self.checkpoint_db, DEFAULT_CHECKPOINT_DB)

    def cache_db_path(self) -> Path:
        """Absolute path of the disk cache (same rules as `checkpoint_db_path`)."""
        return _resolve_db_path(self.cache_db, DEFAULT_CACHE_DB)

    def chat_db_path(self) -> Path:
        """Absolute path of the chat history database (an empty value counts as unset)."""
        return _resolve_db_path(self.chat_db, DEFAULT_CHAT_DB)

    def chroma_dir_path(self) -> Path:
        """Absolute path of the Chroma directory (same rules as `checkpoint_db_path`)."""
        return _resolve_db_path(self.chroma_dir, DEFAULT_CHROMA_DIR)

    def embeddings_model_for(self, provider: EmbeddingsProvider) -> str:
        """Return the configured embeddings model name for `provider`."""
        return {"huggingface": self.hf_embeddings_model, "gemini": self.gemini_embeddings_model}[provider]

    def model_for(self, provider: LLMProvider) -> str:
        """Return the configured model name for `provider`."""
        return {"groq": self.groq_model, "gemini": self.gemini_model}[provider]


def _resolve_db_path(path: Path, default: Path) -> Path:
    path = path.expanduser()
    if str(path).strip() in ("", "."):
        path = default
    return path if path.is_absolute() else PROJECT_ROOT / path


@lru_cache
def get_settings() -> Settings:
    """Load `.env` into the process environment (without overriding real env vars) and return cached Settings.

    Loading into `os.environ` (rather than only into Settings) lets libraries such as
    LangSmith pick up their own variables. Call `get_settings.cache_clear()` to reload.
    """
    load_dotenv(ENV_FILE, override=False)
    # LangSmith caches env lookups; clear it so tracing vars from .env take effect even if
    # something was traced (and cached "tracing off") before this ran.
    from langsmith.utils import get_env_var

    get_env_var.cache_clear()
    return Settings()
