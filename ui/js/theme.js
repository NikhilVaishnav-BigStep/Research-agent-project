// Runs in <head>, before the page paints, so a saved choice never flashes the wrong theme.
// No saved choice: the CSS follows the system setting (prefers-color-scheme).
(function () {
  try {
    var saved = localStorage.getItem("rp-theme");
    if (saved === "dark" || saved === "light") document.documentElement.dataset.theme = saved;
  } catch (error) {
    /* storage blocked: follow the system setting */
  }
})();
