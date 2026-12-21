// Resolve the browser's appearance preference before the first paint.
(() => {
  "use strict";
  const key = "pandect-theme";
  const root = document.documentElement;
  function apply(value) {
    if (value === "light" || value === "dark") root.dataset.theme = value;
    else delete root.dataset.theme;
    const picker = document.querySelector("[data-theme-picker]");
    if (picker) picker.value = root.dataset.theme || "system";
    document.dispatchEvent(new Event("pandect:theme"));
  }
  try { apply(localStorage.getItem(key)); } catch { /* Storage can be disabled. */ }
  window.addEventListener("storage", event => {
    if (event.key === key || event.key === null) apply(event.newValue);
  });
  document.addEventListener("DOMContentLoaded", () => {
    const picker = document.querySelector("[data-theme-picker]");
    if (!picker) return;
    picker.value = root.dataset.theme || "system";
    picker.parentElement.hidden = false;
    picker.addEventListener("change", () => {
      apply(picker.value);
      try {
        if (root.dataset.theme) localStorage.setItem(key, root.dataset.theme);
        else localStorage.removeItem(key);
      } catch { /* The selection still applies until the next page load. */ }
    });
  });
})();
