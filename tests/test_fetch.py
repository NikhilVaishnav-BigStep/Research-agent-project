"""tools/fetch.py tests. HTTP goes through httpx.MockTransport and DNS is faked,
so no network calls are made."""

import socket

import httpx
import pytest

from tools import fetch
from tools.fetch import FetchError, check_public_url, decode_html, extract_text, fetch_html, read_page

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


# ---------------------------------------------------------------- decoding (review #1)

FRENCH = "<p>Le café naïve à Noël coûte 5 €, déjà “très” cher.</p>"


def page(body: str, head: str = "") -> str:
    return f"<html><head>{head}</head><body>{body}</body></html>"


def bytes_response(body: bytes, content_type: str = "text/html"):
    return httpx.Response(200, headers={"content-type": content_type}, content=body)


@pytest.mark.parametrize(
    "head",
    [
        '<meta charset="windows-1252">',
        "<meta charset=windows-1252>",
        '<meta http-equiv="Content-Type" content="text/html; charset=windows-1252">',
    ],
)
def test_meta_charset_is_used_when_the_header_has_none(monkeypatch, head):
    body = page(FRENCH, head).encode("cp1252")
    use_transport(monkeypatch, lambda request: bytes_response(body))
    html = fetch_html("https://example.com/fr")
    assert "café naïve à Noël coûte 5 €, déjà “très”" in html
    assert "�" not in html


def test_header_charset_wins_over_meta(monkeypatch):
    body = page(FRENCH, '<meta charset="utf-8">').encode("cp1252")
    use_transport(monkeypatch, lambda request: bytes_response(body, "text/html; charset=windows-1252"))
    assert "café" in fetch_html("https://example.com/fr")


def test_latin1_label_is_read_as_windows_1252():
    """Browsers treat iso-8859-1 as windows-1252, so curly quotes and € survive."""
    body = page("“quoted” 5 €").encode("cp1252")
    assert "“quoted” 5 €" in decode_html(body, "ISO-8859-1")


def test_undeclared_non_utf8_page_is_detected():
    text = "Le gouvernement a annoncé une prime à l'achat élevée pour les véhicules électriques. " * 20
    html = decode_html(page(f"<p>{text}</p>").encode("cp1252"))
    assert "annoncé une prime à l'achat élevée" in html
    assert "�" not in html


def test_wrong_or_unknown_labels_fall_back():
    body = page(FRENCH).encode("utf-8")
    assert "café" in decode_html(body, "no-such-charset")
    assert "café" in decode_html(page(FRENCH, '<meta charset="bogus">').encode("utf-8"))
    # A label the bytes do not fit (cp1252 has no 0x9D, which UTF-8 "”" contains) is skipped.
    assert "”" in decode_html(body, "windows-1252")


def test_character_cut_by_the_size_cap_is_dropped(monkeypatch):
    body = ("é" * 600).encode("utf-8")  # 1200 bytes; a cap at 1001 splits a character
    use_transport(monkeypatch, lambda request: bytes_response(body, "text/html; charset=utf-8"))
    html = fetch_html("https://example.com/big", max_bytes=1001)
    assert html == "é" * 500


def test_gzip_pages_are_decompressed(monkeypatch):
    import gzip

    body = gzip.compress(page(FRENCH, '<meta charset="windows-1252">').encode("cp1252"))
    use_transport(
        monkeypatch,
        lambda request: httpx.Response(
            200, headers={"content-type": "text/html", "content-encoding": "gzip"}, content=body
        ),
    )
    assert "café naïve" in fetch_html("https://example.com/gz")


def test_extracted_text_of_a_windows_1252_page_is_clean(monkeypatch):
    article = "<article>" + "".join(f"<p>{FRENCH[3:-4]} Paragraphe {i}.</p>" for i in range(5)) + "</article>"
    body = page(article, '<meta charset="windows-1252">').encode("cp1252")
    use_transport(monkeypatch, lambda request: bytes_response(body))
    text = read_page("https://example.com/fr")
    assert "café naïve" in text and "�" not in text


# ---------------------------------------------------------------- total deadline (review #2)


class FakeClock:
    """time.monotonic() that advances `step` seconds per call."""

    def __init__(self, step: float):
        self.now, self.step = 0.0, step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def trickle(n_chunks: int):
    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/html"}, content=iter([b"<p>x</p>"] * n_chunks))

    return handler


def test_slow_trickling_download_hits_the_total_deadline(monkeypatch):
    monkeypatch.setattr(fetch.time, "monotonic", FakeClock(step=5))  # each chunk "takes" 5s
    use_transport(monkeypatch, trickle(100))
    with pytest.raises(FetchError, match="longer than 20s"):
        fetch_html("https://example.com/slow")


def test_download_within_the_deadline_succeeds(monkeypatch):
    monkeypatch.setattr(fetch.time, "monotonic", FakeClock(step=1))
    use_transport(monkeypatch, trickle(5))
    assert fetch_html("https://example.com/ok", max_seconds=20) == "<p>x</p>" * 5
