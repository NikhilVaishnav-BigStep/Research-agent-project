import os

import pytest
from langsmith.utils import get_env_var

from core import config
from agents.analysis import source_sentiment as source_sentiment_node
from agents.analysis.state import SentimentScores
from agents.research import reader as reader_node
from agents.research import search as search_node
from tools import cache, search
from tools.fetch import FetchError


@pytest.fixture(autouse=True)
def offline_search_node(monkeypatch):
    """The research graph's default search node must never hit the network in tests:
    its web search returns no results unless a test passes its own `search_fn`."""
    monkeypatch.setattr(search_node, "_web_search", lambda query, k: [])


@pytest.fixture(autouse=True)
def offline_reader_node(monkeypatch):
    """Likewise the default reader node never fetches pages: every read fails."""

    def offline(url):
        raise FetchError(f"network disabled in tests: {url}")

    monkeypatch.setattr(reader_node, "_read_page", offline)


@pytest.fixture(autouse=True)
def offline_sentiment_model(monkeypatch):
    """The analysis graph's default source-sentiment node never downloads or loads the
    Hugging Face model: its classifier calls every passage neutral."""
    neutral = SentimentScores(negative=0.0, neutral=1.0, positive=0.0)
    monkeypatch.setattr(
        source_sentiment_node, "_load_classifier", lambda model_name: lambda passages: [neutral for _ in passages]
    )


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Keep tests independent of the developer's shell env and real .env file."""
    saved_env = dict(os.environ)
    for name in config.Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    # The disk cache (T016) is off in tests, and points at a temp file in case a test
    # turns it on, so tests never read or write data/cache.sqlite.
    monkeypatch.setenv("CACHE_ENABLED", "false")
    monkeypatch.setenv("CACHE_DB", str(tmp_path / "cache.sqlite"))
    # Likewise the knowledge base's Chroma directory (T033): never data/chroma.
    monkeypatch.setenv("CHROMA_DIR", str(tmp_path / "chroma"))
    # And the chat history (T035): never data/chat.sqlite.
    monkeypatch.setenv("CHAT_DB", str(tmp_path / "chat.sqlite"))
    config.get_settings.cache_clear()
    try:
        from core.llm import clear_llm_rate_limiters
        clear_llm_rate_limiters()
    except ImportError:
        pass
    search._default_search.cache_clear()
    cache._default_cache.cache_clear()
    get_env_var.cache_clear()
    yield
    config.get_settings.cache_clear()
    try:
        from core.llm import clear_llm_rate_limiters
        clear_llm_rate_limiters()
    except ImportError:
        pass
    search._default_search.cache_clear()
    cache._default_cache.cache_clear()
    os.environ.clear()
    os.environ.update(saved_env)  # undo anything load_dotenv() exported
    get_env_var.cache_clear()  # LangSmith's env cache must not leak "tracing on" into other tests
