"""T021: outline editing before approval and the change-request panel. All offline."""

import json

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from agents.research.state import ChangeRequest, OutlineSection
from api.schemas import DecisionResponse, FeedbackResponse, StartResponse
from core.config import PROJECT_ROOT
from tests.test_feedback_api import Setup
from tests.test_feedback import classified
from tests.test_ui import OUTLINE, TOPIC, api_client, report, run_response
from ui import client as ui_client
from ui.client import FEEDBACK_TIMEOUT, TIMEOUT, ApiError, ResearchClient
from ui.editing import NEW_ROWS, UPDATED_MARK, EditRow, describe_change, edit_rows, edited_sections, mark_updated

VIEWS = PROJECT_ROOT / "ui" / "views"


# ------------------------------------------------------------------ outline rows


def test_edit_rows_list_each_section_then_blank_rows():
    rows = edit_rows(OUTLINE)
    assert [r.title for r in rows] == ["Market", "Policy"] + [""] * NEW_ROWS
    assert rows[0] == EditRow("Market", "Size and growth.", "sales", 1, False, "market")
    assert [r.position for r in rows] == [1, 2, 3, 4]


def test_unchanged_rows_give_back_the_outline():
    assert edited_sections(edit_rows(OUTLINE)) == OUTLINE.sections


def test_rename_reorder_remove_and_add():
    rows = edit_rows(OUTLINE)
    rows[0].title, rows[0].position = "Market size", 3  # renamed and moved after the new one
    rows[1].remove = True
    rows[2] = EditRow("Charging", "Infrastructure.", " plugs ;  swapping ;", 2)
    sections = edited_sections(rows)
    assert [(s.title, s.id) for s in sections] == [("Charging", "charging"), ("Market size", "market")]
    assert sections[0].subtopics == ["plugs", "swapping"] and sections[0].description == "Infrastructure."


def test_equal_positions_keep_the_original_order():
    rows = [EditRow("B", position=1), EditRow("A", position=1)]
    assert [s.title for s in edited_sections(rows)] == ["B", "A"]


@pytest.mark.parametrize(
    "rows, message",
    [
        ([EditRow("Market", position=1), EditRow("", "text but no title", position=2)], r"Row\(s\) 2 need a title"),
        ([EditRow("Market", position=1), EditRow(" market ", position=2)], "Rows 1 and 2 have the same title"),
        ([EditRow("Market", position=1, remove=True, id="market"), EditRow(position=2)], "at least one section"),
    ],
)
def test_invalid_edits_are_explained(rows, message):
    with pytest.raises(ValueError, match=message):
        edited_sections(rows)


# Review on PR #49: the API needs unique section IDs, not just unique titles, and a
# title without letters must get a clear message, not a pydantic error.


def test_titles_that_would_share_an_id_are_rejected():
    rows = [EditRow("Market", position=1), EditRow("Market!", position=2)]  # both slug to "market"
    with pytest.raises(ValueError, match=r"Rows 1 and 2 would be the same section \(“market”\)"):
        edited_sections(rows)


def test_renamed_section_and_new_section_with_its_old_title_are_rejected():
    rows = edit_rows(OUTLINE)
    rows[0].title = "Market size"  # keeps the ID "market"
    rows[2].title = "Market"  # a new section would also get "market"
    with pytest.raises(ValueError, match=r"Rows 1 and 3 would be the same section \(“market”\)"):
        edited_sections(rows)


@pytest.mark.parametrize("title", ["???", "-- !! --", "…"])
def test_title_without_letters_or_digits_is_explained(title):
    with pytest.raises(ValueError, match=r"^Row 2: the title needs at least one letter or digit\.$"):
        edited_sections([EditRow("Market", position=1), EditRow(title, position=2)])


def test_renamed_existing_section_also_needs_a_letter():
    rows = edit_rows(OUTLINE)
    rows[1].title = "???"  # would keep its ID "policy", but the title is meaningless
    with pytest.raises(ValueError, match="Row 2: the title needs at least one letter or digit"):
        edited_sections(rows)


def test_new_title_without_ascii_letters_gets_a_fallback_id():
    sections = edited_sections([EditRow("Market", position=1), EditRow("बाज़ार का आकार", position=2)])
    assert [s.id for s in sections] == ["market", "section-2"]
    assert sections[1].title == "बाज़ार का आकार"


def test_research_page_shows_the_duplicate_id_message_and_sends_nothing(fake):
    at = page("research", fake)
    at.text_input(key="edit_t-1_2_title").input("Market!")
    button(at, "Continue with the edited outline").click().run()
    assert fake.edited == [] and not at.exception
    assert "would be the same section" in " ".join(e.value for e in at.error)


def test_research_page_explains_a_title_without_letters(fake):
    at = page("research", fake)
    at.text_input(key="edit_t-1_2_title").input("???")
    button(at, "Continue with the edited outline").click().run()
    assert fake.edited == [] and not at.exception
    assert "needs at least one letter or digit" in " ".join(e.value for e in at.error)


# ------------------------------------------------------------------ change results


def change(status="applied", updated=("market",), kept=(), change_type="expand_section", **kw) -> ChangeRequest:
    return ChangeRequest(
        instruction="Make section 1 more detailed", change_type=change_type, section_ids=["market"],
        status=status, updated=list(updated), kept=list(kept), **kw,
    )


def test_mark_updated_marks_only_updated_section_titles():
    shown = mark_updated(report(), ["market"])
    assert [s.title for s in shown.sections] == ["Market" + UPDATED_MARK, "Policy"]
    assert [s.title for s in report().sections] == ["Market", "Policy"]  # the original is unchanged
    original = report()
    assert mark_updated(original, []) is original


def test_describe_each_status():
    assert describe_change(change(), report()) == (
        "success", "Expanded **Market**. Updated sections are marked “(updated)”.",
    )
    kind, text = describe_change(change("partial", updated=("market",), kept=("policy",), reason="one rewrite failed"), report())
    assert kind == "warning" and "Kept as before: **Policy**" in text and "one rewrite failed" in text
    kind, text = describe_change(change("unsupported", updated=(), change_type="unsupported"), report())
    assert kind == "info" and "isn't supported" in text
    kind, text = describe_change(change("failed", updated=()), report())
    assert kind == "error" and "report is unchanged" in text


def test_describe_add_subtopic_and_escapes_llm_text():
    kind, text = describe_change(
        change(change_type="add_subtopic", subtopic="*Battery* recycling", reason=None or ""), report()
    )
    assert "Added the subtopic “\\*Battery\\* recycling” to **Market**" in text
    _, text = describe_change(change("failed", updated=(), reason="<b>bad</b> [x](y)"), report())
    assert "<b>" not in text and "\\[x\\]" in text


def test_unknown_section_ids_are_shown_as_ids():
    _, text = describe_change(change(updated=("gone",)), report())
    assert "**gone**" in text


# ------------------------------------------------------------------ client against the real API


def test_client_edits_the_outline_before_approval():
    client = api_client()
    started = client.start(TOPIC)
    sections = [OutlineSection(title="Only section", subtopics=["one"])]
    assert isinstance(client.edit_outline(started.thread_id, sections), DecisionResponse)
    run = client.get(started.thread_id)  # TestClient finishes the background run first
    assert [s.title for s in run.outline.sections] == ["Only section"]
    assert run.status == "completed"


def test_client_rejects_an_outline_decision_for_a_running_or_finished_run():
    client = api_client()
    started = client.start(TOPIC)
    client.approve(started.thread_id)
    with pytest.raises(ApiError) as exc:
        client.edit_outline(started.thread_id, [OutlineSection(title="Too late")])
    assert exc.value.code == "RUN_CONFLICT"


def test_client_feedback_updates_only_the_target_section():
    api = Setup(classified("replace_sources", 2))
    thread_id = api.finished()
    client = ResearchClient("http://testserver", http=api.client)
    before = client.get(thread_id)

    result = client.feedback(thread_id, "Replace the weak sources in section 2")

    assert isinstance(result, FeedbackResponse)
    assert (result.change.status, result.change.updated) == ("applied", ["market"])
    assert result.run.version == before.version + 1
    assert client.get(thread_id).version == result.run.version


def test_client_feedback_on_a_run_waiting_for_its_outline_is_a_conflict():
    client = api_client()
    started = client.start(TOPIC)
    with pytest.raises(ApiError) as exc:
        client.feedback(started.thread_id, "Expand section 1")
    assert (exc.value.status_code, exc.value.code) == (409, "RUN_CONFLICT")


def test_feedback_body_names_the_section_only_when_given():
    bodies = []

    def record(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"thread_id": "t-1", "change": change().model_dump(mode="json"),
                                         "run": run_response().model_dump(mode="json")})

    client = ResearchClient("http://x", http=httpx.Client(base_url="http://x", transport=httpx.MockTransport(record)))
    client.feedback("t-1", "Expand it")
    client.feedback("t-1", "Expand it", section_id="market")
    assert bodies == [{"instruction": "Expand it"}, {"instruction": "Expand it", "section_id": "market"}]


def test_feedback_waits_longer_than_other_calls(monkeypatch):
    timeouts = []

    class RecordingClient(httpx.Client):
        def __init__(self, *args, timeout, **kwargs):
            timeouts.append(timeout)
            body = {"thread_id": "t-1", "change": change().model_dump(mode="json"),
                    "run": run_response().model_dump(mode="json")}
            super().__init__(*args, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)), **kwargs)

    monkeypatch.setattr(ui_client.httpx, "Client", RecordingClient)
    ResearchClient("http://x").feedback("t-1", "Expand it")
    assert timeouts == [FEEDBACK_TIMEOUT] and FEEDBACK_TIMEOUT.read > TIMEOUT.read


# ------------------------------------------------------------------ pages


class FakeClient:
    """Stands in for ResearchClient: one run "t-1", waiting for its outline or completed."""

    def __init__(self, status="awaiting_approval"):
        self.status = status
        self.version = 1
        self.written = 2
        self.edited: list[list[OutlineSection]] = []
        self.approved: list[str] = []
        self.feedbacks: list[tuple] = []
        self.next_change = change()

    def start(self, topic):
        return StartResponse(thread_id="t-1", status="awaiting_approval", outline=OUTLINE)

    def approve(self, thread_id):
        self.approved.append(thread_id)
        self.status = "completed"
        return DecisionResponse(thread_id=thread_id, status="running")

    def edit_outline(self, thread_id, sections):
        self.edited.append(list(sections))
        self.status = "completed"
        return DecisionResponse(thread_id=thread_id, status="running")

    def get(self, thread_id):
        written = 0 if self.status == "awaiting_approval" else self.written
        return run_response(self.status, written=written).model_copy(update={"version": self.version})

    def feedback(self, thread_id, instruction, section_id=None):
        self.feedbacks.append((thread_id, instruction, section_id))
        if self.next_change.status in ("applied", "partial"):
            self.version += 1
        return FeedbackResponse(thread_id=thread_id, change=self.next_change, run=self.get(thread_id))


@pytest.fixture
def fake(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(ui_client, "get_client", lambda: fake)
    return fake


def page(name: str, fake: FakeClient) -> AppTest:
    at = AppTest.from_file(str(VIEWS / f"{name}.py"))
    at.session_state["thread_id"] = "t-1"
    return at.run()


def button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def texts(at: AppTest) -> str:
    kinds = ("markdown", "caption", "success", "info", "warning", "error")
    return "\n".join(str(e.value) for kind in kinds for e in getattr(at, kind))


def test_research_page_offers_the_edit_form_while_waiting_for_approval(fake):
    at = page("research", fake)
    assert not at.exception
    assert "Edit the outline before approving" in [e.label for e in at.expander]
    assert at.text_input(key="edit_t-1_0_title").value == "Market"
    assert at.text_input(key="edit_t-1_0_subs").value == "sales"
    assert at.text_input(key="edit_t-1_2_title").value == ""  # a blank row for a new section


def test_research_page_sends_the_edited_outline(fake):
    at = page("research", fake)
    at.text_input(key="edit_t-1_0_title").input("Market size")
    at.number_input(key="edit_t-1_0_pos").set_value(2)  # moved after the new section
    at.checkbox(key="edit_t-1_1_remove").check()
    at.text_input(key="edit_t-1_2_title").input("Charging")
    at.text_input(key="edit_t-1_2_subs").input("plugs; swapping")
    at.number_input(key="edit_t-1_2_pos").set_value(1)
    button(at, "Continue with the edited outline").click().run()

    assert not at.exception and fake.approved == []
    (sections,) = fake.edited
    assert [(s.title, s.id, s.subtopics) for s in sections] == [
        ("Charging", "charging", ["plugs", "swapping"]),
        ("Market size", "market", ["sales"]),
    ]
    assert "The report is ready" in texts(at)


def test_research_page_explains_an_invalid_edit_and_sends_nothing(fake):
    at = page("research", fake)
    at.text_input(key="edit_t-1_2_desc").input("a description without a title")
    button(at, "Continue with the edited outline").click().run()
    assert fake.edited == []
    assert "Row(s) 3 need a title" in " ".join(e.value for e in at.error)


def test_research_page_shows_api_errors_from_the_edit(fake):
    def refuse(thread_id, sections):
        raise ApiError("Outline decision for a run that is not waiting for one.", 409, "RUN_CONFLICT")

    fake.edit_outline = refuse
    at = page("research", fake)
    button(at, "Continue with the edited outline").click().run()
    assert "not waiting for one" in " ".join(e.value for e in at.error)


def test_plain_approve_still_works(fake):
    at = page("research", fake)
    at.button(key="approve").click().run()
    assert fake.approved == ["t-1"] and fake.edited == []


def test_no_edit_form_once_the_run_has_started(fake):
    fake.status = "completed"
    at = page("research", fake)
    assert "Edit the outline before approving" not in [e.label for e in at.expander]


def test_report_page_offers_change_requests_when_ready(fake):
    fake.status = "completed"
    at = page("report", fake)
    assert not at.exception
    assert "Request a change" in [e.label for e in at.expander]
    assert at.selectbox[0].options == ["Find it from my request", "Market", "Policy"]


def test_report_page_has_no_change_panel_while_running(fake):
    fake.status = "running"
    fake.written = 1
    at = page("report", fake)
    assert "Request a change" not in [e.label for e in at.expander]


def test_change_request_is_sent_and_updated_sections_are_highlighted(fake):
    fake.status = "completed"
    at = page("report", fake)
    at.text_area[0].input("Make it more detailed")
    at.selectbox[0].select_index(1)  # Market
    button(at, "Request change").click().run()

    assert fake.feedbacks == [("t-1", "Make it more detailed", "market")]
    assert "Expanded **Market**" in " ".join(e.value for e in at.success)
    shown = texts(at)
    assert "Market (updated)" in shown and "Policy (updated)" not in shown


def test_change_request_can_leave_the_section_to_the_api(fake):
    fake.status = "completed"
    at = page("report", fake)
    at.text_area[0].input("Expand section 2")
    button(at, "Request change").click().run()
    assert fake.feedbacks == [("t-1", "Expand section 2", None)]


def test_unsupported_change_is_explained_and_nothing_is_marked(fake):
    fake.status = "completed"
    fake.next_change = change("unsupported", updated=(), change_type="unsupported")
    at = page("report", fake)
    at.text_area[0].input("Translate the report to French")
    button(at, "Request change").click().run()
    assert "isn't supported" in " ".join(e.value for e in at.info)
    assert "(updated)" not in texts(at)


def test_blank_change_request_is_not_sent(fake):
    fake.status = "completed"
    at = page("report", fake)
    button(at, "Request change").click().run()
    assert fake.feedbacks == [] and "Describe the change first." in [w.value for w in at.warning]


def test_api_error_on_a_change_request_is_shown(fake):
    fake.status = "completed"

    def busy(thread_id, instruction, section_id=None):
        raise ApiError("The API did not answer in time. It may still be working.")

    fake.feedback = busy
    at = page("report", fake)
    at.text_area[0].input("Expand section 1")
    button(at, "Request change").click().run()
    assert "did not answer in time" in " ".join(e.value for e in at.error)


def test_highlight_disappears_once_the_report_changes_again(fake):
    fake.status = "completed"
    at = page("report", fake)
    at.text_area[0].input("Expand section 1")
    button(at, "Request change").click().run()
    assert "(updated)" in texts(at)

    fake.version += 1  # e.g. another change made elsewhere: the banner is stale
    at.run()
    assert "(updated)" not in texts(at) and not at.success
