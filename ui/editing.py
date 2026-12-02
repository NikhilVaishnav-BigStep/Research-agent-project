"""Outline editing and change-request results for the UI (T021), kept free of Streamlit.

    from ui.editing import EditRow, edit_rows, edited_sections, mark_updated, describe_change

    rows = edit_rows(run.outline)                 # one row per planned section (+ blank ones)
    sections = edited_sections(rows)              # -> OutlineSection list for client.edit_outline
    shown = mark_updated(report, change.updated)  # titles of updated sections marked
    kind, message = describe_change(change, report)

Outline rows: a section is dropped when `remove` is ticked or its title is blank (a
blank row with other text is an error, so typed text is never lost silently).
Subtopics are separated by ";". Sections are ordered by `position`, ties keep the
original order. Existing sections keep their ID even when renamed; new ones get one
from their title (`slugify`), or `section-<row>` when the title has letters but no
ASCII ones (e.g. Hindi), like the planner does. Two sections that would share an ID
("Market" and "Market!", or a renamed "Market" plus a new "Market") are an error here:
the API checks IDs only when the run resumes, and would drop the edit without a message.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from agents.research.state import ChangeRequest, Outline, OutlineSection
from core.markdown import escape_markdown
from core.models import Report, slugify

NEW_ROWS = 2  # blank rows offered for adding sections
SUBTOPIC_SEPARATOR = ";"
UPDATED_MARK = " (updated)"

MessageKind = Literal["success", "warning", "error", "info"]


@dataclass
class EditRow:
    """One row of the outline edit form."""

    title: str = ""
    description: str = ""
    subtopics: str = ""  # ";"-separated
    position: int = 0
    remove: bool = False
    id: str = ""  # empty for a new section

    @property
    def is_blank(self) -> bool:
        return not (self.title.strip() or self.description.strip() or self.subtopics.strip())


def edit_rows(outline: Outline, new_rows: int = NEW_ROWS) -> list[EditRow]:
    """Form rows for `outline`: one per section, then `new_rows` blank ones."""
    rows = [
        EditRow(
            title=s.title,
            description=s.description,
            subtopics=f"{SUBTOPIC_SEPARATOR} ".join(s.subtopics),
            position=n,
            id=s.id,
        )
        for n, s in enumerate(outline.sections, start=1)
    ]
    start = len(rows) + 1
    rows += [EditRow(position=start + i) for i in range(new_rows)]
    return rows


def edited_sections(rows: Sequence[EditRow]) -> list[OutlineSection]:
    """The edited outline as sections, in position order.

    Raises:
        ValueError: A row has text but no title, a title has no letter or digit, two
            sections share a title or would share a section ID, or no section is left.
            The message names the rows, so it can be shown as is.
    """
    kept: list[tuple[int, int, OutlineSection]] = []
    missing_title: list[int] = []
    for number, row in enumerate(rows, start=1):
        if row.remove or row.is_blank:
            continue
        title = " ".join(row.title.split())
        if not title:
            missing_title.append(number)
            continue
        if not any(ch.isalnum() for ch in title):
            raise ValueError(f"Row {number}: the title needs at least one letter or digit.")
        section_id = row.id or _new_id(title, number)
        subtopics = [" ".join(s.split()) for s in row.subtopics.split(SUBTOPIC_SEPARATOR)]
        try:
            section = OutlineSection(
                id=section_id,
                title=title,
                description=" ".join(row.description.split()),
                subtopics=[s for s in subtopics if s],
            )
        except ValidationError as exc:  # not expected after the checks above; never show pydantic's text
            raise ValueError(f"Row {number} is not a valid section; check its title.") from exc
        kept.append((row.position, number, section))
    if missing_title:
        raise ValueError(f"Row(s) {', '.join(map(str, missing_title))} need a title (or clear them).")
    seen_titles: dict[str, int] = {}
    seen_ids: dict[str, int] = {}
    for _, number, section in kept:
        key = section.title.casefold()
        if key in seen_titles:
            raise ValueError(f"Rows {seen_titles[key]} and {number} have the same title; section titles must differ.")
        if section.id in seen_ids:
            raise ValueError(
                f"Rows {seen_ids[section.id]} and {number} would be the same section "
                f"(“{section.id}”); give them clearly different titles."
            )
        seen_titles[key] = number
        seen_ids[section.id] = number
    if not kept:
        raise ValueError("The outline needs at least one section.")
    return [section for _, _, section in sorted(kept, key=lambda item: (item[0], item[1]))]


def _new_id(title: str, row_number: int) -> str:
    """ID for a new section: the title's slug, or `section-<row>` for a title whose
    letters aren't ASCII (the planner's rule)."""
    return slugify(title) or f"section-{row_number}"


# ------------------------------------------------------------------ change requests


def mark_updated(report: Report, section_ids: Sequence[str]) -> Report:
    """A copy of `report` whose updated sections' titles end with UPDATED_MARK."""
    updated = set(section_ids)
    if not updated:
        return report
    sections = [
        s.model_copy(update={"title": s.title + UPDATED_MARK}) if s.id in updated else s for s in report.sections
    ]
    return report.model_copy(update={"sections": sections})


def _titles(report: Report | None, section_ids: Sequence[str]) -> str:
    names = {s.id: s.title for s in report.sections} if report else {}
    return ", ".join(f"**{escape_markdown(names.get(sid, sid))}**" for sid in section_ids)


_CHANGE_NAMES = {
    "add_subtopic": "Added a subtopic",
    "expand_section": "Expanded",
    "replace_sources": "Replaced the weak sources in",
}


def describe_change(change: ChangeRequest, report: Report | None) -> tuple[MessageKind, str]:
    """(message kind, Markdown message) describing how a change request was handled.

    Section titles come from the report and are escaped; the instruction is not shown.
    """
    what = _CHANGE_NAMES.get(change.change_type, "Changed")
    if change.change_type == "add_subtopic" and change.subtopic:
        what = f"Added the subtopic “{escape_markdown(change.subtopic)}” to"
    reason = f" Reason: {escape_markdown(change.reason)}" if change.reason else ""
    if change.status == "applied":
        return "success", f"{what} {_titles(report, change.updated)}. Updated sections are marked “(updated)”."
    if change.status == "partial":
        kept = f" Kept as before: {_titles(report, change.kept)}." if change.kept else ""
        return "warning", (
            f"Partly applied. {what} {_titles(report, change.updated)}.{kept}{reason}"
            " Updated sections are marked “(updated)”."
        )
    if change.status == "unsupported":
        return "info", (
            "That kind of change isn't supported. You can ask to add a subtopic to a section, "
            f"expand a section, or replace a section's weak sources.{reason}"
        )
    return "error", f"The change could not be applied; the report is unchanged.{reason} You can try again."
