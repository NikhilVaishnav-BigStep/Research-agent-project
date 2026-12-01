"""Exponential backoff for rate-limited (HTTP 429) provider calls.

    from core.retry import call_with_backoff, is_rate_limit_error

    results = call_with_backoff(
        lambda: provider.search(query, k),
        should_retry=lambda exc: isinstance(exc, SearchRateLimitError),
        max_retries=2,
    )

Retry `n` (0-based) waits between half and all of `min(cap, base * 2**n)` (equal
jitter: the wait always grows, and parallel callers don't retry in lockstep). If the
provider said how long to wait (`Retry-After`), that is used instead, up to `cap`.

LLM calls don't use `call_with_backoff`: the Groq and Gemini SDKs already back off
exponentially on 429/5xx and honour `Retry-After`, so `core.llm.get_llm()` only sets
their retry count (`LLM_MAX_RETRIES`). Wrapping them again would multiply attempts.
"""

import logging
import random
import time
from collections.abc import Callable, Iterator
from typing import TypeVar

from langchain_core.exceptions import ModelRateLimitError

logger = logging.getLogger(__name__)

T = TypeVar("T")

RATE_LIMIT_STATUS = 429
DEFAULT_BACKOFF_BASE = 1.0  # seconds before the first retry (upper bound)
DEFAULT_BACKOFF_CAP = 8.0  # longest single wait


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """`exc`, then what it was explicitly raised from (`raise ... from`), without loops.

    `__context__` is not followed: an unrelated error raised while handling a 429 (a bug
    in an `except` block) must not count as a rate limit.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def is_rate_limit_error(exc: BaseException) -> bool:
    """True if `exc`, or an error it was raised from, is a provider's 429.

    Recognises LangChain's `ModelRateLimitError` (e.g. Gemini's `GoogleRateLimitError`)
    and any SDK error carrying `status_code == 429` (Groq, httpx responses) or
    `code == 429` (google-genai), so no SDK has to be imported here.
    """
    for err in _chain(exc):
        if isinstance(err, ModelRateLimitError):
            return True
        if RATE_LIMIT_STATUS in (getattr(err, "status_code", None), getattr(err, "code", None)):
            return True
        response = getattr(err, "response", None)
        if getattr(response, "status_code", None) == RATE_LIMIT_STATUS:
            return True
    return False


def retry_after_seconds(exc: BaseException) -> float | None:
    """The provider's `Retry-After` (in seconds) from the error's HTTP response, if any.

    Only the delta-seconds form is read; an HTTP date or a missing header gives None.
    """
    for err in _chain(exc):
        headers = getattr(getattr(err, "response", None), "headers", None)
        if headers is None:
            continue
        try:
            value = float(headers.get("retry-after", ""))
        except (TypeError, ValueError):
            continue
        if value >= 0:
            return value
    return None


def backoff_delay(
    retry: int,
    *,
    base: float = DEFAULT_BACKOFF_BASE,
    cap: float = DEFAULT_BACKOFF_CAP,
    retry_after: float | None = None,
    rand: Callable[[], float] = random.random,
) -> float:
    """Seconds to wait before retry number `retry` (0 for the first retry).

    Without `retry_after`: a random value in `[d/2, d]` where `d = min(cap, base * 2**retry)`.
    With `retry_after` (the provider's hint): that value, capped at `cap`.
    """
    if retry < 0:
        raise ValueError(f"retry must be >= 0, got {retry}")
    if retry_after is not None:
        return min(max(retry_after, 0.0), cap)
    ceiling = min(cap, base * 2**retry)
    return ceiling / 2 + rand() * ceiling / 2


def call_with_backoff(
    fn: Callable[[], T],
    *,
    should_retry: Callable[[BaseException], bool] = is_rate_limit_error,
    max_retries: int,
    base: float = DEFAULT_BACKOFF_BASE,
    cap: float = DEFAULT_BACKOFF_CAP,
    sleep: Callable[[float], None] = time.sleep,
    label: str = "call",
) -> T:
    """Call `fn`; when it raises an error `should_retry` accepts, wait and try again.

    Makes at most `max_retries + 1` calls. The last error is re-raised once the retries
    are used up; errors `should_retry` rejects are re-raised at once.
    """
    if max_retries < 0:
        raise ValueError(f"max_retries must be >= 0, got {max_retries}")
    for retry in range(max_retries + 1):
        try:
            return fn()
        except Exception as exc:
            if retry == max_retries or not should_retry(exc):
                raise
            delay = backoff_delay(retry, base=base, cap=cap, retry_after=retry_after_seconds(exc))
            logger.warning(
                "%s rate-limited (%s); retry %d/%d in %.1fs",
                label, type(exc).__name__, retry + 1, max_retries, delay,
            )
            sleep(delay)
    raise AssertionError("unreachable")  # the loop always returns or raises
