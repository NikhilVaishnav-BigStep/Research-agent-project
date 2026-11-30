"""Tests build chat models with fake keys; no network calls are made."""

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq

from core.config import ConfigError, Settings
from core.llm import get_llm


@pytest.fixture
def settings():
    return Settings(
        llm_provider="groq",
        llm_temperature=0.2,
        groq_api_key="groq-test-key",
        groq_model="groq-model",
        google_api_key="google-test-key",
        gemini_model="gemini-model",
    )


def test_default_provider_from_settings(settings):
    llm = get_llm(settings=settings)
    assert isinstance(llm, ChatGroq)
    assert llm.model_name == "groq-model"
    assert llm.temperature == 0.2
    assert llm.groq_api_key.get_secret_value() == "groq-test-key"


def test_gemini_provider(settings):
    llm = get_llm("gemini", settings=settings)
    assert isinstance(llm, ChatGoogleGenerativeAI)
    assert llm.model.endswith("gemini-model")
    assert llm.google_api_key.get_secret_value() == "google-test-key"


def test_switch_provider_via_config(settings):
    gemini_settings = settings.model_copy(update={"llm_provider": "gemini"})
    assert isinstance(get_llm(settings=gemini_settings), ChatGoogleGenerativeAI)


def test_overrides_and_kwargs(settings):
    llm = get_llm("groq", model="other-model", temperature=0.7, max_retries=5, settings=settings)
    assert llm.model_name == "other-model"
    assert llm.temperature == 0.7
    assert llm.max_retries == 5


@pytest.mark.parametrize("provider", ["groq", "gemini"])
def test_returns_base_chat_model(settings, provider):
    assert isinstance(get_llm(provider, settings=settings), BaseChatModel)


def test_unknown_provider(settings):
    with pytest.raises(ValueError, match="Unknown LLM provider"):
        get_llm("openai", settings=settings)


def test_missing_key_raises_config_error():
    with pytest.raises(ConfigError, match="GOOGLE_API_KEY"):
        get_llm("gemini", settings=Settings())


def test_uses_get_settings_by_default(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GOOGLE_API_KEY", "env-key")
    assert isinstance(get_llm(), ChatGoogleGenerativeAI)
