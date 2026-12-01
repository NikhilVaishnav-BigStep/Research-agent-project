"""Backoff helpers in core/retry.py. Nothing really sleeps: `sleep` is injected."""

import httpx
import pytest
from groq import AuthenticationError as GroqAuthenticationError
from groq import PermissionDeniedError as GroqPermissionDeniedError
from groq import RateLimitError as GroqRateLimitError
from langchain_core.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelPermissionDeniedError,
    ModelRateLimitError,
)

from core.retry import (
    backoff_delay,
    call_with_backoff,
    is_auth_error,
    is_rate_limit_error,
    retry_after_seconds,
)


def groq_429(headers=None) -> GroqRateLimitError:
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(429, headers=headers or {}, request=request)
    return GroqRateLimitError("rate limited", response=response, body=None)


def groq_error(cls, status: int):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return cls("denied", response=httpx.Response(status, request=request), body=None)


class GenaiError(Exception):
    """Shaped like google.genai.errors.APIError: the HTTP status is in `code`."""

    def __init__(self, code):
        super().__init__(f"{code} error")
        self.code = code


# ---------------------------------------------------------------- backoff_delay


@pytest.mark.parametrize("retry, ceiling", [(0, 1), (1, 2), (2, 4), (3, 8), (4, 8), (10, 8)])
def test_delay_grows_exponentially_up_to_the_cap(retry, ceiling):
    assert backoff_delay(retry, base=1, cap=8, rand=lambda: 0.0) == ceiling / 2
    assert backoff_delay(retry, base=1, cap=8, rand=lambda: 1.0) == ceiling


def test_delay_is_jittered_between_half_and_full():
    delays = {backoff_delay(2, base=1, cap=8) for _ in range(50)}
    assert all(2 <= d <= 4 for d in delays) and len(delays) > 1


def test_retry_after_is_used_and_capped():
    assert backoff_delay(0, base=1, cap=8, retry_after=5) == 5
    assert backoff_delay(0, base=1, cap=8, retry_after=120) == 8
    assert backoff_delay(3, base=1, cap=8, retry_after=0) == 0


def test_negative_retry_rejected():
    with pytest.raises(ValueError):
        backoff_delay(-1)


# ---------------------------------------------------------------- detection


@pytest.mark.parametrize(
    "exc",
    [groq_429(), ModelRateLimitError("429"), GenaiError(429)],
    ids=["groq", "langchain", "google-genai"],
)
def test_rate_limit_errors_are_recognised(exc):
    assert is_rate_limit_error(exc)


@pytest.mark.parametrize(
    "exc",
    [ModelAPIError("500"), GenaiError(503), ValueError("429 in the text is not enough"), OSError("down")],
)
def test_other_errors_are_not_rate_limits(exc):
    assert not is_rate_limit_error(exc)


def test_rate_limit_found_in_the_cause_chain():
    try:
        try:
            raise groq_429()
        except GroqRateLimitError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert is_rate_limit_error(outer)


def test_error_raised_while_handling_a_429_is_not_a_rate_limit():
    try:
        try:
            raise groq_429()
        except GroqRateLimitError:
            raise KeyError("bug in the handler")  # implicit __context__, no `from`
    except KeyError as bug:
        assert not is_rate_limit_error(bug)


@pytest.mark.parametrize(
    "exc",
    [
        groq_error(GroqAuthenticationError, 401),
        groq_error(GroqPermissionDeniedError, 403),
        ModelAuthenticationError("bad key"),
        ModelPermissionDeniedError("no access"),
        GenaiError(401),
        GenaiError(403),
    ],
    ids=["groq-401", "groq-403", "langchain-auth", "langchain-permission", "genai-401", "genai-403"],
)
def test_auth_errors_are_recognised(exc):
    assert is_auth_error(exc)
    assert not is_rate_limit_error(exc)


@pytest.mark.parametrize("exc", [groq_429(), GenaiError(500), ValueError("401"), OSError("down")])
def test_other_errors_are_not_auth_errors(exc):
    assert not is_auth_error(exc)


def test_auth_error_found_in_the_cause_chain():
    try:
        try:
            raise ModelAuthenticationError("bad key")
        except ModelAuthenticationError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert is_auth_error(outer)


def test_cause_chain_loops_terminate():
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert not is_rate_limit_error(a)
    assert retry_after_seconds(a) is None


def test_retry_after_seconds_reads_the_response_header():
    assert retry_after_seconds(groq_429({"retry-after": "7"})) == 7.0
    assert retry_after_seconds(groq_429({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})) is None
    assert retry_after_seconds(groq_429()) is None
    assert retry_after_seconds(ValueError("x")) is None


# ---------------------------------------------------------------- call_with_backoff


def flaky(errors, value="ok"):
    calls = []

    def fn():
        calls.append(1)
        if errors:
            raise errors.pop(0)
        return value

    return fn, calls


def test_retries_rate_limits_then_returns():
    sleeps = []
    fn, calls = flaky([ModelRateLimitError("429"), ModelRateLimitError("429")])
    assert call_with_backoff(fn, max_retries=3, base=1, cap=8, sleep=sleeps.append) == "ok"
    assert len(calls) == 3
    assert 0.5 <= sleeps[0] <= 1 <= sleeps[1] <= 2


def test_reraises_after_max_retries():
    sleeps = []
    fn, calls = flaky([ModelRateLimitError(str(n)) for n in range(5)])
    with pytest.raises(ModelRateLimitError, match="2"):
        call_with_backoff(fn, max_retries=2, sleep=sleeps.append)
    assert (len(calls), len(sleeps)) == (3, 2)


def test_zero_retries_calls_once():
    fn, calls = flaky([ModelRateLimitError("429")])
    with pytest.raises(ModelRateLimitError):
        call_with_backoff(fn, max_retries=0, sleep=pytest.fail)
    assert len(calls) == 1


def test_non_retryable_errors_raise_at_once():
    fn, calls = flaky([ValueError("bug")])
    with pytest.raises(ValueError):
        call_with_backoff(fn, max_retries=5, sleep=pytest.fail)
    assert len(calls) == 1


def test_provider_retry_after_is_honoured():
    sleeps = []
    fn, _ = flaky([groq_429({"retry-after": "3"})])
    call_with_backoff(fn, max_retries=1, cap=8, sleep=sleeps.append)
    assert sleeps == [3.0]


def test_retry_after_longer_than_the_cap_gives_up_at_once(caplog):
    # Waiting only `cap` would just hit the limit again: fail over instead.
    fn, calls = flaky([groq_429({"retry-after": "30"})])
    with pytest.raises(GroqRateLimitError):
        call_with_backoff(fn, max_retries=3, cap=8, sleep=pytest.fail, label="Search provider 'tavily'")
    assert len(calls) == 1
    assert "Retry-After 30s is over the 8s cap" in caplog.text


def test_retry_after_equal_to_the_cap_is_still_waited():
    sleeps = []
    fn, _ = flaky([groq_429({"retry-after": "8"})])
    call_with_backoff(fn, max_retries=1, cap=8, sleep=sleeps.append)
    assert sleeps == [8.0]


def test_custom_should_retry():
    fn, calls = flaky([KeyError("x")])
    assert call_with_backoff(fn, should_retry=lambda e: isinstance(e, KeyError), max_retries=1, sleep=lambda s: None)
    assert len(calls) == 2


def test_negative_max_retries_rejected():
    with pytest.raises(ValueError):
        call_with_backoff(lambda: 1, max_retries=-1)
