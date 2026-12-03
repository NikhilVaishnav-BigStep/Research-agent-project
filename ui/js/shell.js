// Shell controls: collapsible sidebar (desktop), drawer (tablet and phone), light/dark theme.
// Choices are remembered in localStorage when it is available; the page works without it.

import { clear, icon } from "./dom.js";

const shell = document.getElementById("shell");
const root = document.documentElement;
const MOBILE = window.matchMedia("(max-width: 860px)");
const SIDEBAR_KEY = "rp-sidebar";
const THEME_KEY = "rp-theme";

function read(key) {
  try {
    return localStorage.getItem(key);
  } catch (error) {
    return null;
  }
}

function write(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (error) {
    /* storage blocked: the choice lasts until the page closes */
  }
}

// ------------------------------------------------------------------------------ sidebar

const collapseButton = document.getElementById("collapse-btn");
const closeButton = document.getElementById("close-btn");
const menuButton = document.getElementById("menu-btn");
const scrim = document.getElementById("scrim");

function setCollapsed(collapsed, remember) {
  shell.dataset.collapsed = String(collapsed);
  const label = collapsed ? "Expand sidebar" : "Collapse sidebar";
  collapseButton.setAttribute("aria-label", label);
  collapseButton.title = label;
  collapseButton.setAttribute("aria-expanded", String(!collapsed));
  if (remember) write(SIDEBAR_KEY, collapsed ? "collapsed" : "expanded");
}

function setDrawer(open) {
  shell.dataset.drawer = open ? "open" : "closed";
  scrim.hidden = !open;
  menuButton.setAttribute("aria-expanded", String(open));
  document.body.style.overflow = open ? "hidden" : "";
}

function initSidebar() {
  clear(collapseButton);
  collapseButton.append(icon("collapse"));
  clear(closeButton);
  closeButton.append(icon("close"));
  clear(menuButton);
  menuButton.append(icon("menu"));

  // No saved choice: start as a rail on narrow desktop windows.
  const saved = read(SIDEBAR_KEY);
  setCollapsed(saved ? saved === "collapsed" : window.innerWidth < 1100, false);
  setDrawer(false);

  collapseButton.addEventListener("click", () => setCollapsed(shell.dataset.collapsed !== "true", true));
  menuButton.addEventListener("click", () => setDrawer(shell.dataset.drawer !== "open"));
  closeButton.addEventListener("click", () => {
    setDrawer(false);
    menuButton.focus();
  });
  scrim.addEventListener("click", () => setDrawer(false));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && shell.dataset.drawer === "open") {
      setDrawer(false);
      menuButton.focus();
    }
  });
  // Choosing a page closes the drawer; leaving phone width resets it.
  document.getElementById("nav").addEventListener("click", (event) => {
    if (event.target.closest("a")) setDrawer(false);
  });
  window.addEventListener("hashchange", () => setDrawer(false));
  MOBILE.addEventListener("change", () => setDrawer(false));
}

// -------------------------------------------------------------------------------- theme

const themeButtons = document.querySelectorAll("[data-theme-toggle]");
const SYSTEM_DARK = window.matchMedia("(prefers-color-scheme: dark)");

function currentTheme() {
  return root.dataset.theme || (SYSTEM_DARK.matches ? "dark" : "light");
}

function paintThemeButtons() {
  const dark = currentTheme() === "dark";
  const label = dark ? "Light mode" : "Dark mode";
  for (const button of themeButtons) {
    clear(button);
    button.append(icon(dark ? "sun" : "moon"));
    if (button.classList.contains("nav-link")) {
      const text = document.createElement("span");
      text.textContent = label;
      button.append(text);
    }
    button.setAttribute("aria-label", `Switch to ${label.toLowerCase()}`);
    button.title = `Switch to ${label.toLowerCase()}`;
  }
}

function initTheme() {
  paintThemeButtons();
  for (const button of themeButtons) {
    button.addEventListener("click", () => {
      const next = currentTheme() === "dark" ? "light" : "dark";
      root.dataset.theme = next;
      write(THEME_KEY, next);
      paintThemeButtons();
    });
  }
  // Without a saved choice the icon follows the system setting.
  SYSTEM_DARK.addEventListener("change", paintThemeButtons);
}

initSidebar();
initTheme();
