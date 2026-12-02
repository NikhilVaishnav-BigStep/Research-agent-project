import pytest
from pydantic import ValidationError

from agents.research.state import (
    ErrorRecord,
    Feedback,
    Outline,
    OutlineSection,
    add_version,
    append_items,
    merge_by_id,
    new_research_state,
)
from core.models import SectionStatus


def test_new_research_state_sets_every_field():
    assert new_research_state("  EVs in India ") == {
        "topic": "EVs in India",
        "outline": None,
        "sections": {},
        "sources": {},
        "section_sources": {},
        "verification": {},
        "rewrites": {},
        "feedback": [],
        "changes": [],
        "pending_change": None,
        "version": 0,
        "errors": [],
    }


def test_new_research_state_rejects_blank_topic():
    with pytest.raises(ValueError):
        new_research_state("   ")


def test_merge_by_id_replaces_adds_and_deletes_without_mutating():
    left = {"a": 1, "b": 2}
    assert merge_by_id(left, {"b": 20, "c": 3}) == {"a": 1, "b": 20, "c": 3}
    assert merge_by_id(left, {"a": None}) == {"b": 2}
    assert merge_by_id(None, None) == {}
    assert left == {"a": 1, "b": 2}


def test_add_version_adds_increments():
    assert add_version(3, 1) == 4
    assert add_version(None, 1) == 1
    assert add_version(2, None) == 2


def test_append_items_tolerates_none():
    assert append_items([1], [2]) == [1, 2]
    assert append_items(None, [1]) == [1]
    assert append_items([1], None) == [1]


def test_outline_section_ids_match_report_section_ids():
    outline = Outline(
        topic="t",
        sections=[OutlineSection(title="Market Size & Growth", subtopics=["2025 sales"])],
    )
    sections = outline.to_sections()
    assert list(sections) == ["market-size-growth"]
    assert sections["market-size-growth"].status == SectionStatus.PLANNED
    assert sections["market-size-growth"].title == "Market Size & Growth"


def test_outline_rejects_duplicate_section_ids():
    with pytest.raises(ValidationError):
        Outline(topic="t", sections=[OutlineSection(title="Policy"), OutlineSection(title="policy")])


def test_feedback_and_error_models():
    assert Feedback(instruction="Expand this", section_id="policy").section_id == "policy"
    assert Feedback(instruction="Shorter overall").section_id is None
    with pytest.raises(ValidationError):
        Feedback(instruction="  ")
    with pytest.raises(ValidationError):
        ErrorRecord(node="search", message="")
