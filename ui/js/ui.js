// Small reusable pieces of the interface.

import { clear, h, icon } from "./dom.js";

const ALERT_ICONS = { success: "check-circle", warning: "warning", error: "error", info: "info" };

/** A message box. `kind`: "success" | "warning" | "error" | "info". */
export function alertBox(kind, ...content) {
  return h(
    "div",
    { class: `alert alert-${kind}`, role: kind === "error" ? "alert" : "status", dataset: { kind } },
    icon(ALERT_ICONS[kind] || "info", "icon alert-icon"),
    h("div", { class: "alert-body" }, ...content),
  );
}

/** Message parts (strings or { strong: text }) as nodes. */
export function richText(parts) {
  return parts.map((part) => (typeof part === "string" ? part : h("strong", {}, part.strong)));
}

/** A spinner with a line of text, for work the user waits on. */
export function loading(text) {
  return h("div", { class: "loading", role: "status" }, h("span", { class: "spinner" }), h("span", {}, text));
}

/** A card: optional title row (with an icon), then content. */
export function card({ title = null, iconName = null, className = "", actions = null } = {}, ...content) {
  const head =
    title || actions
      ? h(
          "div",
          { class: "card-head" },
          title ? h("h2", { class: "card-title" }, iconName ? icon(iconName) : null, title) : null,
          actions ? h("div", { class: "card-actions" }, actions) : null,
        )
      : null;
  return h("section", { class: `card ${className}`.trim() }, head, ...content);
}

/** A button. `variant`: "primary" | "secondary" | "ghost". */
export function button(label, { variant = "secondary", iconName = null, ...props } = {}) {
  return h("button", { type: "button", class: `btn btn-${variant}`, ...props }, iconName ? icon(iconName) : null, h("span", {}, label));
}

/**
 * Run `task` while `btn` is disabled and shows a spinner with `busyLabel`. Returns what
 * the task returns; errors pass through to the caller.
 */
export async function withBusy(btn, busyLabel, task) {
  const original = [...btn.childNodes];
  btn.disabled = true;
  btn.classList.add("is-busy");
  clear(btn).append(h("span", { class: "spinner spinner-small" }), h("span", {}, busyLabel));
  try {
    return await task();
  } finally {
    btn.disabled = false;
    btn.classList.remove("is-busy");
    clear(btn).append(...original);
  }
}

/** A sentiment badge: "positive" | "neutral" | "negative". */
export function sentimentBadge(label, { large = false } = {}) {
  const known = ["positive", "neutral", "negative"].includes(label) ? label : "neutral";
  const text = label.charAt(0).toUpperCase() + label.slice(1);
  return h("span", { class: `badge badge-${known}${large ? " badge-large" : ""}`, dataset: { sentiment: known } }, text);
}

/** A collapsible block (native <details>). */
export function collapsible(summary, content, { open = false, className = "" } = {}) {
  return h(
    "details",
    { class: `collapsible ${className}`.trim(), open },
    h("summary", {}, h("span", { class: "collapsible-title" }, summary)),
    h("div", { class: "collapsible-body" }, content),
  );
}

/** A labelled form field. `control` is the input, select or textarea element. */
export function field(label, control, { help = null, className = "" } = {}) {
  const id = control.id || `f-${Math.random().toString(36).slice(2, 9)}`;
  control.id = id;
  return h(
    "div",
    { class: `field ${className}`.trim() },
    h("label", { for: id }, label),
    control,
    help ? h("p", { class: "field-help" }, help) : null,
  );
}

/**
 * The "Run ID" form shown on the Report, Analysis and Chat pages.
 * `onOpen(id)` is called with the trimmed ID when the form is submitted.
 */
export function runIdForm({ value, help, onOpen }) {
  const input = h("input", { type: "text", name: "run-id", value: value || "", autocomplete: "off", spellcheck: "false", placeholder: "Paste a run ID" });
  const form = h(
    "form",
    {
      class: "run-id-form",
      onsubmit: (event) => {
        event.preventDefault();
        onOpen(input.value.trim());
      },
    },
    field("Run ID", input, { help }),
    button("Open", { variant: "secondary", type: "submit" }),
  );
  return form;
}

/** A run's errors log ("Run notes" / "Analysis notes"), collapsed. */
export function notes(title, records) {
  if (!records || !records.length) return null;
  return collapsible(
    `${title} (${records.length})`,
    h(
      "ul",
      { class: "notes" },
      records.map((record) => h("li", {}, h("span", { class: "notes-node" }, record.node), record.message)),
    ),
    { className: "notes-block" },
  );
}

/** A progress bar with its label. */
export function progressBar({ value, label }, state = "running") {
  const fill = h("div", { class: "progress-fill" });
  fill.style.width = `${Math.round(value * 100)}%`;
  return h(
    "div",
    { class: `progress progress-${state}` },
    h(
      "div",
      { class: "progress-track", role: "progressbar", "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": Math.round(value * 100) },
      fill,
    ),
    h("p", { class: "progress-label" }, label),
  );
}

/** A centred hint for a page with nothing to show yet. */
export function emptyState(iconName, title, text, action = null) {
  return h(
    "div",
    { class: "empty" },
    h("div", { class: "empty-icon" }, icon(iconName)),
    h("h2", {}, title),
    h("p", { class: "muted" }, text),
    action,
  );
}

/** The usual page heading. */
export function pageHead(eyebrow, title, lead) {
  return h(
    "header",
    { class: "page-head" },
    h("span", { class: "page-eyebrow" }, eyebrow),
    h("h1", {}, title),
    lead ? h("p", { class: "page-lead" }, lead) : null,
  );
}
