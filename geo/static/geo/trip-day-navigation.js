// Keep the Leaflet instance and its viewport while replacing the dated records.
window.PandectPage(lifecycle => {
  "use strict";
  const browser = document.getElementById("day-browser");
  if (!browser || !window.PandectWorkspace) return;
  const listeners = {signal: lifecycle};
  const panel = browser.querySelector("[data-day-map]");
  const status = document.getElementById("day-navigation-status");
  const session = window.PandectPrivateSession;
  let displayed = location.search, pending;
  const mapSpace = () => {
    const height = panel.getBoundingClientRect().height;
    const stacked = matchMedia("(max-width: 57.999rem)").matches;
    const fits = !panel.querySelector("[data-day-canvas]").hidden &&
      height < (stacked ? innerHeight * 0.55 : innerHeight - 24) && matchMedia("(min-height: 38rem)").matches;
    browser.classList.toggle("day-can-stick", fits);
    browser.style.setProperty("--day-map-space", fits && stacked ? (height + 16) + "px" : "0px");
  };
  const observer = new ResizeObserver(mapSpace);
  observer.observe(panel);
  window.addEventListener("resize", mapSpace, listeners);
  lifecycle.addEventListener("abort", () => { pending?.abort(); observer.disconnect(); });

  async function changeDay(url, restoring = false) {
    pending?.abort();
    const request = new AbortController();
    pending = request;
    const signal = AbortSignal.any([lifecycle, request.signal, AbortSignal.timeout(15000)]);
    status.classList.remove("sr-only");
    status.textContent = "Loading day…";
    try {
      const response = await fetch(url, {mode: "same-origin", credentials: "same-origin",
        redirect: "manual", cache: "no-store", signal});
      if (request.signal.aborted || lifecycle.aborted || session.clearIfAccessDenied(response)) return;
      if (!response.ok) throw Error("Day unavailable");
      if (!session.matches(response.headers.get("X-Pandect-Session"))) return;
      const next = new DOMParser().parseFromString(await response.text(), "text/html");
      if (request.signal.aborted || lifecycle.aborted) return;
      if (!session.checkRole(next.querySelector("script[data-case-role]")?.dataset.caseRole)) return;
      const nextMap = next.querySelector("[data-day-map]");
      // A new provider approval or session needs its own document security policy.
      if (next.body.dataset.workspaceCase !== document.body.dataset.workspaceCase ||
          !nextMap || nextMap.dataset.tileUrl !== panel.dataset.tileUrl ||
          nextMap.dataset.tileAttribution !== panel.dataset.tileAttribution) {
        location.replace(url);
        return;
      }
      const controls = document.getElementById("day-controls");
      const results = document.getElementById("day-results");
      const active = document.activeElement;
      const restoreFocus = controls.contains(active) || results.contains(active);
      if (!restoring) window.PandectWorkspace.pushLocal(url, active);
      displayed = url.search;
      controls.replaceWith(next.getElementById("day-controls"));
      results.replaceWith(next.getElementById("day-results"));
      browser.querySelector(".trip-view-nav").replaceWith(next.querySelector(".trip-view-nav"));
      document.dispatchEvent(new Event("pandect:trip-day-changed"));
      const heading = document.getElementById("trip-list");
      const error = browser.querySelector("[data-error-summary]");
      status.classList.add("sr-only");
      status.textContent = error ? "Check the day and vehicle." : "Showing " + heading.textContent.trim() + ".";
      const jumpToList = !restoring && url.hash === "#trip-list";
      if (jumpToList) heading.scrollIntoView({block: "start"});
      if (restoreFocus || error || jumpToList) {
        const target = error || (jumpToList ? heading : document.getElementById(active.id)) || heading;
        target.focus({preventScroll: !error && target !== heading});
      }
    } catch {
      if (!request.signal.aborted && !lifecycle.aborted) {
        // A normal visit retains the server-rendered form and source links.
        if (restoring) location.reload();
        else location.assign(url);
      }
    } finally {
      if (pending === request) pending = null;
    }
  }

  browser.addEventListener("click", event => {
    const link = event.target.closest(".day-step a, #day-results .pagination a");
    if (!link || event.defaultPrevented || !window.PandectPage.isPlainClick(event)) return;
    event.preventDefault();
    changeDay(new URL(link.href));
  }, listeners);
  browser.addEventListener("submit", event => {
    const form = event.target;
    if (!form.matches("#day-controls form")) return;
    event.preventDefault();
    const url = new URL(form.action);
    url.search = new URLSearchParams(new FormData(form)).toString();
    changeDay(url);
  }, listeners);
  window.addEventListener("popstate", () => {
    // Same-document jumps to map/list headings already have native Back behavior.
    const url = new URL(location.href);
    window.PandectWorkspace.replaceLocal(url);
    if (url.search !== displayed) {
      changeDay(url, true);
    } else if (pending) {
      pending.abort();
      status.classList.add("sr-only");
      status.textContent = "";
    }
  }, listeners);
});
