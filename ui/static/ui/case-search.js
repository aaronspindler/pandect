(() => {
  "use strict";
  const form = document.getElementById("case-search");
  if (!form) return;
  const input = form.elements.q;
  const list = document.getElementById("case-search-suggestions");
  const popup = document.getElementById("case-search-popup");
  const scope = document.getElementById("case-search-scope");
  const empty = popup.querySelector("[data-search-empty]");
  const announcement = document.getElementById("case-search-announcement");
  let timer;
  let request;
  let selected = -1;
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-controls", list.id);
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");
  input.setAttribute("aria-keyshortcuts", "Control+k Meta+k");
  const shortcut = form.querySelector("kbd");
  shortcut.textContent = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K";
  shortcut.hidden = false;

  function dismiss() {
    clearTimeout(timer);
    timer = null;
    request?.abort();
    request = null;
    selected = -1;
    input.removeAttribute("aria-activedescendant");
    input.setAttribute("aria-expanded", "false");
    popup.hidden = true;
    list.replaceChildren();
    announcement.textContent = "";
    announcement.classList.add("visually-hidden");
  }

  function addOption(destination, title, label) {
    const option = document.createElement("a");
    option.className = "case-search-option";
    option.href = destination.href;
    option.id = "case-search-option-" + list.children.length;
    option.tabIndex = -1;
    option.setAttribute("role", "option");
    option.setAttribute("aria-selected", "false");
    const name = document.createElement("span");
    name.textContent = title;
    option.append(name);
    if (label) {
      const type = document.createElement("small");
      type.textContent = label;
      option.append(type);
    }
    list.append(option);
    return option;
  }

  async function load(query) {
    timer = null;
    const controller = new AbortController();
    request = controller;
    const timeout = setTimeout(() => controller.abort(), 8000);
    announcement.classList.remove("visually-hidden");
    announcement.textContent = "Finding quick matches…";
    const fullSearch = new URL(form.action);
    for (const [key, value] of new FormData(form)) {
      if (value) fullSearch.searchParams.set(key, value);
    }
    fullSearch.searchParams.set("q", query);
    const url = new URL(form.dataset.suggestionsUrl, location.origin);
    url.search = fullSearch.search;
    try {
      const response = await fetch(url, {
        signal: controller.signal, headers: {Accept: "application/json"}, cache: "no-store", redirect: "manual",
      });
      if (request !== controller || controller.signal.aborted) return;
      const session = window.PandectPrivateSession;
      if (session.clearIfAccessDenied(response)) return;
      if (!response.ok) throw Error("Quick matches unavailable");
      if (!session.matches(response.headers.get("X-Pandect-Session"))) return;
      const {results} = await response.json();
      if (controller.signal.aborted || input.value !== query || document.activeElement !== input) return;
      for (const {url: path, title, label} of results) {
        const destination = new URL(path, location.origin);
        if (destination.origin === location.origin) addOption(destination, title, label);
      }
      const count = list.children.length;
      const local = form.elements.local_only;
      const label = local.type === "hidden" || local.checked ? "Local only" : "Local and Cloudflare AI Search";
      addOption(fullSearch, "Search all results", label).classList.add("case-search-full");
      empty.hidden = Boolean(count);
      popup.hidden = false;
      input.setAttribute("aria-expanded", "true");
      announcement.classList.add("visually-hidden");
      announcement.textContent = count
        ? count + " quick " + (count === 1 ? "match" : "matches") + " in a local sample. Use arrow keys to choose, or submit for all results."
        : "No quick matches in this local sample. Submit for full results.";
    } catch {
      if (request === controller) {
        announcement.textContent = "Quick matches unavailable. Submit for full results.";
      }
    } finally {
      clearTimeout(timeout);
      if (request === controller) request = null;
    }
  }

  function schedule() {
    dismiss();
    const query = input.value;
    if (query.length >= 2 && query.trim()) timer = setTimeout(() => load(query), 180);
  }
  input.addEventListener("focus", () => { scope.hidden = false; });
  input.addEventListener("input", event => { if (!event.isComposing) schedule(); });
  input.addEventListener("compositionend", schedule);
  input.addEventListener("keydown", event => {
    if (event.isComposing) return;
    if (event.key === "Escape") {
      scope.hidden = true;
      if (!popup.hidden || timer || request || !announcement.classList.contains("visually-hidden")) {
        event.preventDefault();
        dismiss();
      }
      return;
    }
    if (popup.hidden) return;
    if (event.key === "Enter" && selected >= 0) {
      event.preventDefault();
      list.children[selected].click();
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    if (selected !== -1) list.children[selected].setAttribute("aria-selected", "false");
    const last = list.children.length - 1;
    selected = event.key === "ArrowDown" ? Math.min(selected + 1, last) : (selected <= 0 ? last : selected - 1);
    const option = list.children[selected];
    option.setAttribute("aria-selected", "true");
    input.setAttribute("aria-activedescendant", option.id);
    option.scrollIntoView({block:"nearest"});
  });
  // Keep DOM focus on the combobox until the selected link navigates.
  list.addEventListener("mousedown", event => { if (event.button === 0) event.preventDefault(); });
  input.addEventListener("blur", dismiss);
  form.addEventListener("submit", dismiss);
  document.addEventListener("keydown", event => {
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "k") {
      event.preventDefault();
      input.focus();
      input.select();
    }
  });
  window.addEventListener("pagehide", dismiss);
  document.addEventListener("pandect:before-navigate", dismiss);
  document.addEventListener("pandect:access-lost", dismiss);
})();

// Related results can take longer than exact text. A new visit cancels both.
window.PandectPage(signal => {
  const session = window.PandectPrivateSession;

  // The live regions outlast result replacements. Announce each outcome once,
  // without reading every scan tick or the evidence text.
  function announce(region) {
    const status = document.getElementById(region.id + "-status");
    const summary = [...region.querySelectorAll(":scope > p")].map(p => p.textContent.trim());
    if (status) status.textContent = region.querySelector("h2").textContent + ". " + summary.join(" ");
  }

  async function update(region) {
    const group = region.dataset.searchGroup || "exact";
    let url = region.dataset.searchGroup ? location.href : region.querySelector("[data-search-continue]")?.href;
    while (url && !signal.aborted && region.isConnected) {
      try {
        const result = await session.fetchHTML(url, {
          signal, stale: () => !region.isConnected,
          headers: {"X-Pandect-Search": group},
        });
        if (!result || signal.aborted || !region.isConnected) return;
        const replacement = result.page.getElementById(region.id);
        if (!replacement) throw Error("Missing search results");
        if (!session.checkRole(replacement.dataset.role)) return;
        const focused = document.activeElement;
        const keepFocus = region.contains(focused);
        const focusedHit = [...region.querySelectorAll(".case-search-hit")].indexOf(focused);
        region.replaceWith(replacement);
        region = replacement;
        if (keepFocus) {
          const target = region.querySelectorAll(".case-search-hit")[focusedHit] ||
            (focused.matches("[data-search-continue]") && region.querySelector("[data-search-continue]"));
          (target || region.querySelector("h2")).focus({preventScroll: true});
        }
        url = region.querySelector("[data-search-continue]")?.href;
        if (!url) announce(region);
      } catch (error) {
        if (signal.aborted || !region.isConnected) return;
        region.removeAttribute("aria-busy");
        const progress = region.querySelector(":scope > p");
        if (region.querySelector("[data-search-continue]")) {
          progress.append(" Local search paused. Continue to finish checking the case.");
        } else if (error.status === 429) {
          progress.textContent = "Search has reached its request limit. Try again shortly.";
        } else {
          progress.textContent = "These results are unavailable. Submit your search again to retry.";
        }
        announce(region);
        return;
      }
    }
  }

  for (const region of document.querySelectorAll("#case-exact, #case-related")) void update(region);
  document.addEventListener("htmx:afterSwap", event => {
    if (event.target.id === "case-exact") void update(event.target);
  }, {signal});
});
