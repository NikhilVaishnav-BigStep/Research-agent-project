"""End-to-end: the web frontend (ui/) in Chromium, against the real API with stub agent nodes.

`uv run pytest -m e2e`. See tests/e2e/conftest.py (the server) and tests/e2e/stub_app.py
(topic markers that choose a path, and the offline chat, change-request and analysis stubs).
"""

import re

import httpx
import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

RUN_SECONDS = 30_000  # ms; the stub run takes well under a second, [slow] about 4 s


def start_run(page: Page, topic: str) -> None:
    page.goto("/")
    page.get_by_label("Topic").fill(topic)
    page.get_by_role("button", name="Plan report").click()


def finished_run(page: Page, topic: str) -> str:
    """Plan, approve and wait for the report. Returns the run ID."""
    start_run(page, topic)
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text("The report is ready").first).to_be_visible(timeout=RUN_SECONDS)
    return run_id(page)


def run_id(page: Page) -> str:
    return page.locator(".run-id code").first.inner_text().strip()


def open_page(page: Page, title: str) -> None:
    menu = page.get_by_role("button", name="Open menu")
    if menu.is_visible():  # tablet and phone: the sidebar is a drawer
        menu.click()
    page.get_by_role("navigation", name="Pages").get_by_role("link", name=title, exact=True).click()
    expect(page.get_by_role("heading", name=title, exact=True, level=1)).to_be_visible()


def alert(page: Page, kind: str):
    return page.locator(f".alert-{kind}")


# ------------------------------------------------------------------------------ shell


def test_root_redirects_to_the_app_with_security_headers(api_url: str):
    response = httpx.get(f"{api_url}/", follow_redirects=False)
    assert response.status_code == 307 and response.headers["location"] == "/app/"

    page = httpx.get(f"{api_url}/app/")
    assert page.status_code == 200 and "<title>ResearchPilot</title>" in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-content-type-options"] == "nosniff"
    assert httpx.get(f"{api_url}/app/js/app.js").headers["content-type"].startswith("text/javascript")


def test_every_page_is_reachable_from_the_sidebar(page: Page):
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto("/")
    expect(page).to_have_url(re.compile(r"/app/"))
    expect(page.get_by_role("heading", name="Research", level=1)).to_be_visible()
    expect(page.get_by_text("1. Plan")).to_be_visible()  # how it works, before any run
    for title, text in [
        ("Analysis", "Sentiment and recommendations for a finished report appear here"),
        ("Chat", "Ask questions about a finished report here"),
        ("Evaluation", "uv run python -m eval.run"),
        ("Report", "Start a run on the Research page first"),
    ]:
        open_page(page, title)
        expect(page.get_by_text(text).first).to_be_visible()
        expect(page.get_by_role("link", name=title, exact=True)).to_have_attribute("aria-current", "page")
        expect(page).to_have_title(f"{title} · ResearchPilot")
    assert errors == []


def test_empty_topic_asks_for_one(page: Page):
    start_run(page, "   ")
    expect(alert(page, "warning")).to_have_text("Enter a topic first.")


def test_layout_adapts_to_a_phone(page: Page):
    page.set_viewport_size({"width": 390, "height": 800})
    finished_run(page, "Phone layout")
    open_page(page, "Report")
    expect(page.get_by_role("heading", name="References")).to_be_visible()
    # Nothing is wider than the screen, and the contents list (desktop only) is hidden.
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    expect(page.locator(".toc")).to_be_hidden()


def test_sidebar_collapses_to_a_rail_and_the_choice_is_remembered(page: Page):
    page.set_viewport_size({"width": 1400, "height": 800})
    page.goto("/")
    sidebar = page.locator("#sidebar")
    expect(sidebar).to_have_css("width", "248px")
    expect(page.get_by_role("button", name="Close menu")).to_be_hidden()  # drawer-only control
    page.get_by_role("button", name="Collapse sidebar").click()
    expect(page.get_by_role("button", name="Expand sidebar")).to_have_attribute("aria-expanded", "false")
    expect(sidebar).to_have_css("width", "72px")
    expect(page.locator(".brand-name")).to_be_hidden()
    # Links stay reachable by name (icons only) and still navigate.
    page.get_by_role("link", name="Chat", exact=True).click()
    expect(page.get_by_role("heading", name="Chat", level=1)).to_be_visible()
    page.reload()
    expect(page.get_by_role("button", name="Expand sidebar")).to_be_visible()
    page.get_by_role("button", name="Expand sidebar").click()
    expect(sidebar).to_have_css("width", "248px")
    expect(page.locator(".brand-name")).to_be_visible()


def test_drawer_opens_on_a_phone_and_closes_after_choosing_a_page(page: Page):
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto("/")
    expect(page.locator(".sidebar")).to_be_hidden()
    expect(page.get_by_role("button", name="Collapse sidebar")).to_be_hidden()
    page.get_by_role("button", name="Open menu").click()
    expect(page.get_by_role("navigation", name="Pages")).to_be_visible()
    expect(page.get_by_role("button", name="Open menu")).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Escape")
    expect(page.locator(".sidebar")).to_be_hidden()
    page.get_by_role("button", name="Open menu").click()
    page.locator("#scrim").click(position={"x": 370, "y": 400})
    expect(page.locator(".sidebar")).to_be_hidden()
    page.get_by_role("button", name="Open menu").click()
    page.get_by_role("link", name="Evaluation", exact=True).click()
    expect(page.get_by_role("heading", name="Evaluation", level=1)).to_be_visible()
    expect(page.locator(".sidebar")).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_dark_theme_toggle_applies_and_is_remembered(page: Page):
    page.goto("/")
    html = page.locator("html")
    body = page.locator("body")
    expect(body).to_have_css("background-color", "rgb(245, 243, 238)")
    page.get_by_role("button", name="Switch to dark mode").first.click()
    expect(html).to_have_attribute("data-theme", "dark")
    expect(body).to_have_css("background-color", "rgb(17, 21, 29)")
    page.reload()
    expect(html).to_have_attribute("data-theme", "dark")  # set before first paint by theme.js
    page.get_by_role("button", name="Switch to light mode").first.click()
    expect(html).to_have_attribute("data-theme", "light")


def test_dark_theme_follows_the_system_until_a_choice_is_made(page: Page):
    page.emulate_media(color_scheme="dark")
    page.goto("/")
    assert page.evaluate("document.documentElement.dataset.theme") is None
    expect(page.locator("body")).to_have_css("background-color", "rgb(17, 21, 29)")
    expect(page.get_by_role("button", name="Switch to light mode").first).to_be_visible()


# -------------------------------------------------------------------------- happy path


def test_topic_to_approved_outline_to_report_and_download(page: Page):
    start_run(page, "Electric two-wheelers in India")

    # Outline review: both planned sections, with description and subtopics.
    expect(page.get_by_text("Outline ready: review it and approve")).to_be_visible()
    expect(page.locator(".pill")).to_have_text("Awaiting approval")
    outline = page.locator(".outline-item")
    expect(outline).to_have_count(2)
    expect(outline.nth(0)).to_contain_text("Market overview")
    expect(outline.nth(0)).to_contain_text("Sales and growth.")
    expect(outline.nth(0).locator(".chip")).to_have_text(["Sales", "Models"])
    expect(outline.nth(1)).to_contain_text("Charging and risks")
    expect(page.locator(".step-current")).to_contain_text("Review")

    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text("The report is ready (2 of 2 sections verified)").first).to_be_visible(timeout=RUN_SECONDS)
    expect(page.get_by_text("Done: 2 of 2 sections verified.")).to_be_visible()
    expect(page.locator(".pill")).to_have_text("Report ready")
    expect(page.locator(".step-done")).to_have_count(4)
    thread_id = run_id(page)
    expect(page.locator("#current-run-id")).to_have_text(thread_id)

    # The link in the message opens the Report page, which follows the same run.
    page.get_by_role("link", name="Open the report").click()
    expect(page.get_by_label("Run ID", exact=True)).to_have_value(thread_id)
    report = page.locator("article.report")
    expect(report.get_by_role("heading", name="Electric two-wheelers in India")).to_be_visible()
    expect(report.get_by_role("heading", name="Market overview")).to_be_visible()
    expect(report.get_by_role("heading", name="References")).to_be_visible()
    expect(report.get_by_text("Electric two-wheeler sales grew 40% in 2025")).to_be_visible()
    # Citations are numbered by first use, link to their sources and open in a new tab.
    first = report.locator(".cite-link").first
    expect(first).to_have_text("1")
    expect(first).to_have_attribute("href", "https://example.com/ev-market")
    expect(first).to_have_attribute("target", "_blank")
    expect(first).to_have_attribute("rel", "noopener noreferrer")
    expect(report.locator('.cite-link[href="https://example.org/charging"]')).to_have_text("2")
    expect(report.get_by_text("[S1]")).to_have_count(0)
    references = report.locator(".reference-list li")
    expect(references).to_have_count(2)
    expect(references.first).to_contain_text("EV market report (example.com), retrieved")
    expect(page.locator(".toc a")).to_have_text(["Market overview", "Charging and risks", "References"])

    with page.expect_download() as info:
        page.get_by_role("link", name="Download Markdown").click()
    download = info.value
    assert download.suggested_filename == f"report-{thread_id}.md"
    markdown = open(download.path(), encoding="utf-8").read()
    assert markdown.startswith("# Electric two-wheelers in India")
    assert "## Market overview" in markdown and "## References" in markdown
    assert "[S1]" not in markdown and "[1]" in markdown
    assert "1. [EV market report](https://example.com/ev-market) (example.com)" in markdown


def test_topic_markup_is_shown_as_text_not_rendered(page: Page):
    topic = '**bold** <b>tag</b> <img src=x onerror="window.pwned=1"> [link](https://evil.example)'
    start_run(page, topic)
    expect(page.locator(".run-topic").first).to_have_text(topic)
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text("The report is ready").first).to_be_visible(timeout=RUN_SECONDS)

    open_page(page, "Report")
    report = page.locator("article.report")
    expect(report.get_by_role("heading", level=1)).to_have_text(topic)
    expect(report.get_by_text(f"Topic as written: {topic}")).to_be_visible()
    # Report text is never parsed as HTML or Markdown: no tags, no script, no injected link.
    expect(report.locator("b, strong, img")).to_have_count(0)
    expect(page.locator('a[href*="evil.example"]')).to_have_count(0)
    assert page.evaluate("window.pwned") is None


def test_running_run_shows_progress_until_done(page: Page):
    start_run(page, "Slow topic [slow]")
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text(re.compile(r"Researching: 0 of 2 sections verified"))).to_be_visible(timeout=RUN_SECONDS)
    expect(page.locator(".pill")).to_have_text("Researching")
    expect(page.locator(".status-chip")).to_have_count(2)  # each planned section and how far it is
    expect(page.get_by_text("The report is ready").first).to_be_visible(timeout=RUN_SECONDS)


def test_run_survives_a_reload_and_report_opens_an_earlier_run_by_id(page: Page, browser, base_url: str):
    thread_id = finished_run(page, "Earlier run")

    page.reload()  # the run is remembered for this tab
    expect(page.locator(".run-topic").first).to_have_text("Earlier run")
    expect(page.get_by_text("The report is ready").first).to_be_visible()

    # A new browser session knows nothing of the run, until its ID is pasted.
    other = browser.new_context(base_url=base_url).new_page()
    other.goto("/")
    open_page(other, "Report")
    expect(other.get_by_text("Start a run on the Research page first")).to_be_visible()
    other.get_by_label("Run ID", exact=True).fill(thread_id)
    other.get_by_label("Run ID", exact=True).press("Enter")
    expect(other.locator("article.report").get_by_role("heading", name="Earlier run")).to_be_visible()
    expect(other.get_by_role("link", name="Download Markdown")).to_be_visible()
    other.context.close()


def test_pages_follow_a_new_research_run_but_keep_one_opened_on_purpose(page: Page):
    first = finished_run(page, "First run")
    second = finished_run(page, "Second run")

    # Report follows the Research page's run...
    open_page(page, "Report")
    expect(page.get_by_label("Run ID", exact=True)).to_have_value(second)
    # ...until an earlier run is opened on purpose; then Report, Analysis and Chat stay on it.
    page.get_by_label("Run ID", exact=True).fill(first)
    page.get_by_role("button", name="Open").click()
    expect(page.locator("article.report").get_by_role("heading", name="First run")).to_be_visible()
    for title in ("Chat", "Analysis", "Report"):
        open_page(page, title)
        expect(page.get_by_label("Run ID", exact=True)).to_have_value(first)
    # The Research page still follows its own run,
    open_page(page, "Research")
    expect(page.locator(".run-topic").first).to_have_text("Second run")
    # and a run started there wins again.
    third = finished_run(page, "Third run")
    open_page(page, "Report")
    expect(page.get_by_label("Run ID", exact=True)).to_have_value(third)


# ------------------------------------------------------------------------ outline editing


def edit_row(page: Page, legend: str, nth: int = 0):
    return page.locator("fieldset.edit-row").filter(has_text=legend).nth(nth)


def test_outline_can_be_edited_before_approval(page: Page):
    """Rename, reorder and add sections; the run continues with the edited outline."""
    start_run(page, "Edited outline")
    page.get_by_text("Edit the outline before approving").click()

    first, second = edit_row(page, "Section 1"), edit_row(page, "Section 2")
    expect(first.get_by_label("Title")).to_have_value("Market overview")
    expect(first.get_by_label("Subtopics")).to_have_value("Sales; Models")
    first.get_by_label("Title").fill("Market today")
    first.get_by_label("Position").fill("2")
    second.get_by_label("Position").fill("1")
    new = edit_row(page, "New section")
    new.get_by_label("Title").fill("Policy outlook")
    new.get_by_label("Subtopics").fill("subsidies;  tax ")

    page.get_by_role("button", name="Continue with the edited outline").click()
    expect(page.get_by_text("Done: 3 of 3 sections verified.")).to_be_visible(timeout=RUN_SECONDS)
    page.get_by_text("Outline", exact=True).click()
    outline = page.locator(".outline-item")
    expect(outline.locator("h3")).to_have_text(["Charging and risks", "Market today", "Policy outlook"])
    expect(outline.nth(2).locator(".chip")).to_have_text(["subsidies", "tax"])


def test_outline_edit_mistakes_are_explained(page: Page):
    start_run(page, "Outline mistakes")
    page.get_by_text("Edit the outline before approving").click()
    save = page.get_by_role("button", name="Continue with the edited outline")
    first, second = edit_row(page, "Section 1"), edit_row(page, "Section 2")

    second.get_by_label("Title").fill("market OVERVIEW")
    save.click()
    expect(alert(page, "error")).to_have_text("Rows 1 and 2 have the same title; section titles must differ.")

    second.get_by_label("Title").fill("")
    save.click()
    expect(alert(page, "error")).to_have_text("Row(s) 2 need a title (or clear them).")

    first.get_by_label("Remove this section").check()
    second.get_by_label("Remove this section").check()
    save.click()
    expect(alert(page, "error")).to_have_text("The outline needs at least one section.")
    expect(page.get_by_role("button", name="Approve outline and start research")).to_be_visible()  # still waiting


# ------------------------------------------------------------------------ change requests


def request_change(page: Page, instruction: str, section: str | None = None) -> None:
    form = page.locator("details").filter(has_text="Request a change")
    if not form.get_by_label("What should change?").is_visible():
        form.locator("summary").click()
    form.get_by_label("What should change?").fill(instruction)
    if section:
        form.get_by_label("Section").select_option(label=section)
    form.get_by_role("button", name="Request change").click()


def test_change_request_updates_one_section_and_marks_it(page: Page):
    finished_run(page, "Change requests")
    open_page(page, "Report")
    expect(page.get_by_text("Version 1")).to_be_visible()

    request_change(page, "   ")
    expect(alert(page, "warning")).to_have_text("Describe the change first.")

    request_change(page, "Replace the weak sources in section 2")
    banner = alert(page, "success")
    expect(banner).to_contain_text("Replaced the weak sources in Charging and risks.", timeout=RUN_SECONDS)
    expect(banner.locator("strong")).to_have_text("Charging and risks")
    expect(page.get_by_text("Version 2")).to_be_visible()
    updated = page.locator('[data-section="charging-and-risks"]')
    expect(updated.locator(".tag-updated")).to_have_text("updated")
    expect(updated).to_contain_text("Updated after the request (replace_sources)")
    expect(page.locator('[data-section="market-overview"] .tag-updated')).to_have_count(0)

    # The banner belongs to that version of the report: it survives a reload.
    page.reload()
    expect(alert(page, "success")).to_contain_text("Replaced the weak sources in")


def test_change_request_that_fails_or_is_unsupported_is_explained(page: Page):
    finished_run(page, "Change request problems")
    open_page(page, "Report")

    request_change(page, "Translate the report to French")
    expect(alert(page, "info")).to_contain_text("That kind of change isn't supported.", timeout=RUN_SECONDS)
    expect(alert(page, "info")).to_contain_text("Reason: Only section changes are supported.")

    # The section picker fixes the target; the stub's append flow finds nothing new to add.
    request_change(page, "Make it more detailed", section="Charging and risks")
    expect(alert(page, "error")).to_contain_text(
        "The change could not be applied; the report is unchanged.", timeout=RUN_SECONDS
    )
    expect(page.locator(".tag-updated")).to_have_count(0)


# --------------------------------------------------------------------------- analysis


def test_analysis_shows_sentiment_recommendations_and_sources(page: Page):
    finished_run(page, "Analysis of EVs")
    open_page(page, "Analysis")
    expect(alert(page, "info")).to_have_text("This report hasn't been analysed yet.")

    page.get_by_role("button", name="Run the analysis").click()
    expect(page.get_by_role("heading", name="Recommendations")).to_be_visible(timeout=RUN_SECONDS)

    overall = page.locator(".overall")
    expect(overall.locator(".badge")).to_have_text("Neutral")
    expect(overall).to_contain_text("Growth is offset by charging gaps.")

    rows = page.locator(".sentiment-row")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text("Market overview")
    expect(rows.nth(0).locator(".badge")).to_have_attribute("data-sentiment", "positive")
    expect(rows.nth(1).locator(".badge")).to_have_attribute("data-sentiment", "negative")
    expect(page.locator(".legend li")).to_have_text(["1 positive", "0 neutral", "1 negative"])

    cards = page.locator(".rec-card")
    expect(cards.locator("h3")).to_have_text(["Key takeaways", "Opportunities", "Risks", "Suggested next steps"])
    expect(cards.nth(2)).to_contain_text("Charging gaps may slow adoption.")
    expect(cards.nth(3).locator(".chip")).to_have_text(["Market overview", "Charging and risks"])  # traceable

    sources = page.locator(".source-row")
    expect(sources).to_have_count(2)
    expect(sources.nth(0).get_by_role("link", name="EV market report")).to_have_attribute(
        "href", "https://example.com/ev-market"
    )
    expect(sources.nth(0)).to_contain_text("positive 0.70 · neutral 0.20 · negative 0.10 · 3 passages")
    expect(sources.nth(1).locator(".badge")).to_have_text("Negative")

    # The stored analysis is shown again without re-running it.
    page.reload()
    expect(page.get_by_role("button", name="Run the analysis again")).to_be_visible()
    expect(page.locator(".rec-card")).to_have_count(4)


def test_analysis_warns_when_the_report_changed(page: Page):
    finished_run(page, "Stale analysis")
    open_page(page, "Analysis")
    page.get_by_role("button", name="Run the analysis").click()
    expect(page.get_by_role("heading", name="Recommendations")).to_be_visible(timeout=RUN_SECONDS)

    open_page(page, "Report")
    request_change(page, "Replace the weak sources in section 1")
    expect(alert(page, "success")).to_be_visible(timeout=RUN_SECONDS)

    open_page(page, "Analysis")
    expect(alert(page, "warning")).to_contain_text("The report has changed since this analysis")
    page.get_by_role("button", name="Run the analysis again").click()
    expect(alert(page, "warning")).to_have_count(0, timeout=RUN_SECONDS)


def test_analysis_needs_a_finished_report(page: Page):
    start_run(page, "Unfinished analysis topic")
    expect(page.get_by_role("button", name="Approve outline and start research")).to_be_visible(timeout=RUN_SECONDS)
    open_page(page, "Analysis")
    expect(page.get_by_text("The analysis needs a finished report with verified sections")).to_be_visible()
    expect(page.get_by_role("button", name="Run the analysis")).to_have_count(0)


# ------------------------------------------------------------------------------- chat


def ask(page: Page, question: str) -> None:
    box = page.get_by_label("Ask about the report")
    box.fill(question)
    box.press("Enter")


def test_chat_ingest_ask_follow_up_and_new_conversation(page: Page):
    """Add the finished report to the knowledge base, ask, see citation chips, get
    "I don't know" for something the report doesn't cover, start over."""
    finished_run(page, "Chat about EVs")

    open_page(page, "Chat")
    expect(page.get_by_text("Add the report to the knowledge base before asking")).to_be_visible(timeout=RUN_SECONDS)
    page.get_by_role("button", name="Add the report to the knowledge base").click()
    expect(page.get_by_text(re.compile(r"Added 2 sections \(\d+ passages\) to the knowledge base"))).to_be_visible(
        timeout=RUN_SECONDS
    )
    expect(page.get_by_role("button", name="Add the report again")).to_be_visible()

    ask(page, "How fast are sales growing?")
    answers = page.locator('.turn[data-role="assistant"]')
    expect(answers.first.get_by_text("The report covers this in Market overview")).to_be_visible(timeout=RUN_SECONDS)
    # The citation chip: [1], the section as a chip and its source as a link.
    chip = answers.first.locator(".citation")
    expect(chip.locator(".citation-number")).to_have_text("[1]")
    expect(chip.locator(".chip-section")).to_have_text("Market overview")
    expect(chip.get_by_role("link", name="EV market report")).to_have_attribute("href", "https://example.com/ev-market")

    ask(page, "Any bread?")
    expect(page.get_by_text("I don't know: the report doesn't cover that.")).to_be_visible(timeout=RUN_SECONDS)
    expect(page.get_by_text("Nothing in the report matched the question closely enough.")).to_be_visible()
    user_turns = page.locator('.turn[data-role="user"]')
    expect(user_turns).to_have_count(2)  # the history stays
    expect(user_turns.first).to_have_text("How fast are sales growing?")

    page.reload()  # the conversation is kept for this tab
    expect(page.locator('.turn[data-role="user"]')).to_have_count(2)

    page.get_by_role("button", name="New conversation").click()
    expect(page.locator(".turn")).to_have_count(0)


def test_each_run_has_its_own_conversation(page: Page):
    first = finished_run(page, "Conversation one")
    open_page(page, "Chat")
    page.get_by_role("button", name="Add the report to the knowledge base").click()
    expect(page.get_by_role("button", name="Add the report again")).to_be_visible(timeout=RUN_SECONDS)
    ask(page, "How fast are sales growing?")
    expect(page.locator(".citation")).to_be_visible(timeout=RUN_SECONDS)  # the answer has arrived

    finished_run(page, "Conversation two")
    open_page(page, "Chat")
    expect(page.locator(".turn")).to_have_count(0)  # the new run starts with no history
    expect(page.get_by_role("button", name="Add the report to the knowledge base")).to_be_visible()

    page.get_by_label("Run ID", exact=True).fill(first)
    page.get_by_role("button", name="Open").click()
    expect(page.locator('.turn[data-role="user"]')).to_have_text("How fast are sales growing?")


def test_chat_before_ingest_says_to_add_the_report(page: Page):
    finished_run(page, "Chat without ingest")
    open_page(page, "Chat")
    ask(page, "How fast are sales growing?")
    expect(alert(page, "warning")).to_contain_text("The knowledge base doesn't hold this report.", timeout=RUN_SECONDS)
    expect(page.locator(".turn")).to_have_count(0)


def test_chat_needs_a_finished_report(page: Page):
    start_run(page, "Unfinished chat topic")
    # Wait until the outline is planned: only then is the run ID stored for the Chat page.
    expect(page.get_by_role("button", name="Approve outline and start research")).to_be_visible(timeout=RUN_SECONDS)
    open_page(page, "Chat")
    expect(page.get_by_text("Chat needs a finished report with verified sections")).to_be_visible()
    expect(page.get_by_role("button", name="Add the report to the knowledge base")).to_have_count(0)


# ---------------------------------------------------------------------- failure paths


def test_planner_provider_error_is_explained(page: Page):
    start_run(page, "Topic [fail-planner]")
    expect(alert(page, "error")).to_have_text("The LLM provider failed or is unavailable. Try again later.")
    expect(page.locator(".run-id")).to_have_count(0)


def test_failed_run_is_shown_as_failed(page: Page):
    start_run(page, "Topic [fail-run]")
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(alert(page, "error")).to_have_text("run failed; details are in the server log", timeout=RUN_SECONDS)
    expect(page.locator(".pill")).to_have_text("Failed")

    open_page(page, "Report")
    expect(alert(page, "error")).to_have_text("run failed; details are in the server log")
    open_page(page, "Chat")
    expect(alert(page, "error")).to_have_text("run failed; details are in the server log")


def test_run_with_nothing_verified_says_there_is_no_report(page: Page):
    start_run(page, "Topic [empty]")
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(alert(page, "warning")).to_contain_text(
        "no section passed verification, so there is no report", timeout=RUN_SECONDS
    )
    open_page(page, "Report")
    expect(alert(page, "warning")).to_contain_text("so there is no report")
    expect(page.get_by_role("link", name="Download Markdown")).to_have_count(0)


def test_report_page_rejects_an_unknown_run_id(page: Page):
    page.goto("/")
    open_page(page, "Report")
    page.get_by_label("Run ID", exact=True).fill("no-such-run")
    page.get_by_role("button", name="Open").click()
    expect(alert(page, "error")).to_be_visible()
    expect(page.get_by_role("link", name="Download Markdown")).to_have_count(0)
    # A typo never replaces the run remembered for this tab.
    assert "no-such-run" not in page.evaluate("sessionStorage.getItem('researchpilot') || ''")


def test_page_explains_an_unreachable_server(page: Page):
    page.goto("/")
    page.route("**/research", lambda route: route.abort())  # as if the server had stopped
    page.get_by_label("Topic").fill("Anything")
    page.get_by_role("button", name="Plan report").click()
    expect(alert(page, "error")).to_contain_text("Cannot reach the ResearchPilot server. Is it still running?")
    expect(page.get_by_role("button", name="Plan report")).to_be_enabled()  # ready to try again


# ---------------------------------------------------------------------- live API server


def test_live_api_health_and_error_format(api_url: str):
    """The real uvicorn process: lifespan, routing and the common error body (T022)."""
    assert httpx.get(f"{api_url}/health").json() == {"status": "ok"}

    missing = httpx.get(f"{api_url}/research/no-such-run")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"
    assert httpx.get(f"{api_url}/research/no-such-run/view").json()["error"]["code"] == "NOT_FOUND"
    assert httpx.get(f"{api_url}/research/no-such-run/report.md").status_code == 404
    assert httpx.get(f"{api_url}/nope").json()["error"]["code"] == "NOT_FOUND"

    invalid = httpx.post(f"{api_url}/research", json={"topic": ""})
    body = invalid.json()["error"]
    assert invalid.status_code == 422 and body["code"] == "VALIDATION_ERROR" and body["fields"]

    assert httpx.get(f"{api_url}/openapi.json").json()["info"]["title"] == "ResearchPilot API"


# ------------------------------------------------------------------------------ evaluation page


def write_eval_csv(folder, name: str, rows: list[dict[str, str]]) -> None:
    import csv

    from eval.run import COLUMNS

    with (folder / f"{name}.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({"status": "ok", "error": "", **row})


def test_evaluation_page_without_results_says_how_to_run_it(page: Page, eval_results):
    page.goto("/")
    open_page(page, "Evaluation")
    expect(page.get_by_text("No evaluation results yet")).to_be_visible()
    expect(page.get_by_text("uv run python -m eval.run").first).to_be_visible()


def test_evaluation_page_shows_results_comparison_and_failed_topics(page: Page, eval_results):
    write_eval_csv(
        eval_results,
        "with-verify",
        [
            {"topic_id": "t1", "topic": "Solar storage", "groundedness": "0.9", "coverage": "0.8"},
            {"topic_id": "t2", "topic": "Grid batteries", "groundedness": "0.7", "coverage": "0.6"},
            {"topic_id": "t3", "topic": "Broken topic", "status": "error", "error": "RateLimitError: 429 quota used up"},
        ],
    )
    write_eval_csv(
        eval_results,
        "without-verify",
        [
            {"topic_id": "t1", "topic": "Solar storage", "groundedness": "0.5", "coverage": "0.8"},
            {"topic_id": "t2", "topic": "Grid batteries", "groundedness": "0.4", "coverage": "0.6"},
        ],
    )
    (eval_results / "comparison.md").write_text("# with verify vs without verify\n\nSaved report text.", encoding="utf-8")

    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto("/")
    open_page(page, "Evaluation")
    expect(page.get_by_text("No evaluation results yet")).to_have_count(0)

    expect(page.get_by_text("Solar storage").first).to_be_visible()  # per-topic rows
    expect(page.get_by_text("Grid batteries").first).to_be_visible()
    expect(page.get_by_text("Broken topic")).to_be_visible()  # a failed topic is shown, not hidden
    expect(page.get_by_text("RateLimitError: 429 quota used up")).to_be_visible()
    expect(page.locator(".chip", has_text="failed").first).to_be_visible()

    expect(page.get_by_text("With verify vs without verify").first).to_be_visible()  # the comparison
    expect(page.get_by_text("Means over the 2 topics both versions completed.")).to_be_visible()
    expect(page.get_by_text("Saved report text.")).to_be_visible()
    assert errors == []


def test_evaluation_page_refresh_picks_up_new_results(page: Page, eval_results):
    page.goto("/")
    open_page(page, "Evaluation")
    expect(page.get_by_text("No evaluation results yet")).to_be_visible()

    write_eval_csv(eval_results, "with-verify", [{"topic_id": "t1", "topic": "Fresh topic", "groundedness": "0.9"}])
    page.get_by_role("button", name="Refresh").click()
    expect(page.get_by_text("Fresh topic")).to_be_visible()
