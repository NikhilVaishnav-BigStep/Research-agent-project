"""End-to-end: the Streamlit UI in Chromium, against the real API with stub agent nodes.

`uv run pytest -m e2e`. See tests/e2e/conftest.py (servers) and tests/e2e/stub_app.py
(topic markers that choose a path).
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


def run_id(page: Page) -> str:
    text = page.get_by_text(re.compile(r"Run ID: ")).first.inner_text()
    return text.split("Run ID:")[1].strip()


def open_page(page: Page, title: str) -> None:
    page.get_by_test_id("stSidebarNav").get_by_role("link", name=title).click()


# ------------------------------------------------------------------------------ shell


def test_every_page_is_reachable_from_the_sidebar(page: Page):
    page.goto("/")
    expect(page.get_by_role("heading", name="Research")).to_be_visible()
    for title, text in [
        ("Analysis", "Sentiment and recommendations"),
        ("Chat", "Ask questions about a finished report here"),
        ("Evaluation", None),
        ("Report", "Start a run on the Research page first"),
    ]:
        open_page(page, title)
        expect(page.get_by_role("heading", name=title)).to_be_visible()
        if text:
            expect(page.get_by_text(text)).to_be_visible()


def test_empty_topic_asks_for_one(page: Page):
    start_run(page, "")
    expect(page.get_by_text("Enter a topic first.")).to_be_visible()


# -------------------------------------------------------------------------- happy path


def test_topic_to_approved_outline_to_report_and_download(page: Page):
    start_run(page, "Electric two-wheelers in India")

    # Outline review: both planned sections, numbered, with description and subtopics.
    expect(page.get_by_text("Outline ready: review it and approve")).to_be_visible()
    expect(page.get_by_text("1. Market overview")).to_be_visible()
    expect(page.get_by_text("2. Charging and risks")).to_be_visible()
    expect(page.get_by_text("Sales and growth.")).to_be_visible()

    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text("The report is ready (2 of 2 sections verified)")).to_be_visible(timeout=RUN_SECONDS)
    expect(page.get_by_text("Done: 2 of 2 sections verified.")).to_be_visible()
    thread_id = run_id(page)

    # The Report page follows the same run.
    open_page(page, "Report")
    expect(page.get_by_label("Run ID", exact=True)).to_have_value(thread_id)
    main = page.get_by_test_id("stMain")
    expect(main.get_by_role("heading", name="Electric two-wheelers in India")).to_be_visible()
    expect(main.get_by_role("heading", name="Market overview")).to_be_visible()
    expect(main.get_by_role("heading", name="References")).to_be_visible()
    expect(main.get_by_text("Electric two-wheeler sales grew 40% in 2025")).to_be_visible()
    # Citations are numbered by first use and link to their sources.
    expect(main.locator('a[href="https://example.com/ev-market"]').first).to_be_visible()
    expect(main.locator('a[href="https://example.org/charging"]').first).to_be_visible()
    expect(main.get_by_role("link", name="EV market report")).to_be_visible()

    with page.expect_download() as info:
        page.get_by_role("button", name="Download Markdown").click()
    download = info.value
    assert download.suggested_filename == f"report-{thread_id}.md"
    markdown = open(download.path(), encoding="utf-8").read()
    assert markdown.startswith("# Electric two-wheelers in India")
    assert "## Market overview" in markdown and "## References" in markdown
    assert "[S1]" not in markdown and "[1]" in markdown
    assert "1. [EV market report](https://example.com/ev-market) (example.com)" in markdown


def test_topic_markup_is_shown_as_text_not_rendered(page: Page):
    topic = "**bold** <b>tag</b> [link](https://evil.example)"
    start_run(page, topic)
    main = page.get_by_test_id("stMain")
    expect(main.get_by_text(topic, exact=True)).to_be_visible()
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text("The report is ready")).to_be_visible(timeout=RUN_SECONDS)

    open_page(page, "Report")
    expect(main.get_by_text(f"Topic as written: {topic}")).to_be_visible()
    expect(main.locator("b", has_text="tag")).to_have_count(0)
    expect(main.locator("strong", has_text="bold")).to_have_count(0)
    # `[link](url)` stays literal text, so report text can't disguise a link. Streamlit
    # (GFM) still auto-links a *bare* URL, but such a link always shows its own target.
    expect(main.get_by_role("link", name="link", exact=True)).to_have_count(0)
    for anchor in main.locator('a[href="https://evil.example"]').all():
        expect(anchor).to_have_text("https://evil.example")


def test_running_run_shows_progress_until_done(page: Page):
    start_run(page, "Slow topic [slow]")
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text(re.compile(r"Researching: 0 of 2 sections verified"))).to_be_visible(timeout=RUN_SECONDS)
    expect(page.get_by_text("The report is ready")).to_be_visible(timeout=RUN_SECONDS)


def test_report_page_opens_an_earlier_run_by_id(page: Page, browser, base_url: str):
    start_run(page, "Earlier run")
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text("The report is ready")).to_be_visible(timeout=RUN_SECONDS)
    thread_id = run_id(page)

    # A new browser session knows nothing of the run, until its ID is pasted.
    other = browser.new_context(base_url=base_url).new_page()
    other.goto("/")
    open_page(other, "Report")
    other.get_by_label("Run ID", exact=True).fill(thread_id)
    other.get_by_label("Run ID", exact=True).press("Enter")
    expect(other.get_by_test_id("stMain").get_by_role("heading", name="Earlier run")).to_be_visible()
    expect(other.get_by_role("button", name="Download Markdown")).to_be_visible()
    other.context.close()


# ------------------------------------------------------------------------------- chat


def ask(page: Page, question: str) -> None:
    box = page.get_by_test_id("stChatInputTextArea")
    box.fill(question)
    box.press("Enter")


def test_chat_ingest_ask_follow_up_and_new_conversation(page: Page):
    """T037: add the finished report to the knowledge base, ask, see citation chips,
    get "I don't know" for something the report doesn't cover, start over."""
    start_run(page, "Chat about EVs")
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text("The report is ready")).to_be_visible(timeout=RUN_SECONDS)

    open_page(page, "Chat")
    # Page-wide lookups: on the Chat page, locators scoped to `stMain` find nothing
    # (chat input and messages change the page layout), though the content is there.
    expect(page.get_by_text("Add the report to the knowledge base before asking")).to_be_visible(timeout=RUN_SECONDS)
    page.get_by_role("button", name="Add the report to the knowledge base").click()
    expect(page.get_by_text(re.compile(r"Added 2 sections \(\d+ passages\) to the knowledge base"))).to_be_visible(
        timeout=RUN_SECONDS
    )
    expect(page.get_by_role("button", name="Add the report again")).to_be_visible()

    ask(page, "How fast are sales growing?")
    answer = page.get_by_role("group", name="Chat message from assistant")
    expect(answer.get_by_text("The report covers this in Market overview")).to_be_visible(timeout=RUN_SECONDS)
    # The citation chip: [1], the section as a badge and its source as a link.
    expect(answer.get_by_text("Market overview", exact=True)).to_be_visible()
    expect(answer.get_by_role("link", name="EV market report")).to_have_attribute("href", "https://example.com/ev-market")

    ask(page, "Any bread?")
    expect(page.get_by_text("I don't know: the report doesn't cover that.")).to_be_visible(timeout=RUN_SECONDS)
    expect(page.get_by_text("Nothing in the report matched the question closely enough.")).to_be_visible()
    user_turns = page.get_by_role("group", name="Chat message from user")
    expect(user_turns).to_have_count(2)  # the history stays
    expect(user_turns.first).to_have_text("How fast are sales growing?")

    page.get_by_role("button", name="New conversation").click()
    expect(page.get_by_role("group", name="Chat message from user")).to_have_count(0)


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
    expect(page.get_by_text("The LLM provider failed or is unavailable. Try again later.")).to_be_visible()
    expect(page.get_by_text(re.compile("Run ID: "))).to_have_count(0)


def test_failed_run_is_shown_as_failed(page: Page):
    start_run(page, "Topic [fail-run]")
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_test_id("stMain").get_by_text("run failed; details are in the server log").first).to_be_visible(
        timeout=RUN_SECONDS
    )

    open_page(page, "Report")
    expect(page.get_by_test_id("stAlertContentError")).to_have_text("run failed; details are in the server log")


def test_run_with_nothing_verified_says_there_is_no_report(page: Page):
    start_run(page, "Topic [empty]")
    page.get_by_role("button", name="Approve outline and start research").click()
    expect(page.get_by_text("no section passed verification, so there is no report").first).to_be_visible(
        timeout=RUN_SECONDS
    )


def test_report_page_rejects_an_unknown_run_id(page: Page):
    page.goto("/")
    open_page(page, "Report")
    page.get_by_label("Run ID", exact=True).fill("no-such-run")
    page.get_by_label("Run ID", exact=True).press("Enter")
    expect(page.get_by_test_id("stAlertContentError")).to_be_visible()
    expect(page.get_by_role("button", name="Download Markdown")).to_have_count(0)


def test_ui_explains_an_unreachable_api(page: Page, ui_without_api_url: str):
    page.goto(ui_without_api_url)
    page.get_by_label("Topic").fill("Anything")
    page.get_by_role("button", name="Plan report").click()
    expect(page.get_by_text(re.compile(r"Cannot reach the API at .*Is it running\?"))).to_be_visible()


# ---------------------------------------------------------------------- live API server


def test_live_api_health_and_error_format(api_url: str):
    """The real uvicorn process: lifespan, routing and the common error body (T022)."""
    assert httpx.get(f"{api_url}/health").json() == {"status": "ok"}

    missing = httpx.get(f"{api_url}/research/no-such-run")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"

    invalid = httpx.post(f"{api_url}/research", json={"topic": ""})
    body = invalid.json()["error"]
    assert invalid.status_code == 422 and body["code"] == "VALIDATION_ERROR" and body["fields"]

    assert httpx.get(f"{api_url}/openapi.json").json()["info"]["title"] == "ResearchPilot API"
