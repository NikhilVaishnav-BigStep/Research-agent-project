// Entry point: sidebar navigation and a small hash router (#/research, #/report, ...).

import { clear, h, icon } from "./dom.js";
import "./shell.js";
import { store } from "./store.js";
import { renderAnalysis } from "./pages/analysis.js";
import { renderChat } from "./pages/chat.js";
import { renderEvaluation } from "./pages/evaluation.js";
import { renderReport } from "./pages/report.js";
import { renderResearch } from "./pages/research.js";

const PAGES = [
  { id: "research", title: "Research", icon: "search", render: renderResearch },
  { id: "report", title: "Report", icon: "report", render: renderReport, wide: true },
  { id: "analysis", title: "Analysis", icon: "analysis", render: renderAnalysis },
  { id: "chat", title: "Chat", icon: "chat", render: renderChat },
  { id: "evaluation", title: "Evaluation", icon: "evaluation", render: renderEvaluation, hideNav: true },
];

const nav = document.getElementById("nav");
const pageRoot = document.getElementById("page");
let current = null; // the context of the page on screen

/**
 * What a page gets besides its root element. A page that waits (polling, a slow
 * request) checks `alive` before touching the DOM again, and schedules with `later`,
 * so nothing from a page the user has left runs.
 */
function newContext() {
  const timers = new Set();
  const context = {
    alive: true,
    later(task, ms) {
      const timer = setTimeout(() => {
        timers.delete(timer);
        if (context.alive) task();
      }, ms);
      timers.add(timer);
    },
    stop() {
      context.alive = false;
      for (const timer of timers) clearTimeout(timer);
      timers.clear();
    },
  };
  return context;
}

function pageFromHash() {
  const id = window.location.hash.replace(/^#\/?/, "").split(/[/?]/)[0];
  return PAGES.find((page) => page.id === id) || PAGES[0];
}

function show() {
  const page = pageFromHash();
  if (current) current.stop();
  current = newContext();

  for (const link of nav.querySelectorAll("a")) {
    if (link.dataset.page === page.id) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  document.title = `${page.title} · ResearchPilot`;
  pageRoot.className = page.wide ? "page page-wide" : "page";
  // Restart the fade-in for the new page.
  pageRoot.style.animation = "none";
  void pageRoot.offsetWidth;
  pageRoot.style.animation = "";
  clear(pageRoot);
  window.scrollTo(0, 0);
  page.render(pageRoot, current);
}

function showCurrentRun() {
  const threadId = store.get("threadId", "");
  document.getElementById("current-run").hidden = !threadId;
  document.getElementById("current-run-id").textContent = threadId;
}

for (const page of PAGES) {
  // The Evaluation page stays routable (#/evaluation) but has no sidebar button for now.
  if (page.hideNav) continue;
  nav.append(
    h(
      "a",
      { class: "nav-link", href: `#/${page.id}`, title: page.title, dataset: { page: page.id } },
      icon(page.icon),
      h("span", {}, page.title),
    ),
  );
}

window.addEventListener("hashchange", show);
store.onChange(showCurrentRun);
showCurrentRun();
show();
