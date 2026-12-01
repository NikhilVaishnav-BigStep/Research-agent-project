"""Swappable chat-model factory.

Every module gets its LLM through `get_llm()`, so switching provider or model is a
config change (`LLM_PROVIDER`, `GROQ_MODEL`, `GEMINI_MODEL` in `.env`), not a code change.

    from core.llm import get_llm

    llm = get_llm()                                   # provider + model from config
    llm = get_llm("gemini")                           # override provider
    llm = get_llm("groq", model="qwen/qwen3-32b", temperature=0.3)
    llm.with_structured_output(Section)               # works with any provider

Rate limits: both SDKs retry 429s (and 5xx/timeouts) with exponential backoff and honour
`Retry-After`. `get_llm()` sets how many retries from `LLM_MAX_RETRIES` (pass
`max_retries=` to override); see core/retry.py.

To add a provider: add it to `LLMProvider` and `Settings` in core/config.py, write a
`_build_<name>` function below and register it in `_BUILDERS`. Builders take
`max_retries` as the number of retries after the first call.
"""

from collections.abc import Callable
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from core.config import LLMProvider, Settings, get_settings


def _build_groq(
    model: str, api_key: str, temperature: float, max_retries: int, **kwargs: Any
) -> BaseChatModel:
    from langchain_groq import ChatGroq  # imported lazily so unused providers cost nothing

    return ChatGroq(
        model=model, api_key=api_key, temperature=temperature, max_retries=max_retries, **kwargs
    )


def _build_gemini(
    model: str, api_key: str, temperature: float, max_retries: int, **kwargs: Any
) -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    # Gemini's `max_retries` counts attempts including the first call: langchain-google-genai
    # (4.5) passes it as `HttpRetryOptions(attempts=...)`, which google-genai (3.6,
    # `_api_client.retry_args`) feeds to tenacity's `stop_after_attempt`. So n retries is
    # n + 1 attempts. tests/test_llm.py checks this against a mock transport, so an SDK
    # upgrade that changes the meaning fails the tests.
    return ChatGoogleGenerativeAI(
        model=model,
        google_api_key=api_key,
        temperature=temperature,
        max_retries=max_retries + 1,
        **kwargs,
    )


_BUILDERS: dict[str, Callable[..., BaseChatModel]] = {
    "groq": _build_groq,
    "gemini": _build_gemini,
}


def get_llm(
    provider: LLMProvider | None = None,
    *,
    model: str | None = None,
    temperature: float | None = None,
    settings: Settings | None = None,
    **kwargs: Any,
) -> BaseChatModel:
    """Return a LangChain chat model for `provider` (default: `LLM_PROVIDER` from config).

    Args:
        provider: "groq" or "gemini". Defaults to `settings.llm_provider`.
        model: Model name. Defaults to the provider's configured model.
        temperature: Defaults to `settings.llm_temperature`.
        settings: Settings to use instead of `get_settings()` (handy in tests).
        **kwargs: Passed straight to the provider's chat model class. `max_retries`
            (retries after the first call, same meaning for every provider) defaults
            to `settings.llm_max_retries`.

    Raises:
        ValueError: Unknown provider.
        ConfigError: The provider's API key is not set.
    """
    settings = settings or get_settings()
    provider = provider or settings.llm_provider
    if provider not in _BUILDERS:
        raise ValueError(f"Unknown LLM provider {provider!r}. Choose one of: {', '.join(_BUILDERS)}")

    kwargs.setdefault("max_retries", settings.llm_max_retries)
    return _BUILDERS[provider](
        model=model or settings.model_for(provider),
        api_key=settings.api_key_for(provider),
        temperature=settings.llm_temperature if temperature is None else temperature,
        **kwargs,
    )
