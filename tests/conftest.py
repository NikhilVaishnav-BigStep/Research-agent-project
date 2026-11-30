import os

import pytest
from langsmith.utils import get_env_var

from core import config
from tools import search


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Keep tests independent of the developer's shell env and real .env file."""
    saved_env = dict(os.environ)
    for name in config.Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    config.get_settings.cache_clear()
    search._default_search.cache_clear()
    get_env_var.cache_clear()
    yield
    config.get_settings.cache_clear()
    search._default_search.cache_clear()
    os.environ.clear()
    os.environ.update(saved_env)  # undo anything load_dotenv() exported
    get_env_var.cache_clear()  # LangSmith's env cache must not leak "tracing on" into other tests
