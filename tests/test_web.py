"""The web frontend's routes (api/web.py): report view, Markdown download, static files. Offline."""

from fastapi.testclient import TestClient

from api.main import create_app
from api.runs import ResearchRuns
from api.schemas import RunResponse
from api.web import WEB_DIR, report_view, verified_report
from core.markdown import render_markdown
from core.models import Claim, Report, Section, SectionStatus, Source
from tests.test_api import approve, error_of, start
from tests.test_kb_api import NODES


def source(sid: str) -> Source:
    return Source(id=sid, url=f"https://example.com/{sid.lower()}", title=f"Title {sid}", content="text")


def run_with(*sections: Section, sources=("S1", "S2", "S3")) -> RunResponse:
    report = Report(topic="EVs", sections=list(sections), sources={s: source(s) for s in sources})
    return RunResponse(thread_id="t", status="completed", topic="EVs", outline=None, report=report, version=3, errors=[])


def verified(title: str, *claims: Claim) -> Section:
    return Section(title=title, claims=list(claims), status=SectionStatus.VERIFIED)


def texts(paragraph) -> list:
    """A paragraph as text and citation-number lists, e.g. ["Sales grew ", [1], "."]."""
    return [[c.number for c in s.citations] if s.citations else s.text for s in paragraph]


def finished(client: TestClient) -> str:
    thread_id = start(client)
    assert approve(client, thread_id).status_code == 202
    assert client.get(f"/research/{thread_id}").json()["status"] == "completed"
    return thread_id


def client_for() -> TestClient:
    return TestClient(create_app(ResearchRuns.in_memory(nodes=NODES)), raise_server_exceptions=False)


# ---------------------------------------------------------------------------- report view


def test_citations_are_numbered_by_first_use_across_the_report():
    run = run_with(
        verified("A", Claim(text="Third source first [S3]. Then two [S1, S3].", source_ids=["S3", "S1"])),
        verified("B", Claim(text="Again [S1] and a new one [S2].", source_ids=["S1", "S2"])),
    )
    view = report_view("t", run)

    assert texts(view.sections[0].paragraphs[0]) == ["Third source first ", [1], ". Then two ", [2, 1], "."]
    assert texts(view.sections[1].paragraphs[0]) == ["Again ", [2], " and a new one ", [3], "."]
    assert [(r.number, r.source_id) for r in view.references] == [(1, "S3"), (2, "S1"), (3, "S2")]
    first = view.sections[0].paragraphs[0][1].citations[0]
    assert (first.title, first.url) == ("Title S3", "https://example.com/s3")
    assert view.references[0].domain == "example.com" and len(view.references[0].retrieved) == 10
    assert (view.thread_id, view.topic, view.version) == ("t", "EVs", 3)


def test_view_numbers_match_the_markdown_download():
    run = run_with(
        verified("A", Claim(text="x [S2]. y [S1].", source_ids=["S2", "S1"])),
        verified("B", Claim(text="z [S3, S2].", source_ids=["S3", "S2"])),
    )
    view = report_view("t", run)
    markdown = render_markdown(verified_report(run))
    for reference in view.references:
        assert f"{reference.number}. [{reference.title}]({reference.url})" in markdown


def test_unbacked_markers_are_removed_and_unmarked_citations_appended():
    claim = Claim(text="Sales grew [S9] . Prices fell.", source_ids=["S1"])  # [S9] has no backing; S1 has no marker
    view = report_view("t", run_with(verified("A", claim)))
    assert texts(view.sections[0].paragraphs[0]) == ["Sales grew. Prices fell. ", [1]]


def test_whitespace_is_collapsed_and_trimmed():
    claim = Claim(text="  Sales   grew\n\n fast [S1]  ", source_ids=["S1"])
    view = report_view("t", run_with(verified("A", claim)))
    assert texts(view.sections[0].paragraphs[0]) == ["Sales grew fast ", [1]]


def test_only_verified_sections_with_claims_are_shown():
    claim = Claim(text="x [S1].", source_ids=["S1"])
    run = run_with(
        verified("Checked", claim),
        Section(title="Unchecked", claims=[Claim(text="y [S2].", source_ids=["S2"])], status=SectionStatus.DRAFTED),
        Section(title="Planned"),
    )
    view = report_view("t", run)
    assert [s.title for s in view.sections] == ["Checked"]
    assert [r.source_id for r in view.references] == ["S1"]  # the drafted section's source is not listed


def test_nothing_verified_gives_an_empty_view():
    run = run_with(Section(title="Planned"))
    assert verified_report(run) is None
    view = report_view("t", run)
    assert view.sections == [] and view.references == [] and view.topic == "EVs"


def test_text_is_passed_through_unescaped_for_the_page_to_show_as_text():
    claim = Claim(text="<b>bold</b> & [link](https://evil.example) [S1].", source_ids=["S1"])
    view = report_view("t", run_with(verified("A <i>", claim)))
    assert view.sections[0].title == "A <i>"
    assert texts(view.sections[0].paragraphs[0])[0] == "<b>bold</b> & [link](https://evil.example) "


# --------------------------------------------------------------------------------- routes


def test_view_route_returns_the_finished_report():
    client = client_for()
    thread_id = finished(client)

    body = client.get(f"/research/{thread_id}/view").json()

    assert [s["title"] for s in body["sections"]] == ["Market", "Policy"]
    assert body["sections"][0]["paragraphs"][0][1]["citations"][0]["number"] == 1
    assert [r["source_id"] for r in body["references"]] == ["S1", "S2"]
    assert body["thread_id"] == thread_id


def test_view_route_is_empty_while_the_outline_waits():
    client = client_for()
    thread_id = start(client)
    body = client.get(f"/research/{thread_id}/view").json()
    assert body["sections"] == [] and body["references"] == []


def test_download_is_the_rendered_markdown_as_an_attachment():
    client = client_for()
    thread_id = finished(client)

    response = client.get(f"/research/{thread_id}/report.md")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/markdown; charset=utf-8"
    assert response.headers["content-disposition"] == f'attachment; filename="report-{thread_id}.md"'
    assert "## Market" in response.text and "## References" in response.text
    assert "EV sales grew 40% in 2025 [1]." in response.text  # markers renumbered, not [S1]


def test_download_needs_a_verified_report():
    client = client_for()
    thread_id = start(client)  # planned, nothing written
    error_of(client.get(f"/research/{thread_id}/report.md"), 404, "NOT_FOUND")


def test_unknown_run_is_404_in_the_common_format():
    client = client_for()
    error_of(client.get("/research/nope/view"), 404, "NOT_FOUND")
    error_of(client.get("/research/nope/report.md"), 404, "NOT_FOUND")


# -------------------------------------------------------------------------------- frontend


def test_root_redirects_to_the_frontend():
    response = client_for().get("/", follow_redirects=False)
    assert response.status_code == 307 and response.headers["location"] == "/app/"


def test_frontend_files_are_served_with_security_headers():
    client = client_for()
    page = client.get("/app/")
    assert page.status_code == 200 and "<title>ResearchPilot</title>" in page.text
    for path in ("/app/", "/app/js/app.js", "/app/css/base.css"):
        headers = client.get(path).headers
        assert "default-src 'self'" in headers["content-security-policy"]
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["cache-control"] == "no-cache"
    error_of(client.get("/app/js/missing.js"), 404, "NOT_FOUND")


def test_only_frontend_file_types_are_served():
    """ui/ is also a Python package: its .py and cache files must not be downloadable."""
    client = client_for()
    assert (WEB_DIR / "__init__.py").is_file()
    for path in ("/app/__init__.py", "/app/__pycache__/", "/app/js", "/app/../core/config.py", "/app/.env"):
        assert client.get(path).status_code == 404, path


def test_page_has_no_inline_script_or_style_and_loads_only_its_own_files():
    """The Content-Security-Policy allows only same-origin files; the page must fit it."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert "<style" not in html and " style=" not in html and "onclick=" not in html
    assert "http://" not in html and "https://" not in html
    scripts = [line for line in html.splitlines() if "<script" in line]
    # theme.js runs in <head> so a saved dark theme never flashes light; app.js is the module.
    assert scripts == ['  <script src="js/theme.js"></script>', '  <script type="module" src="js/app.js"></script>']
    for script in (WEB_DIR / "js").rglob("*.js"):
        code = script.read_text(encoding="utf-8")
        # Text from the API is only ever set as text.
        assert ".innerHTML" not in code and ".outerHTML" not in code and "insertAdjacentHTML" not in code, script.name


def test_frontend_routes_stay_out_of_the_api_docs():
    paths = client_for().get("/openapi.json").json()["paths"]
    assert "/" not in paths
    assert "/research/{thread_id}/view" in paths and "/research/{thread_id}/report.md" in paths
