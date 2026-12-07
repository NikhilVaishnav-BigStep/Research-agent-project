import os
import subprocess

import pytest
from pydantic import ValidationError

from core import config
from core.config import ConfigError, Settings, get_settings


def test_defaults():
    s = Settings()
    assert s.llm_provider == "groq"
    assert s.llm_temperature == 0.0
    assert (s.llm_rpm, s.llm_tpm, s.llm_rpd, s.llm_tpd) == (0, 0, 0, 0)
    assert s.groq_api_key is None


def test_llm_quota_settings_read_from_env(monkeypatch):
    monkeypatch.setenv("LLM_RPM", "30")
    monkeypatch.setenv("LLM_TPM", "6000")
    monkeypatch.setenv("LLM_RPD", "100")
    monkeypatch.setenv("LLM_TPD", "20000")
    s = Settings()
    assert (s.llm_rpm, s.llm_tpm, s.llm_rpd, s.llm_tpd) == (30, 6000, 100, 20000)


def test_reads_env_vars(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test")
    monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
    s = Settings()
    assert s.llm_provider == "gemini"
    assert s.model_for("gemini") == "gemini-test"
    assert s.api_key_for("gemini") == "g-key"


def test_invalid_provider_rejected(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_api_key_raises(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("GROQ_API_KEY", value)
    with pytest.raises(ConfigError, match="GROQ_API_KEY"):
        Settings().api_key_for("groq")


def test_secrets_hidden_in_repr(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "super-secret")
    assert "super-secret" not in repr(Settings())


def test_get_settings_loads_dotenv_file_without_overriding_env(monkeypatch):
    config.ENV_FILE.write_text("GROQ_MODEL=from-file\nLANGSMITH_PROJECT=from-file\n")
    monkeypatch.setenv("LANGSMITH_PROJECT", "from-shell")
    s = get_settings()
    assert s.groq_model == "from-file"
    assert s.langsmith_project == "from-shell"
    assert os.environ["GROQ_MODEL"] == "from-file"  # exported for libraries like LangSmith


def test_get_settings_is_cached():
    assert get_settings() is get_settings()


def test_env_file_is_git_ignored():
    result = subprocess.run(
        ["git", "check-ignore", "-q", str(config.PROJECT_ROOT / ".env")], cwd=config.PROJECT_ROOT
    )
    assert result.returncode == 0, ".env must be git-ignored"


def test_retry_settings_defaults_and_env(monkeypatch):
    assert (Settings().llm_max_retries, Settings().search_max_retries) == (5, 2)
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    monkeypatch.setenv("SEARCH_MAX_RETRIES", "4")
    assert (Settings().llm_max_retries, Settings().search_max_retries) == (0, 4)


@pytest.mark.parametrize("name", ["LLM_MAX_RETRIES", "SEARCH_MAX_RETRIES"])
@pytest.mark.parametrize("value", ["-1", "11", "many"])
def test_retry_settings_are_bounded(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings()
