"""Fetch a web page and extract its main text.

    from tools.fetch import read_page

    text = read_page("https://example.com/article")   # main article text, no boilerplate

`fetch_html` downloads the page with httpx (timeout, size cap, HTML only) and
`extract_text` pulls the main content out with trafilatura (no navigation, ads or
comments). `read_page` does both and raises `FetchError` when the page cannot be
fetched or has no readable text. Every failure the caller should treat as "this
source is unreadable" is a `FetchError`; anything else is a bug and propagates.

Safety: URLs come from web search results, so they are untrusted. Only http(s)
URLs whose host resolves to public IP addresses are fetched, and every redirect
hop is checked again, so a result cannot make the agent read localhost or a
private network (SSRF). The check resolves DNS before the request, so it does not
defend against DNS rebinding; it is meant to stop accidental and casual misuse.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

DEFAULT_TIMEOUT = 10.0
MAX_BYTES = 2_000_000  # stop downloading after ~2 MB; article text is far smaller
USER_AGENT = "Mozilla/5.0 (compatible; ResearchPilot/0.1; research assistant)"
HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})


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


def fetch_html(url: str, *, timeout: float = DEFAULT_TIMEOUT, max_bytes: int = MAX_BYTES) -> str:
    """Download an HTML page (at most `max_bytes`) and return it decoded.

    Raises:
        FetchError: Non-public or non-http URL, network/HTTP error, or non-HTML content.
    """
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
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) >= max_bytes:
                    del body[max_bytes:]
                    break
            return body.decode(response.encoding or "utf-8", errors="replace")
    except httpx.HTTPError as exc:
        raise FetchError(f"{type(exc).__name__}: {exc}") from exc


def extract_text(html: str, url: str | None = None) -> str:
    """Main text of an HTML page (empty string if none was found)."""
    import trafilatura  # imported lazily: it is slow to import

    text = trafilatura.extract(
        html, url=url, include_comments=False, include_tables=True, favor_precision=True
    )
    return (text or "").strip()


def read_page(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> str:
    """Fetch `url` and return its main text.

    Raises:
        FetchError: The page could not be fetched or has no readable text.
    """
    text = extract_text(fetch_html(url, timeout=timeout), url)
    if not text:
        raise FetchError("no readable text on the page")
    return text


__all__ = ["FetchError", "check_public_url", "extract_text", "fetch_html", "read_page"]
