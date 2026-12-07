// Research page: topic -> outline approval (or editing) -> live progress until the report is ready.

import { api } from "../api.js";
import { add, clear, fill, h, icon } from "../dom.js";
import { editRows, editedSections } from "../outline.js";
import { outcome, progress, sectionStatuses, sectionsDone } from "../run.js";
import { store, trackRun, trackedRuns, untrackRun } from "../store.js";
import { alertBox, button, card, collapsible, field, notes, pageHead, progressBar, withBusy } from "../ui.js";

const POLL_MS = 2000; // how often a running run is re-checked
const TOPIC_MAX = 500;

const STEPS = [
  { id: "plan", label: "Plan", hint: "Outline drafted" },
  { id: "approve", label: "Review", hint: "You approve or edit" },
  { id: "research", label: "Research", hint: "Search, read, write, verify" },
  { id: "report", label: "Report", hint: "Verified and cited" },
];

const STATUS_LABELS = { planned: "Planned", drafted: "Drafted", verified: "Verified" };

export function renderResearch(root, context) {
  const messages = h("div", { class: "stack" });
  const runsArea = h("div", { class: "stack runs-list" }); // one panel per run, all kept live

  const topicInput = h("input", {
    type: "text",
    name: "topic",
    maxlength: TOPIC_MAX,
    placeholder: "e.g. State of electric two-wheelers in India",
    autocomplete: "off",
  });
  const planButton = button("Plan report", { variant: "primary", iconName: "arrow", type: "submit" });

  const form = h(
    "form",
    {
      class: "topic-form",
      onsubmit: async (event) => {
        event.preventDefault();
        clear(messages);
        const topic = topicInput.value.trim();
        if (!topic) {
          add(messages, alertBox("warning", "Enter a topic first."));
          return;
        }
        try {
          const started = await withBusy(planButton, "Planning the outline…", () => api.start(topic));
          if (!context.alive) return;
          store.set("threadId", started.thread_id);
          trackRun(started.thread_id, topic);
          topicInput.value = "";
          mountRun(started.thread_id, { first: true });
        } catch (error) {
          if (context.alive) add(messages, alertBox("error", error.message));
        }
      },
    },
    field("Topic", topicInput, { className: "topic-field" }),
    planButton,
  );

  add(root, 
    pageHead(
      "Step 1",
      "Research",
      "Enter a topic. ResearchPilot plans an outline for you to approve, then searches, reads, " +
        "writes and verifies a cited report.",
    ),
    card({ className: "card-accent" }, form),
    messages,
    runsArea,
  );

  // ------------------------------------------------------------------ the runs

  /** Add a panel for one run; it polls and updates on its own, so runs go in parallel. */
  function mountRun(threadId, { first = false } = {}) {
    const area = h("div", { class: "stack run-panel", dataset: { threadId } });
    if (first) runsArea.prepend(area);
    else runsArea.append(area);
    const how = runsArea.querySelector(".how");
    if (how) how.remove();
    loadRun(threadId, area);
  }

  async function loadRun(threadId, area) {
    let run;
    try {
      run = await api.getRun(threadId);
    } catch (error) {
      if (!context.alive || !area.isConnected) return;
      // E.g. the server restarted mid-run: the run ID is kept, so the user can check again.
      fill(area, 
        alertBox("error", error.message),
        h(
          "div",
          { class: "row" },
          h("span", { class: "faint" }, "Run ID: ", h("code", {}, threadId)),
          button("Refresh", { iconName: "refresh", onclick: () => loadRun(threadId, area) }),
          button("Remove", { variant: "ghost", onclick: () => dismiss(threadId, area) }),
        ),
      );
      return;
    }
    if (!context.alive || !area.isConnected) return; // page left, or run removed meanwhile
    showRun(threadId, run, area);
  }

  function dismiss(threadId, area) {
    untrackRun(threadId);
    area.remove();
    if (!runsArea.children.length) add(runsArea, howItWorks());
  }

  function showRun(threadId, run, area) {
    const reload = () => loadRun(threadId, area);
    const state = outcome(run);
    const actions = h("div", { class: "stack" });

    fill(area, 
      card(
        { className: "run-card" },
        h(
          "div",
          { class: "run-head" },
          h("div", {}, h("h2", { class: "run-topic" }, run.topic), runId(threadId)),
          h(
            "div",
            { class: "run-head-side" },
            h("span", { class: `pill pill-${state}` }, pillText(state)),
            state === "running"
              ? null
              : h("button", {
                  type: "button",
                  class: "icon-btn",
                  title: "Remove this run from the list",
                  "aria-label": "Remove this run from the list",
                  onclick: () => dismiss(threadId, area),
                }, icon("close")),
          ),
        ),
        stepper(state),
        progressBar(progress(run), state),
        state === "running" ? sectionChips(run) : null,
      ),
      run.outline ? outlineCard(run, state) : null,
      actions,
      notes("Run notes", run.errors),
    );

    if (state === "awaiting_approval") {
      const approve = button("Approve outline and start research", {
        variant: "primary",
        iconName: "check",
        onclick: async () => {
          try {
            await withBusy(approve, "Starting…", () => api.approve(threadId));
            if (context.alive) await reload();
          } catch (error) {
            if (context.alive) add(actions, alertBox("error", error.message));
          }
        },
      });
      add(actions, h("div", { class: "row" }, approve), outlineEditor(threadId, run, reload));
    } else if (state === "running") {
      context.later(reload, POLL_MS);
    } else if (state === "ready") {
      const [done, total] = sectionsDone(run);
      add(actions, 
        alertBox(
          "success",
          `The report is ready (${done} of ${total} sections verified). `,
          h("a", { href: "#/report", onclick: () => store.set("threadId", threadId) }, "Open the report"),
          ".",
        ),
      );
    } else if (state === "empty") {
      add(actions, 
        alertBox(
          "warning",
          "The run finished, but no section passed verification, so there is no report. See the run notes.",
        ),
      );
    } else {
      add(actions, alertBox("error", run.error ? run.error.message : "The run failed."));
    }
  }

  // ------------------------------------------------------------------ outline editing

  function outlineEditor(threadId, run, reload) {
    const errors = h("div", { class: "stack" });
    const rows = run.outline ? editRows(run.outline) : [];
    const inputs = rows.map((row, index) => {
      const title = h("input", { type: "text", value: row.title });
      const position = h("input", { type: "number", min: 1, step: 1, value: row.position });
      const description = h("input", { type: "text", value: row.description });
      const subtopics = h("input", { type: "text", value: row.subtopics });
      const remove = row.id ? h("input", { type: "checkbox" }) : null;
      return { row, index, title, position, description, subtopics, remove };
    });

    const save = button("Continue with the edited outline", { variant: "primary", type: "submit" });
    const form = h(
      "form",
      {
        class: "outline-edit",
        onsubmit: async (event) => {
          event.preventDefault();
          clear(errors);
          let sections;
          try {
            sections = editedSections(
              inputs.map((input) => ({
                id: input.row.id,
                title: input.title.value,
                description: input.description.value,
                subtopics: input.subtopics.value,
                position: Number.parseInt(input.position.value, 10),
                remove: input.remove ? input.remove.checked : false,
              })),
            );
          } catch (error) {
            add(errors, alertBox("error", error.message));
            return;
          }
          try {
            await withBusy(save, "Saving…", () => api.editOutline(threadId, sections));
            if (context.alive) await reload();
          } catch (error) {
            if (context.alive) add(errors, alertBox("error", error.message));
          }
        },
      },
      h(
        "p",
        { class: "faint" },
        "Change titles, descriptions or subtopics (separate subtopics with ;), reorder with Position, " +
          "tick Remove to drop a section, or fill in a blank row to add one. The run then continues " +
          "with your outline.",
      ),
      inputs.map((input) =>
        h(
          "fieldset",
          { class: "edit-row" },
          h("legend", {}, input.row.id ? `Section ${input.row.position}` : "New section (optional)"),
          h(
            "div",
            { class: "edit-row-grid" },
            field("Title", input.title),
            field("Position", input.position, { className: "field-narrow" }),
          ),
          field("Description", input.description),
          field("Subtopics (separate with ;)", input.subtopics),
          input.remove ? h("label", { class: "check" }, input.remove, "Remove this section") : null,
        ),
      ),
      errors,
      h("div", { class: "row" }, save),
    );
    return collapsible("Edit the outline before approving", form, { className: "card card-flat" });
  }

  const runs = trackedRuns();
  if (!runs.length) add(runsArea, howItWorks());
  for (const run of runs) mountRun(run.id);
}

// ---------------------------------------------------------------------- pieces

function howItWorks() {
  const steps = [
    ["outline", "Plan", "The topic becomes an outline of sections you can approve or edit."],
    ["search", "Research", "Each section is searched, read and written from its sources."],
    ["check-circle", "Verify", "Every claim is checked against the source it cites; unsupported ones are dropped."],
    ["report", "Report", "You get a cited report to read, analyse, change and chat with."],
  ];
  return h(
    "div",
    { class: "how" },
    steps.map(([iconName, title, text], index) =>
      h(
        "div",
        { class: "how-step" },
        h("div", { class: "how-icon" }, icon(iconName)),
        h("h3", {}, `${index + 1}. ${title}`),
        h("p", { class: "muted" }, text),
      ),
    ),
  );
}

function runId(threadId) {
  const copy = h(
    "button",
    {
      type: "button",
      class: "icon-btn",
      title: "Copy the run ID",
      "aria-label": "Copy the run ID",
      onclick: async () => {
        try {
          await navigator.clipboard.writeText(threadId);
          copy.classList.add("is-done");
          setTimeout(() => copy.classList.remove("is-done"), 1200);
        } catch {
          // Clipboard not available (e.g. not a secure context): the ID is on screen.
        }
      },
    },
    icon("copy"),
  );
  return h("p", { class: "run-id faint" }, "Run ID: ", h("code", {}, threadId), copy);
}

function pillText(state) {
  return {
    awaiting_approval: "Awaiting approval",
    running: "Researching",
    ready: "Report ready",
    empty: "No report",
    failed: "Failed",
  }[state];
}

/** Plan -> Review -> Research -> Report, with the current step highlighted. */
function stepper(state) {
  const active = { awaiting_approval: 1, running: 2, ready: 4, empty: 3, failed: 2 }[state];
  return h(
    "ol",
    { class: "stepper" },
    STEPS.map((step, index) => {
      let status = index < active ? "done" : index === active ? "current" : "todo";
      if (index === active && state === "failed") status = "failed";
      if (index === active && state === "empty") status = "warn";
      return h(
        "li",
        { class: `step step-${status}` },
        h("span", { class: "step-dot" }, status === "done" ? icon("check") : String(index + 1)),
        h("span", { class: "step-text" }, h("span", { class: "step-label" }, step.label), h("span", { class: "step-hint" }, step.hint)),
      );
    }),
  );
}

/** While the run works: each planned section and how far it is. */
function sectionChips(run) {
  return h(
    "ul",
    { class: "section-status" },
    sectionStatuses(run).map((section) =>
      h(
        "li",
        { class: `status-chip status-${section.status}` },
        h("span", { class: "status-dot" }),
        h("span", { class: "status-title" }, section.title),
        h("span", { class: "status-label" }, STATUS_LABELS[section.status] || section.status),
      ),
    ),
  );
}

function outlineCard(run, state) {
  const list = h(
    "ol",
    { class: "outline" },
    run.outline.sections.map((section, index) =>
      h(
        "li",
        { class: "outline-item" },
        h("span", { class: "outline-number" }, String(index + 1)),
        h(
          "div",
          {},
          h("h3", {}, section.title),
          section.description ? h("p", { class: "muted" }, section.description) : null,
          section.subtopics && section.subtopics.length
            ? h("ul", { class: "chips" }, section.subtopics.map((s) => h("li", { class: "chip" }, s)))
            : null,
        ),
      ),
    ),
  );
  return collapsible("Outline", list, { open: state === "awaiting_approval", className: "card card-flat" });
}
