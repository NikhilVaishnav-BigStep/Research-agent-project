// Outline editing and change-request results, kept free of the DOM.
//
// Outline rows: a section is dropped when `remove` is ticked or the whole row is blank
// (a row with text but no title is an error, so typed text is never lost silently).
// Subtopics are separated by ";". Sections are ordered by `position`; ties keep the
// original order. Existing sections keep their ID even when renamed; new ones get one
// from their title (`slugify`), or `section-<row>` when the title has letters but no
// ASCII ones (e.g. Hindi), like the planner does. Two sections that would share an ID
// ("Market" and "Market!") are an error here: the API checks IDs only when the run
// resumes, and would drop the edit without a message.

export const NEW_ROWS = 2; // blank rows offered for adding sections
const SEPARATOR = ";";

const collapse = (text) => text.split(/\s+/).filter(Boolean).join(" ");
const hasLetterOrDigit = (text) => /[\p{L}\p{N}]/u.test(text);

/** A title as a stable ID, e.g. "Market Size & Growth" -> "market-size-growth" (core.models.slugify). */
export function slugify(text) {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

/** Form rows for `outline`: one per section, then NEW_ROWS blank ones. */
export function editRows(outline) {
  const rows = outline.sections.map((s, index) => ({
    id: s.id,
    title: s.title,
    description: s.description || "",
    subtopics: (s.subtopics || []).join(`${SEPARATOR} `),
    position: index + 1,
    remove: false,
  }));
  for (let i = 0; i < NEW_ROWS; i += 1) {
    rows.push({ id: "", title: "", description: "", subtopics: "", position: rows.length + 1, remove: false });
  }
  return rows;
}

/**
 * The edited outline as API sections, in position order. Throws an Error whose message
 * names the rows and can be shown as is.
 */
export function editedSections(rows) {
  const kept = [];
  const missingTitle = [];
  rows.forEach((row, index) => {
    const number = index + 1;
    const blank = !(row.title.trim() || row.description.trim() || row.subtopics.trim());
    if (row.remove || blank) return;
    const title = collapse(row.title);
    if (!title) {
      missingTitle.push(number);
      return;
    }
    if (!hasLetterOrDigit(title)) {
      throw new Error(`Row ${number}: the title needs at least one letter or digit.`);
    }
    kept.push({
      position: Number.isFinite(row.position) ? row.position : number,
      number,
      section: {
        id: row.id || slugify(title) || `section-${number}`,
        title,
        description: collapse(row.description),
        subtopics: row.subtopics.split(SEPARATOR).map(collapse).filter(Boolean),
      },
    });
  });
  if (missingTitle.length) {
    throw new Error(`Row(s) ${missingTitle.join(", ")} need a title (or clear them).`);
  }
  const titles = new Map();
  const ids = new Map();
  for (const { number, section } of kept) {
    const key = section.title.toLowerCase();
    if (titles.has(key)) {
      throw new Error(`Rows ${titles.get(key)} and ${number} have the same title; section titles must differ.`);
    }
    if (ids.has(section.id)) {
      throw new Error(
        `Rows ${ids.get(section.id)} and ${number} would be the same section (“${section.id}”); ` +
          "give them clearly different titles.",
      );
    }
    titles.set(key, number);
    ids.set(section.id, number);
  }
  if (!kept.length) throw new Error("The outline needs at least one section.");
  kept.sort((a, b) => a.position - b.position || a.number - b.number);
  return kept.map((item) => item.section);
}

// ---------------------------------------------------------------- change requests

const CHANGE_NAMES = {
  add_subtopic: "Added a subtopic",
  expand_section: "Expanded",
  replace_sources: "Replaced the weak sources in",
};

/**
 * How a change request was handled: { kind, parts }. `kind` is "success" | "warning" |
 * "info" | "error"; `parts` is the message as pieces, strings or { strong: text } for
 * section titles. The instruction itself is not shown.
 */
export function describeChange(change, sections) {
  const names = new Map(sections.map((s) => [s.id, s.title]));
  const titles = (ids) => {
    const parts = [];
    ids.forEach((id, index) => {
      if (index) parts.push(", ");
      parts.push({ strong: names.get(id) || id });
    });
    return parts;
  };
  let what = CHANGE_NAMES[change.change_type] || "Changed";
  if (change.change_type === "add_subtopic" && change.subtopic) {
    what = `Added the subtopic “${change.subtopic}” to`;
  }
  const reason = change.reason ? ` Reason: ${change.reason}` : "";
  const marked = " Updated sections are marked “updated”.";

  if (change.status === "applied") {
    return { kind: "success", parts: [`${what} `, ...titles(change.updated), ".", marked] };
  }
  if (change.status === "partial") {
    const kept = change.kept.length ? [" Kept as before: ", ...titles(change.kept), "."] : [];
    return {
      kind: "warning",
      parts: ["Partly applied. ", `${what} `, ...titles(change.updated), ".", ...kept, reason, marked],
    };
  }
  if (change.status === "unsupported") {
    return {
      kind: "info",
      parts: [
        "That kind of change isn't supported. You can ask to add a subtopic to a section, " +
          `expand a section, or replace a section's weak sources.${reason}`,
      ],
    };
  }
  return {
    kind: "error",
    parts: [`The change could not be applied; the report is unchanged.${reason} You can try again.`],
  };
}
