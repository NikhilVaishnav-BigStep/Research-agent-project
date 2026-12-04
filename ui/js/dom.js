// DOM helpers. Everything on the page is built with these, never with innerHTML, so text
// from the API (topics, report text, LLM output, page titles) is always shown as text.

const SVG_NS = "http://www.w3.org/2000/svg";

/**
 * Create an element.
 *   h("button", { class: "btn", onclick: save, disabled: true }, icon("check"), "Save")
 * `props`: `class`, `dataset` (object), `on<event>` handlers, boolean attributes, or any
 * other attribute. Children: nodes, strings (as text), arrays; null/false are skipped.
 */
export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else if (key === "value") el.value = value;
    else if (value === true) el.setAttribute(key, "");
    else el.setAttribute(key, String(value));
  }
  append(el, children);
  return el;
}

export function append(parent, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    parent.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return parent;
}

export function clear(el) {
  el.replaceChildren();
  return el;
}

/** Append children like `h` does (strings as text, null/false skipped). */
export function add(parent, ...children) {
  return append(parent, children);
}

/** Replace the element's content with `children`. */
export function fill(parent, ...children) {
  return append(clear(parent), children);
}

/** An http(s) URL as given, or null: nothing else may become a link target. */
export function safeUrl(url) {
  return typeof url === "string" && /^https?:\/\//i.test(url.trim()) ? url.trim() : null;
}

/** A link that opens in a new tab; plain text if the URL is not http(s). */
export function externalLink(url, text, props = {}) {
  const href = safeUrl(url);
  if (!href) return h("span", props, text);
  return h("a", { ...props, href, target: "_blank", rel: "noopener noreferrer" }, text);
}

// Icons: 24x24 outline paths (stroke = currentColor).
const ICONS = {
  search: ["M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14z", "M20 20l-3.800-3.800"],
  report: ["M7 3h7l5 5v13H7z", "M14 3v5h5", "M10 13h6", "M10 17h6"],
  analysis: ["M4 20V10", "M10 20V4", "M16 20v-7", "M22 20H2"],
  chat: ["M21 12a8 8 0 0 1-11.800 7L4 20l1.200-4.600A8 8 0 1 1 21 12z"],
  evaluation: ["M9 4h6v3H9z", "M8 5H6v16h12V5h-2", "M9 14l2 2 4-4"],
  check: ["M5 12.500l4.500 4.500L19 7.500"],
  "check-circle": ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z", "M8 12.500l2.800 2.800L16 10"],
  warning: ["M12 4 2.500 20h19z", "M12 10v4.500", "M12 17.500v.100"],
  error: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z", "M9 9l6 6", "M15 9l-6 6"],
  info: ["M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z", "M12 11v5.500", "M12 7.500v.100"],
  download: ["M12 4v11", "M7.500 11 12 15.500 16.500 11", "M5 20h14"],
  copy: ["M9 9h11v11H9z", "M5 15H4V4h11v1"],
  refresh: ["M20 11a8 8 0 0 0-14.300-4.500L4 8", "M4 4v4h4", "M4 13a8 8 0 0 0 14.300 4.500L20 16", "M20 20v-4h-4"],
  edit: ["M4 20h4L19 9l-4-4L4 16z", "M13.500 6.500l4 4"],
  send: ["M4 12 20 4l-6 16-3-7z", "M11 13l4-4"],
  arrow: ["M5 12h14", "M13 6l6 6-6 6"],
  external: ["M14 5h5v5", "M19 5l-8 8", "M11 6H6v12h12v-5"],
  bulb: ["M9 17h6", "M10 20h4", "M12 3a6 6 0 0 0-3.500 10.900V16h7v-2.100A6 6 0 0 0 12 3z"],
  trend: ["M3 17l6-6 4 4 8-8", "M15 7h6v6"],
  shield: ["M12 3 5 6v6c0 4.500 3 7.500 7 9 4-1.500 7-4.500 7-9V6z", "M12 9v4", "M12 16v.100"],
  steps: ["M4 7l2 2 3-3.500", "M4 16l2 2 3-3.500", "M13 7h7", "M13 16h7"],
  database: ["M5 6c0-1.700 3.100-3 7-3s7 1.300 7 3-3.100 3-7 3-7-1.300-7-3z", "M5 6v6c0 1.700 3.100 3 7 3s7-1.300 7-3V6", "M5 12v6c0 1.700 3.100 3 7 3s7-1.300 7-3v-6"],
  plus: ["M12 5v14", "M5 12h14"],
  outline: ["M8 6h12", "M8 12h12", "M8 18h12", "M4 6h.100", "M4 12h.100", "M4 18h.100"],
  user: ["M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8z", "M4.500 20a7.500 7.500 0 0 1 15 0"],
  menu: ["M4 7h16", "M4 12h16", "M4 17h16"],
  close: ["M6 6l12 12", "M18 6 6 18"],
  collapse: ["M11 7l-5 5 5 5", "M18 7l-5 5 5 5"],
  sun: ["M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z", "M12 2.500v2", "M12 19.500v2", "M2.500 12h2", "M19.500 12h2", "M5.300 5.300l1.400 1.400", "M17.300 17.300l1.400 1.400", "M5.300 18.700l1.400-1.400", "M17.300 6.700l1.400-1.400"],
  moon: ["M20 14.500A8 8 0 0 1 9.500 4a8 8 0 1 0 10.500 10.500z"],
  book: ["M5 4h11a3 3 0 0 1 3 3v13H8a3 3 0 0 1-3-3z", "M5 17a3 3 0 0 1 3-3h11"],
};

export function icon(name, className = "icon") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", className);
  for (const d of ICONS[name] || []) {
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}
