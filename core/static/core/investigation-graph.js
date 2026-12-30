// The case activity controller owns the stream, polling, retry and access checks.
window.PandectGraph = function (region, options) {
  "use strict";
  const {notice, status, signal, retryUpdates} = options;
  let displayed = options.versions;
  const keys = ["findings", "evidence", "images", "people", "vehicles", "search"];
  const views = 'nav[aria-label="Graph views"]';
  const newer = (a, b) => keys.some(key => a[key] > b[key]);
  let requested = false, loading = false;
  // Keep the focused original while the reader activates the update link.
  let original;
  document.addEventListener("focusin", event => {
    if (event.target !== notice) original = event.target.closest('[id^="record-"]');
  }, {signal});
  const record = () => region.contains(original) ? original :
    region.querySelector('[id^="record-"]:focus-within, [id^="record-"]:target');
  const identity = node => node.dataset.graphKey || node.id;
  const rows = node => [...node.querySelectorAll('[data-graph-key], [id^="record-"]')].map(identity);
  const checked = () => [...region.querySelectorAll('input[name="chosen"]')]
    .filter(input => input.type === "hidden" || input.checked).map(input => input.value);

  function offer() {
    notice.hidden = false;
    notice.href = location.href;
    status.className = "visually-hidden";
    status.textContent = "Updated graph results are available.";
  }

  notice.addEventListener("click", event => {
    if (!window.PandectPage.isPlainClick(event)) return;
    event.preventDefault();
    requested = true;
    retryUpdates();
  }, {signal});

  function replace(fresh, page, url, removed) {
    const active = document.activeElement;
    const anchor = record() || region.querySelector("#citation") ||
      (region.contains(active) && active.closest("[id]"));
    const nextAnchor = anchor && fresh.querySelector("#" + CSS.escape(anchor.id));
    const top = anchor && anchor.getBoundingClientRect().top;
    const focused = region.contains(active);
    const manual = active === notice || (requested && active === document.body);
    const fallback = fresh.querySelector("#citation, #day-heading") || fresh.querySelector("h2");
    const nextFocus = focused && (active.id ? fresh.querySelector("#" + CSS.escape(active.id)) :
      nextAnchor && [...nextAnchor.querySelectorAll("a, summary, button")].find(
        item => item.textContent.trim() === active.textContent.trim()));
    const disclosure = region.querySelector(".graph-reader details");
    if (disclosure?.open) fresh.querySelector(".graph-reader details")?.setAttribute("open", "");
    if (!window.PandectWorkspace.replaceLocal(url, {})) return false;
    const navigation = document.querySelector(views);
    if (removed) document.querySelector("[data-graph-back]")?.remove();
    const links = page.querySelectorAll(views + " a");
    navigation.querySelectorAll("a").forEach((link, i) => link.setAttribute("href", links[i].getAttribute("href")));
    document.title = page.title;
    region.replaceWith(fresh);
    region = fresh;
    notice.hidden = true;
    status.className = removed ? "notice" : "visually-hidden";
    status.textContent = removed ? "This selection is no longer available. Showing current results." : "Graph updated.";
    if (focused || manual || (removed && active === document.body)) {
      const target = removed ? navigation.querySelector('[aria-current="page"]') : nextFocus || nextAnchor || fallback;
      if (!target.hasAttribute("tabindex") && target.tabIndex < 0) target.tabIndex = -1;
      target.focus({preventScroll: true});
      if (manual || removed) target.scrollIntoView({block: "nearest"});
    }
    if (nextAnchor && !manual && !removed) window.scrollBy(0, nextAnchor.getBoundingClientRect().top - top);
    return true;
  }

  async function refresh(versions, requestSignal) {
    if (!requested && !newer(versions, displayed)) return;
    // A same-page anchor jump does not change the authorized graph.
    const address = () => location.href.split("#", 1)[0];
    const start = address();
    const url = new URL(start);
    const apply = requested;
    const selection = checked();
    if (region.querySelector('input[name="chosen"]')) {
      url.searchParams.delete("chosen");
      for (const pk of selection) url.searchParams.append("chosen", pk);
    }
    const selected = record()?.id;
    const headers = {"X-Pandect-Live": "graph"};
    if (selected) headers["X-Pandect-Graph-Record"] = selected.slice("record-".length);
    const stale = () => signal.aborted || !region.isConnected || document.hidden || start !== address() ||
      document.querySelector('[data-workspace-status][aria-busy="true"]');
    loading = true;
    try {
      const response = await window.PandectPrivateSession.fetchHTML(url, {
        headers, signal: requestSignal, stale,
      });
      if (!response) return;
      const page = response.page;
      if (response.headers.get("X-Pandect-Live") !== "graph" ||
          page.body.dataset.workspaceCase !== document.body.dataset.workspaceCase) throw Error("Wrong graph");
      if (!window.PandectPrivateSession.checkRole(page.querySelector("script[data-case-role]")?.dataset.caseRole)) return;
      const fresh = page.querySelector(".graph-workspace");
      const incoming = JSON.parse(page.getElementById("case-activity-versions").textContent);
      if (!fresh || newer(versions, incoming) || newer(displayed, incoming)) throw Error("Stale graph");
      if (selection.join() !== checked().join() || selected !== record()?.id) {
        // A response about the previous choice cannot clear the new one.
        retryUpdates();
        return;
      }
      const reset = response.headers.get("X-Pandect-Graph-Reset") === "1";
      const removed = reset || (selected && !fresh.querySelector("#" + CSS.escape(selected))) ||
        fresh.hasAttribute("data-graph-unavailable");
      const before = rows(region);
      const after = rows(fresh);
      const moved = before.length && (before.length !== after.length || before.some((key, i) => key !== after[i]));
      const link = region.querySelector("a:focus");
      const reviewing = document.activeElement === notice || (link && (!link.id || !page.getElementById(link.id))) ||
        region.querySelector("form:focus-within, .graph-reader:focus-within") ||
        [...region.querySelectorAll('input[type="checkbox"]')].some(input => input.checked !== input.defaultChecked) ||
        !document.getSelection()?.isCollapsed || document.querySelector("dialog[open]");
      if (!removed && !apply && (moved || reviewing)) {
        displayed = incoming;
        requested = false;
        offer();
        return;
      }
      if (reset) {
        const tab = page.querySelector(views + ' [aria-current="page"]');
        url.search = new URL(tab.getAttribute("href"), url).search;
      }
      if (!removed && page.getElementById(location.hash.slice(1))) url.hash = location.hash;
      const number = fresh.querySelector("[data-graph-page]")?.dataset.graphPage;
      if (number && (number !== "1" || url.searchParams.has("page"))) url.searchParams.set("page", number);
      if (replace(fresh, page, url, removed)) {
        displayed = incoming;
        requested = false;
      }
    } catch (error) {
      if (!stale() && !requestSignal.aborted) offer();
      throw error;
    } finally {
      loading = false;
    }
  }
  return {refresh, get loading() { return loading; }};
};
