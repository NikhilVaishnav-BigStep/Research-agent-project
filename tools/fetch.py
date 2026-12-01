"""Fetch a web page and extract its main text.

    from tools.fetch import read_page

    text = read_page("https://example.com/article")   # main article text, no boilerplate

`fetch_html` downloads the page with httpx (timeout, size cap, HTML only) and
`extract_text` pulls the main content out with trafilatura (no navigation, ads or
comments). `read_page` does both and raises `FetchError` when the page cannot be
fetched or has no readable text. Every failure the caller should treat as "this
source is unreadable" is a `FetchError`; anything else is a bug and propagates.

Caching (T016): `read_page` stores the extracted text in the disk cache
(`tools.cache`) under the normalized URL, so a page read again within
`CACHE_TTL_HOURS` is not downloaded again. Only readable pages are cached; a
`FetchError` is never cached, so unreadable pages are retried. A cache hit skips the
network entirely (and so the public-host check, which already passed when the page
was first fetched). `read_page_entry` also returns when the text was downloaded (the
cache entry's time on a hit), so `Source.retrieved_at` shows the real retrieval date.

Safety: URLs come from web search results, so they are untrusted. Only http(s)
URLs whose host resolves to public IP addresses are fetched, and every redirect
hop is checked again, so a result cannot make the agent read localhost or a
private network (SSRF). The check resolves DNS before the request, so it does not
defend against DNS rebinding; it is meant to stop accidental and casual misuse.
"""

import codecs
import ipaddress
import re
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from langsmith import traceable

from core.models import normalize_url
from tools.cache import PAGE_NAMESPACE, DiskCache, get_cache

DEFAULT_TIMEOUT = 10.0  # httpx timeout for each step (connect, each read), not the whole download
MAX_FETCH_SECONDS = 20.0  # wall-clock limit for one whole download, redirects included
MAX_BYTES = 2_000_000  # stop downloading after ~2 MB; article text is far smaller
USER_AGENT = "Mozilla/5.0 (compatible; ResearchPilot/0.1; research assistant)"
HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})

# <meta charset="x"> or <meta http-equiv="Content-Type" content="text/html; charset=x">
_META_CHARSET = re.compile(rb"""<meta[^>]*?charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]+)""", re.IGNORECASE)
META_SCAN_BYTES = 4096  # browsers only look for the meta charset near the top too
# As in browsers (WHATWG Encoding), these labels mean windows-1252, a superset.
_WINDOWS_1252_ALIASES = frozenset({"ascii", "us-ascii", "iso-8859-1", "iso8859-1", "latin-1", "latin1", "l1"})


class FetchError(Exception):
    """The page could not be fetched or has no readable text."""


def check_public_url(url: str) -> None:
    """Raise FetchError unless `url` is http(s) and its host resolves only to public IPs."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise FetchError(f"unsupported URL scheme {parts.scheme!r}")
    host = parts.hostname
    if not host:
        raise FetchError("URL has no host")
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError as exc:  # DNS failure
        raise FetchError(f"cannot resolve host {host!r}: {exc}") from exc
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if not address.is_global:
            raise FetchError(f"host {host!r} resolves to non-public address {address}")


def _check_request(request: httpx.Request) -> None:
    check_public_url(str(request.url))  # runs for the first request and every redirect


def _decode_strict(body: bytes, encoding: str, truncated: bool) -> str | None:
    """`body` decoded with `encoding`, or None if the label is unknown or the bytes
    do not fit it. A character cut in half by the size cap is dropped, not an error."""
    label = encoding.strip().lower()
    label = "windows-1252" if label in _WINDOWS_1252_ALIASES else label
    try:
        decoder = codecs.getincrementaldecoder(label)(errors="strict")
        return decoder.decode(body, final=not truncated)
    except (LookupError, UnicodeDecodeError):
        return None


def decode_html(body: bytes, header_charset: str | None = None, *, truncated: bool = False) -> str:
    """Decode an HTML page like a browser would, in order of authority: the charset
    from the Content-Type header, then a `<meta charset>` near the top, then UTF-8,
    then a statistical guess (trafilatura / charset_normalizer). Never raises."""
    candidates = []
    if header_charset:
        candidates.append(header_charset)
    if match := _META_CHARSET.search(body[:META_SCAN_BYTES]):
        candidates.append(match.group(1).decode("ascii"))
    candidates.append("utf-8")
    for encoding in candidates:
        text = _decode_strict(body, encoding, truncated)
        if text is not None:
            return text
    from trafilatura.utils import decode_file  # lazy: trafilatura is slow to import

    return decode_file(bytes(body))


def fetch_html(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_seconds: float = MAX_FETCH_SECONDS,
    max_bytes: int = MAX_BYTES,
) -> str:
    """Download an HTML page (at most `max_bytes`) and return it decoded (`decode_html`).

    `timeout` bounds each network step; `max_seconds` bounds the whole download
    (checked as each chunk arrives, so the worst case is about `max_seconds + timeout`),
    so a server that trickles bytes cannot hold a reader thread for long.

    Raises:
        FetchError: Non-public or non-http URL, network/HTTP error, non-HTML content,
            or the download took longer than `max_seconds`.
    """
    deadline = time.monotonic() + max_seconds
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
            event_hooks={"request": [_check_request]},
        ) as client, client.stream("GET", url) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type and content_type not in HTML_TYPES:
                raise FetchError(f"unsupported content type {content_type!r}")
            body = bytearray()
            truncated = False
            for chunk in response.iter_bytes():  # decompressed (gzip/br), not yet decoded to text
                if time.monotonic() > deadline:
                    raise FetchError(f"download took longer than {max_seconds:g}s")
                body.extend(chunk)
                if len(body) >= max_bytes:
                    truncated = True
                    del body[max_bytes:]
                    break
            # charset_encoding is None when the header names no charset (unlike
            # response.encoding, which then silently falls back to UTF-8).
            return decode_html(bytes(body), response.charset_encoding, truncated=truncated)
    except httpx.HTTPError as exc:
        raise FetchError(f"{type(exc).__name__}: {exc}") from exc


def extract_text(html: str, url: str | None = None) -> str:
    """Main text of an HTML page (empty string if none was found)."""
    import trafilatura  # imported lazily: it is slow to import

    text = trafilatura.extract(
        html, url=url, include_comments=False, include_tables=True, favor_precision=True
    )
    return (text or "").strip()


# Default for `cache=`: use the cache configured by the settings.
USE_SETTINGS: Any = object()


@dataclass(frozen=True)
class PageText:
    """A page's main text and when it was actually downloaded (UTC).

    On a cache hit `fetched_at` is when the cached copy was downloaded, not now, so a
    reference list can show the real retrieval date.
    """

    text: str
    fetched_at: datetime


# Every page read (reader node and `read_page`) goes through here, so it is traced once
# per page as a "read_page" tool call in LangSmith (T043 system metrics).
@traceable(run_type="tool", name="read_page")
def read_page_entry(
    url: str, *, timeout: float = DEFAULT_TIMEOUT, cache: DiskCache | None = USE_SETTINGS
) -> PageText:
    """Fetch `url` (or take it from the disk cache) and return its text with its download time.

    Args:
        cache: Disk cache to use; by default the configured one (None if disabled).
            Pass None to bypass it.

    Raises:
        FetchError: The page could not be fetched or has no readable text.
    """
    if cache is USE_SETTINGS:
        cache = get_cache()
    key = normalize_url(url)
    if cache is not None:
        entry = cache.get_entry(PAGE_NAMESPACE, key)
        # A blank or non-string value (corrupt or foreign entry) is ignored: fetch again.
        if entry is not None and isinstance(entry[0], str) and entry[0].strip():
            return PageText(text=entry[0], fetched_at=entry[1])
    text = extract_text(fetch_html(url, timeout=timeout), url)
    if not text:
        raise FetchError("no readable text on the page")
    if cache is not None:
        cache.set(PAGE_NAMESPACE, key, text)
    return PageText(text=text, fetched_at=datetime.now(timezone.utc))


def read_page(url: str, *, timeout: float = DEFAULT_TIMEOUT, cache: DiskCache | None = USE_SETTINGS) -> str:
    """Fetch `url` and return its main text (from the disk cache when it holds the page).

    Raises:
        FetchError: The page could not be fetched or has no readable text.
    """
    return read_page_entry(url, timeout=timeout, cache=cache).text


__all__ = [
    "FetchError",
    "PageText",
    "check_public_url",
    "decode_html",
    "extract_text",
    "fetch_html",
    "read_page",
    "read_page_entry",
]
