// Report page: the verified report with clickable citations, a Markdown download and
// change requests.
//
// Only sections that passed verification are shown; the download and "Request a change"
// are offered only once the run is ready. The run viewed here is kept under its own key
// (`reportThreadId`), stored only after the API confirms it exists, so a typo never
// replaces the run being followed on the Research page (`threadId`). It is remembered
// together with the Research run of that moment (`reportResearchId`): when a new run is
// started on the Research page, this page switches to it.
//
// A change request re-researches only the affected sections. Its result is kept in
// `lastChange` (run ID, report version, change) and shown as a banner, with the updated
// sections marked, until the report changes again.

import { api } from "../api.js";
import { add, clear, externalLink, fill, h, icon } from "../dom.js";
import { describeChange } from "../outline.js";
import { outcome, progress } from "../run.js";
import { openRunId, store } from "../store.js";
import {
  alertBox,
  button,
  card,
  collapsible,
  emptyState,
  field,
  loading,
  pageHead,
  progressBar,
  richText,
  runIdForm,
  withBusy,
} from "../ui.js";

const POLL_MS = 3000;
const INSTRUCTION_MAX = 1000;

export function renderReport(root, context) {
  const body = h("div", { class: "stack" });

  add(root, 
    pageHead("Step 2", "Report", "The verified report. Click a citation number to open its source."),
    card(
      { className: "card-slim" },
      runIdForm({
        value: openRunId(),
        help: "Filled in from the Research page. Paste an ID to open an earlier run.",
        onOpen: (id) => load(id),
      }),
    ),
    body,
  );

  async function load(threadId, { quiet = false } = {}) {
    if (!threadId) {
      fill(body, 
        emptyState(
          "report",
          "No report open",
          "Start a run on the Research page first, or paste a run ID.",
          h("a", { class: "btn btn-primary", href: "#/research" }, "Go to Research"),
        ),
      );
      return;
    }
    if (!quiet) fill(body, loading("Loading the report…"));
    let run;
    let view = null;
    try {
      run = await api.getRun(threadId);
      const state = outcome(run);
      if (state !== "failed" && state !== "empty") view = await api.getReportView(threadId);
    } catch (error) {
      if (context.alive) fill(body, alertBox("error", error.message));
      return;
    }
    if (!context.alive) return;
    store.set("reportThreadId", threadId); // only a run the API knows
    store.set("reportResearchId", store.get("threadId", "")); // ...chosen while Research followed this run
    show(threadId, run, view);
  }

  function show(threadId, run, view) {
    const state = outcome(run);
    clear(body);

    if (state === "failed") {
      add(body, alertBox("error", run.error ? run.error.message : "The run failed."));
      return;
    }
    if (state === "empty") {
      add(body, alertBox("warning", "The run finished, but no section passed verification, so there is no report."));
      return;
    }
    if (state !== "ready") {
      add(body, card({}, progressBar(progress(run), state)));
      context.later(() => load(threadId, { quiet: true }), POLL_MS); // sections appear as they are verified
    }
    if (!view || !view.sections.length) {
      add(body, alertBox("info", "No section has been verified yet. Follow the run on the Research page."));
      return;
    }

    // The result of the last change request on this run, while the report is still the
    // version it produced: a banner, and the updated sections marked in the report.
    let updated = new Set();
    const last = store.get("lastChange");
    if (last && last.thread_id === threadId && last.version === run.version) {
      const { kind, parts } = describeChange(last.change, view.sections);
      add(body, alertBox(kind, ...richText(parts)));
      updated = new Set(last.change.updated || []);
    }

    if (state === "ready") {
      add(body, toolbar(threadId, run), changeRequest(threadId, view));
    } else {
      add(body, h("p", { class: "faint" }, "Partial report: only sections verified so far are shown."));
    }
    add(body, reportArticle(view, updated));
  }

  function toolbar(threadId, run) {
    return h(
      "div",
      { class: "row row-spread" },
      h(
        "div",
        { class: "meta" },
        h("span", { class: "meta-item" }, icon("check-circle"), `Version ${run.version}`),
        h("span", { class: "meta-item faint" }, "Every claim below was checked against its cited source."),
      ),
      h(
        "a",
        { class: "btn btn-secondary", href: api.reportDownloadUrl(threadId), download: `report-${threadId}.md` },
        icon("download"),
        h("span", {}, "Download Markdown"),
      ),
    );
  }

  // Change requests on the finished report: only affected sections are redone.
  function changeRequest(threadId, view) {
    const messages = h("div", { class: "stack" });
    const instruction = h("textarea", {
      rows: 3,
      maxlength: INSTRUCTION_MAX,
      placeholder:
        "e.g. “Make section 2 more detailed”, “Add a subtopic on battery recycling to Market”, " +
        "“Replace the weak sources in section 3”",
    });
    const target = h(
      "select",
      {},
      h("option", { value: "" }, "Find it from my request"),
      view.sections.map((section) => h("option", { value: section.id }, section.title)),
    );
    const submit = button("Request change", { variant: "primary", type: "submit" });

    const form = h(
      "form",
      {
        class: "stack",
        onsubmit: async (event) => {
          event.preventDefault();
          clear(messages);
          const text = instruction.value.trim();
          if (!text) {
            add(messages, alertBox("warning", "Describe the change first."));
            return;
          }
          add(messages, 
            loading(
              "Updating the report: the affected sections are researched again, which can take a few minutes…",
            ),
          );
          try {
            const result = await withBusy(submit, "Updating…", () => api.feedback(threadId, text, target.value || null));
            store.set("lastChange", { thread_id: threadId, version: result.run.version, change: result.change });
            if (context.alive) await load(threadId);
          } catch (error) {
            if (context.alive) fill(messages, alertBox("error", error.message));
          }
        },
      },
      field("What should change?", instruction),
      field("Section", target, { className: "field-medium" }),
      messages,
      h("div", { class: "row" }, submit),
    );
    return collapsible("Request a change", form, { className: "card card-flat" });
  }

  load(openRunId());
}

// ---------------------------------------------------------------------- the report

function citationMarker(citations) {
  const marker = h("span", { class: "cite" }, "[");
  citations.forEach((citation, index) => {
    if (index) add(marker, ", ");
    add(marker, 
      externalLink(citation.url, String(citation.number), {
        class: "cite-link",
        title: citation.title,
        "aria-label": `Source ${citation.number}: ${citation.title}`,
      }),
    );
  });
  add(marker, "]");
  return marker;
}

function reportArticle(view, updated) {
  const anchor = (section) => `section-${section.id}`;
  const jump = (id) => (event) => {
    // The hash is the router's, so jump within the page by scrolling.
    event.preventDefault();
    const target = document.getElementById(id);
    if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  const contents = h(
    "nav",
    { class: "toc", "aria-label": "Report sections" },
    h("span", { class: "toc-title" }, "Contents"),
    h(
      "ol",
      {},
      view.sections.map((section) =>
        h("li", {}, h("a", { href: `#${anchor(section)}`, onclick: jump(anchor(section)) }, section.title)),
      ),
      view.references.length
        ? h("li", {}, h("a", { href: "#references", onclick: jump("references") }, "References"))
        : null,
    ),
  );

  const article = h(
    "article",
    { class: "report" },
    h(
      "header",
      { class: "report-head" },
      h("h1", { class: "report-title" }, view.topic),
      h(
        "p",
        { class: "report-meta faint" },
        `${view.sections.length} section${view.sections.length === 1 ? "" : "s"} · ` +
          `${view.references.length} source${view.references.length === 1 ? "" : "s"}`,
      ),
    ),
    view.sections.map((section) =>
      h(
        "section",
        { class: "report-section", id: anchor(section), dataset: { section: section.id } },
        h(
          "h2",
          {},
          section.title,
          updated.has(section.id) ? h("span", { class: "tag tag-updated" }, "updated") : null,
        ),
        section.paragraphs.map((segments) =>
          h(
            "p",
            {},
            segments.map((segment) => (segment.citations.length ? citationMarker(segment.citations) : segment.text)),
          ),
        ),
      ),
    ),
    view.references.length
      ? h(
          "section",
          { class: "report-section references", id: "references" },
          h("h2", {}, "References"),
          h(
            "ol",
            { class: "reference-list" },
            view.references.map((reference) =>
              h(
                "li",
                { value: reference.number },
                externalLink(reference.url, reference.title, { class: "reference-title" }),
                h("span", { class: "faint" }, ` (${reference.domain}), retrieved ${reference.retrieved}`),
              ),
            ),
          ),
        )
      : null,
  );

  return h("div", { class: "report-layout" }, article, contents);
}
