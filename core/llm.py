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

import logging
from collections.abc import Callable
from typing import Any

from langchain_core.exceptions import ModelError
from langchain_core.language_models.chat_models import BaseChatModel

from core.config import ConfigError, LLMProvider, Settings, get_settings

logger = logging.getLogger(__name__)

# With a fallback ready, the main provider gives up after this many retries (not the full
# LLM_MAX_RETRIES), so a dead provider hands over in seconds, not minutes.
FALLBACK_PRIMARY_RETRIES = 2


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


def _is_provider_error(exc: BaseException) -> bool:
    """True for a failure of the provider (quota, outage, rejected request, network), not a bug
    in our code or an output-parsing error: only those are worth a second provider."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (ModelError, OSError)) or isinstance(getattr(exc, "status_code", None), int):
            return True
        if isinstance(getattr(exc, "code", None), int):  # google-genai errors
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _status(exc: BaseException) -> str:
    code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    return f"{type(exc).__name__} {code}" if isinstance(code, int) else type(exc).__name__


class FallbackLLM:
    """A chat model that retries a failed call on a second model.

    Covers `invoke`/`ainvoke`, `generate_prompt`/`agenerate_prompt` (what RAGAS calls),
    `with_structured_output` and `bind_tools`; any other attribute is read from the main
    model, and attributes set on this object (e.g. `temperature`) are set on both models.
    The second model is tried only when the main one raises a provider error after its own
    retries (quota used up, 5xx outage, rejected request, network); bugs and parsing errors
    are raised as they are. If the second model fails too, its error is raised with the
    main one attached. Logs carry the error type and status code only, never the message
    (provider errors can echo parts of the request).
    """

    _OWN = ("primary", "fallback", "names", "fallbacks")

    def __init__(self, primary: BaseChatModel, fallback: BaseChatModel, names: tuple[str, str]):
        self.primary, self.fallback, self.names = primary, fallback, names
        self.fallbacks = 0  # how many calls were handed to the second provider

    def _handed_over(self, exc: BaseException) -> None:
        self.fallbacks += 1
        logger.warning("LLM provider %s failed (%s); falling back to %s", self.names[0], _status(exc), self.names[1])

    def _backup_failed(self, backup_exc: BaseException) -> None:
        logger.warning("LLM fallback %s failed too (%s)", self.names[1], _status(backup_exc))

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return getattr(self.primary, method)(*args, **kwargs)
        except Exception as exc:
            if not _is_provider_error(exc):
                raise
            self._handed_over(exc)
            try:
                return getattr(self.fallback, method)(*args, **kwargs)
            except Exception as backup_exc:
                self._backup_failed(backup_exc)
                raise backup_exc from exc  # the backup's error, with the main one attached

    async def _acall(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await getattr(self.primary, method)(*args, **kwargs)
        except Exception as exc:
            if not _is_provider_error(exc):
                raise
            self._handed_over(exc)
            try:
                return await getattr(self.fallback, method)(*args, **kwargs)
            except Exception as backup_exc:
                self._backup_failed(backup_exc)
                raise backup_exc from exc

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("invoke", *args, **kwargs)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        return await self._acall("ainvoke", *args, **kwargs)

    def generate_prompt(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("generate_prompt", *args, **kwargs)

    async def agenerate_prompt(self, *args: Any, **kwargs: Any) -> Any:
        return await self._acall("agenerate_prompt", *args, **kwargs)

    def _with_fallback(self, method: str, *args: Any, **kwargs: Any) -> Any:
        from langchain_core.runnables import RunnableLambda

        main = getattr(self.primary, method)(*args, **kwargs)
        backup = getattr(self.fallback, method)(*args, **kwargs)

        def run(value: Any, config: Any = None) -> Any:
            try:
                return main.invoke(value, config)
            except Exception as exc:
                if not _is_provider_error(exc):
                    raise
                self._handed_over(exc)
                try:
                    return backup.invoke(value, config)
                except Exception as backup_exc:
                    self._backup_failed(backup_exc)
                    raise backup_exc from exc

        async def arun(value: Any, config: Any = None) -> Any:
            try:
                return await main.ainvoke(value, config)
            except Exception as exc:
                if not _is_provider_error(exc):
                    raise
                self._handed_over(exc)
                try:
                    return await backup.ainvoke(value, config)
                except Exception as backup_exc:
                    self._backup_failed(backup_exc)
                    raise backup_exc from exc

        return RunnableLambda(run, afunc=arun)  # invoke, ainvoke, and batch/stream through them

    def with_structured_output(self, *args: Any, **kwargs: Any) -> Any:
        return self._with_fallback("with_structured_output", *args, **kwargs)

    def bind_tools(self, *args: Any, **kwargs: Any) -> Any:
        return self._with_fallback("bind_tools", *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.primary, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:  # e.g. RAGAS sets `temperature` / `n` on the model it wraps
            setattr(self.primary, name, value)
            setattr(self.fallback, name, value)


def _build(
    provider: LLMProvider, settings: Settings, model: str | None, temperature: float | None, kwargs: dict[str, Any]
) -> BaseChatModel:
    return _BUILDERS[provider](
        model=model or settings.model_for(provider),
        api_key=settings.api_key_for(provider),
        temperature=settings.llm_temperature if temperature is None else temperature,
        **kwargs,
    )


def get_llm(
    provider: LLMProvider | None = None,
    *,
    model: str | None = None,
    temperature: float | None = None,
    settings: Settings | None = None,
    **kwargs: Any,
) -> "BaseChatModel | FallbackLLM":
    """Return a LangChain chat model for `provider` (default: `LLM_PROVIDER` from config).

    With `LLM_FALLBACK=true` and the other provider's key set this is a `FallbackLLM`, which is
    not a `BaseChatModel`: it has `invoke`/`ainvoke`, `generate_prompt`/`agenerate_prompt`,
    `with_structured_output` and `bind_tools`, but `prompt | llm` and `isinstance` checks
    behave differently. Use `with_structured_output(...)` first when chaining.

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
    backup = None
    if settings.llm_fallback and model is None:  # an explicit model name belongs to one provider
        other = next(p for p in _BUILDERS if p != provider)
        try:
            settings.api_key_for(other)
            backup = other
        except ConfigError:
            backup = None  # no key for the other provider: no fallback

    if backup is None:
        return _build(provider, settings, model, temperature, kwargs)
    primary_kwargs = {**kwargs, "max_retries": min(kwargs["max_retries"], FALLBACK_PRIMARY_RETRIES)}
    return FallbackLLM(
        _build(provider, settings, None, temperature, primary_kwargs),
        _build(backup, settings, None, temperature, kwargs),
        (provider, backup),
    )
