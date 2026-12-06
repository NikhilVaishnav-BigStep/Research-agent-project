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
        llm_fallback=False,  # these tests are about one provider; fallback has its own tests at the end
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


# ---------------------------------------------------------------- rate-limit retries (T022)


def test_llm_max_retries_setting_reaches_both_providers(settings):
    tuned = settings.model_copy(update={"llm_max_retries": 4})
    assert get_llm("groq", settings=tuned).max_retries == 4
    # Gemini counts attempts including the first call.
    assert get_llm("gemini", settings=tuned).max_retries == 5


def test_default_llm_max_retries(settings):
    assert settings.llm_max_retries == 5
    assert get_llm("groq", settings=settings).max_retries == 5


def test_zero_retries_means_one_attempt_on_gemini(settings):
    # Gemini's own 0 would mean "use the default of 5 attempts".
    assert get_llm("gemini", max_retries=0, settings=settings).max_retries == 1


def test_groq_backs_off_on_429_then_succeeds(settings, monkeypatch):
    """A real ChatGroq against a fake transport: two 429s, then an answer."""
    import time

    import httpx

    answers = [
        httpx.Response(429, headers={"retry-after": "2"}, json={"error": {"message": "rate limited"}}),
        httpx.Response(429, json={"error": {"message": "rate limited"}}),
        httpx.Response(
            200,
            json={
                "id": "c1",
                "object": "chat.completion",
                "created": 0,
                "model": "groq-model",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        ),
    ]
    calls = []

    def handler(request):
        calls.append(request)
        return answers[len(calls) - 1]

    import threading

    sleeps = []
    this_thread = threading.get_ident()
    real_sleep = time.sleep

    def fake_sleep(seconds):  # the Groq SDK's backoff wait; other threads (left by other tests) sleep for real
        if threading.get_ident() == this_thread:
            sleeps.append(seconds)
        else:
            real_sleep(seconds)

    monkeypatch.setattr(time, "sleep", fake_sleep)
    llm = get_llm("groq", settings=settings, http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    assert llm.invoke("hello").content == "hi"
    assert len(calls) == 3
    assert sleeps[0] == 2  # the provider's Retry-After is honoured
    assert 0 < sleeps[1] <= 8  # then the SDK's own exponential backoff


def test_groq_gives_up_after_max_retries(settings, monkeypatch):
    import time

    import httpx
    from groq import RateLimitError

    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    monkeypatch.setattr(time, "sleep", lambda s: None)
    llm = get_llm(
        "groq", max_retries=2, settings=settings, http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(RateLimitError):
        llm.invoke("hello")
    assert len(calls) == 3


GEMINI_OK = {"candidates": [{"content": {"parts": [{"text": "hi"}], "role": "model"}, "finishReason": "STOP"}]}
GEMINI_429 = {"error": {"code": 429, "message": "quota exceeded", "status": "RESOURCE_EXHAUSTED"}}


@pytest.fixture
def gemini_sleeps(monkeypatch):
    """Record google-genai's backoff waits instead of sleeping (it waits via tenacity)."""
    import types

    import tenacity.nap

    sleeps = []
    monkeypatch.setattr(tenacity.nap, "time", types.SimpleNamespace(sleep=sleeps.append))
    return sleeps


def gemini_with(settings, handler, **kwargs):
    import httpx

    return get_llm(
        "gemini", settings=settings, client_args={"transport": httpx.MockTransport(handler)}, **kwargs
    )


def test_real_gemini_client_backs_off_on_429_then_succeeds(settings, gemini_sleeps):
    import httpx

    answers = [httpx.Response(429, json=GEMINI_429), httpx.Response(429, json=GEMINI_429), httpx.Response(200, json=GEMINI_OK)]
    calls = []

    def handler(request):
        calls.append(request)
        return answers[len(calls) - 1]

    llm = gemini_with(settings, handler)  # LLM_MAX_RETRIES default (5) covers two 429s

    assert llm.invoke("hello").content == "hi"
    assert len(calls) == 3
    assert len(gemini_sleeps) == 2 and all(s > 0 for s in gemini_sleeps)


@pytest.mark.parametrize("max_retries", [0, 2])
def test_gemini_makes_max_retries_plus_one_calls(settings, gemini_sleeps, max_retries):
    """LLM_MAX_RETRIES means retries after the first call for Gemini too (builder passes n + 1)."""
    import httpx
    from langchain_core.exceptions import ModelRateLimitError

    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json=GEMINI_429)

    llm = gemini_with(settings, handler, max_retries=max_retries)
    with pytest.raises(ModelRateLimitError):
        llm.invoke("hello")
    assert len(calls) == max_retries + 1
    assert len(gemini_sleeps) == max_retries


# --- automatic fallback (LLM_FALLBACK) ---------------------------------------------------------


class _Model:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, 0

    def invoke(self, *args, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return self.result

    def with_structured_output(self, schema):
        from langchain_core.runnables import RunnableLambda

        return RunnableLambda(lambda _: self.invoke())


def test_fallback_wraps_both_providers_when_both_keys_are_set(settings):
    from core.llm import FALLBACK_PRIMARY_RETRIES, FallbackLLM

    llm = get_llm(settings=settings.model_copy(update={"llm_fallback": True}))
    assert isinstance(llm, FallbackLLM)
    assert isinstance(llm.primary, ChatGroq) and isinstance(llm.fallback, ChatGoogleGenerativeAI)
    assert llm.primary.max_retries == FALLBACK_PRIMARY_RETRIES  # gives up fast so the backup takes over


def test_no_fallback_without_the_other_key(settings):
    only_groq = settings.model_copy(update={"llm_fallback": True, "google_api_key": None})
    assert isinstance(get_llm(settings=only_groq), ChatGroq)


def test_invoke_falls_back_when_the_main_provider_fails():
    from core.llm import FallbackLLM

    main, backup = _Model(error=RuntimeError("429 quota")), _Model(result="from backup")
    assert FallbackLLM(main, backup, ("groq", "gemini")).invoke("hi") == "from backup"
    assert (main.calls, backup.calls) == (1, 1)


def test_structured_output_falls_back_when_the_main_provider_fails():
    from core.llm import FallbackLLM

    main, backup = _Model(error=RuntimeError("503")), _Model(result="from backup")
    assert FallbackLLM(main, backup, ("gemini", "groq")).with_structured_output(dict).invoke("hi") == "from backup"


def test_backup_is_not_used_when_the_main_provider_works():
    from core.llm import FallbackLLM

    main, backup = _Model(result="main"), _Model(result="backup")
    assert FallbackLLM(main, backup, ("groq", "gemini")).invoke("hi") == "main"
    assert backup.calls == 0
