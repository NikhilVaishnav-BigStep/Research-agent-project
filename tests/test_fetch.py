"""tools/fetch.py tests. HTTP goes through httpx.MockTransport and DNS is faked,
so no network calls are made."""

import socket

import httpx
import pytest

from tools import fetch
from tools.fetch import FetchError, check_public_url, extract_text, fetch_html, read_page

ARTICLE = """<html><head><title>EV sales</title></head><body>
<nav>Home | About | Contact</nav>
<article><h1>Electric two-wheelers in India</h1>
<p>Electric two-wheeler sales in India crossed one million units in 2025, according to the
government's Vahan registration dashboard, with Ola Electric, TVS and Bajaj leading.</p>
<p>The FAME II subsidy scheme ended in March 2024 and was replaced by the EMPS scheme, which
offered a smaller per-vehicle incentive to buyers of electric scooters and motorcycles.</p>
</article><footer>Copyright 2026. All rights reserved.</footer></body></html>"""


def fake_dns(mapping: dict[str, str]):
    def getaddrinfo(host, port, *args, **kwargs):
        if host not in mapping:
            raise socket.gaierror(f"unknown host {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (mapping[host], port))]

    return getaddrinfo


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    monkeypatch.setattr(
        fetch.socket,
        "getaddrinfo",
        fake_dns({"example.com": "93.184.216.34", "news.example.org": "93.184.216.35", "intranet": "10.0.0.5"}),
    )


def use_transport(monkeypatch, handler):
    """Route every httpx.Client created by tools.fetch through `handler`."""
    real_client = httpx.Client

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(fetch.httpx, "Client", client)


def html_response(body: str = ARTICLE, status: int = 200, content_type: str = "text/html; charset=utf-8"):
    return httpx.Response(status, headers={"content-type": content_type}, content=body.encode("utf-8"))


# ---------------------------------------------------------------- URL checks


@pytest.mark.parametrize("url", ["https://example.com/a", "http://news.example.org:8080/x"])
def test_public_urls_pass(url):
    check_public_url(url)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://example.com/file", "scheme"),
        ("file:///etc/passwd", "scheme"),
        ("http:///nohost", "no host"),
        ("http://intranet/admin", "non-public"),
        ("http://missing.invalid/", "cannot resolve"),
    ],
)
def test_unsafe_or_unresolvable_urls_are_rejected(url, reason):
    with pytest.raises(FetchError, match=reason):
        check_public_url(url)


def test_loopback_and_link_local_are_rejected(monkeypatch):
    monkeypatch.setattr(fetch.socket, "getaddrinfo", fake_dns({"a": "127.0.0.1", "b": "169.254.169.254"}))
    for url in ("http://a/", "http://b/latest/meta-data"):
        with pytest.raises(FetchError, match="non-public"):
            check_public_url(url)


# ---------------------------------------------------------------- fetch_html


def test_fetch_html_returns_the_page_and_sends_a_user_agent(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return html_response()

    use_transport(monkeypatch, handler)
    assert "Electric two-wheelers" in fetch_html("https://example.com/ev")
    assert "ResearchPilot" in seen[0].headers["user-agent"]


def test_http_errors_become_fetch_errors(monkeypatch):
    use_transport(monkeypatch, lambda request: html_response(status=404))
    with pytest.raises(FetchError, match="404"):
        fetch_html("https://example.com/missing")


def test_network_errors_become_fetch_errors(monkeypatch):
    def handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    use_transport(monkeypatch, handler)
    with pytest.raises(FetchError, match="ConnectTimeout"):
        fetch_html("https://example.com/slow")


def test_non_html_is_rejected(monkeypatch):
    use_transport(monkeypatch, lambda request: html_response("%PDF-1.7", content_type="application/pdf"))
    with pytest.raises(FetchError, match="application/pdf"):
        fetch_html("https://example.com/report.pdf")


def test_body_is_capped(monkeypatch):
    use_transport(monkeypatch, lambda request: html_response("x" * 5000))
    assert len(fetch_html("https://example.com/big", max_bytes=1000)) == 1000


def test_redirect_to_private_host_is_blocked(monkeypatch):
    def handler(request):
        if request.url.host == "example.com":
            return httpx.Response(302, headers={"location": "http://intranet/secret"})
        raise AssertionError("the private host must never be requested")

    use_transport(monkeypatch, handler)
    with pytest.raises(FetchError, match="non-public"):
        fetch_html("https://example.com/redirect")


def test_private_url_is_never_requested(monkeypatch):
    def handler(request):
        raise AssertionError("must not be requested")

    use_transport(monkeypatch, handler)
    with pytest.raises(FetchError, match="non-public"):
        fetch_html("http://intranet/")


# ---------------------------------------------------------------- extraction


def test_extract_text_keeps_the_article_and_drops_boilerplate():
    text = extract_text(ARTICLE, "https://example.com/ev")
    assert "one million units in 2025" in text
    assert "EMPS scheme" in text
    assert "All rights reserved" not in text
    assert "Home | About" not in text


def test_extract_text_of_empty_page_is_empty():
    assert extract_text("<html><body></body></html>") == ""


def test_read_page_fetches_and_extracts(monkeypatch):
    use_transport(monkeypatch, lambda request: html_response())
    assert "one million units" in read_page("https://example.com/ev")


def test_read_page_without_text_raises(monkeypatch):
    use_transport(monkeypatch, lambda request: html_response("<html><body></body></html>"))
    with pytest.raises(FetchError, match="no readable text"):
        read_page("https://example.com/empty")
