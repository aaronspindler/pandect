(() => {
  "use strict";
  let page, source;
  let nextStreamAttempt = 0;

  function closeStream() {
    source?.close();
    source = null;
  }
  function refreshDeadline(root) {
    const delay = root.querySelector("[data-live-refresh-after]")?.dataset.liveRefreshAfter;
    return delay === undefined ? Infinity : performance.now() + Number(delay);
  }
  function openStream(activity) {
    const url = activity.dataset.caseEventsUrl;
    if (!url || !window.EventSource || document.hidden) return;
    if (source?.url === new URL(url, location.href).href && source.readyState !== EventSource.CLOSED) return;
    closeStream();
    source = new EventSource(url);
    // A fresh snapshot after subscription covers reconnects and the interval
    // between rendering the page and starting to listen for committed changes.
    source.onopen = () => {
      nextStreamAttempt = 0;
      page?.invalidate();
    };
    source.addEventListener("change", () => page?.invalidate());
    source.addEventListener("access-lost", () => {
      closeStream();
      window.PandectPrivateSession.clearPrivatePage();
    });
    source.onerror = () => {
      // EventSource retries an interrupted stream. A failed HTTP handshake
      // can instead close it permanently; the fallback will try again later.
      nextStreamAttempt = Date.now() + 60000;
      page?.fallback();
    };
  }
  function mountPage(activity, signal) {
    const listeners = {signal};
    const badge = activity.querySelector("#processing-activity-count");
    const controls = document.querySelector("[data-live-controls]");
    const feedback = controls || document.querySelector("[data-activity-feedback]");
    const message = feedback.querySelector("[data-live-message], [data-activity-message]");
    const retry = feedback.querySelector("[data-live-refresh], [data-activity-retry]");
    const regions = () => [...document.querySelectorAll("[data-live-region]")];
    const waiting = new Map();
    const savedControls = document.querySelector("[data-live-saved-controls]");
    const changedSaved = new Set();
    let refreshSaved = false;
    const localWork = () => regions().some(region => (waiting.get(region) || region).dataset.livePoll === "true");
    const chatId = document.querySelector("[data-live-chat]")?.dataset.liveChat;
    let chatProgress;
    const watchesTripWork = Boolean(document.querySelector("[data-live-watch-work]"));
    const discoversWork = watchesTripWork || Boolean(document.querySelector("#processing-activity, #evidence-findings"));
    const initial = document.getElementById("case-activity-versions");
    let versions = initial ? JSON.parse(initial.textContent) : null;
    let displayed = versions;
    let caseBusy = localWork();
    let timer, controller, failures = 0, stopped = false, forceNext = false;
    const paused = () => failures >= 3;
    let fragmentDue = false;
    let snapshotDue = false;
    let deadline = refreshDeadline(document);

    // A collection remains stable until its reader explicitly requests fresh results.
    const collection = document.querySelector("[data-collection-kind]");
    const graphRegion = document.querySelector(".graph-workspace");
    let notice, noticeStatus;
    if (collection || graphRegion) {
      notice = document.createElement("a");
      notice.className = "record-link";
      notice.textContent = "Show updated results";
      notice.dataset.refreshResults = "";
      notice.hidden = true;
      noticeStatus = document.createElement(graphRegion ? "p" : "span");
      noticeStatus.className = "visually-hidden";
      noticeStatus.setAttribute("role", "status");
      (collection || graphRegion).before(noticeStatus, notice);
    }
    const graph = graphRegion && window.PandectGraph(graphRegion, {
      notice, status: noticeStatus, signal, versions, retryUpdates,
    });
    function showCollectionChange() {
      if (!collection || !displayed || !versions) return;
      const kind = collection.dataset.collectionKind;
      const keys = kind === "case-tools" ? ["evidence", "findings", "important", "work"] :
        kind === "important" ? ["important", "evidence", "findings"] : [kind];
      notice.href = location.href;
      const upToDate = keys.every(key => versions[key] <= displayed[key]);
      if (notice.hidden === upToDate) return;
      if (upToDate && document.activeElement === notice) {
        if (!collection.hasAttribute("tabindex")) collection.tabIndex = -1;
        collection.focus({preventScroll: true});
      }
      notice.hidden = upToDate;
      noticeStatus.textContent = upToDate ? "" : "Updated results are available.";
      if (!upToDate && collection.hasAttribute("data-collection-empty")) {
        document.dispatchEvent(new Event("pandect:fill-empty-collection"));
      }
    }
    document.addEventListener("pandect:collection-refreshed", event => {
      if (event.detail?.versions) {
        // The collection response can be newer than the most recent heartbeat.
        displayed = event.detail.versions;
        showCollectionChange();
      }
    }, listeners);

    function announce(text, quiet = false) {
      message.classList.toggle("visually-hidden", quiet);
      if (message.textContent !== text) message.textContent = text;
    }
    function hideRetry() {
      if (document.activeElement === retry) return;
      if (controls) retry.hidden = true;
      else feedback.hidden = true;
    }
    function showProgress(outcome) {
      if (!controls) return;
      if (outcome) announce(outcome, true);
      else if (waiting.size) announce("Updates are waiting while you use this section.");
      else if (localWork()) announce("Progress updates automatically.");
      else announce(changedSaved.size ? "Updated results are available." : "", true);
    }
    function schedule() {
      clearTimeout(timer);
      if (!stopped && !document.hidden) {
        const disconnected = !source || source.readyState !== EventSource.OPEN;
        if (paused()) {
          // A visibility change can arrive during the last failed request.
          if (snapshotDue) timer = setTimeout(refresh, 0);
          // A paused graph still needs access checks when the stream is down.
          else if (graph && disconnected) timer = setTimeout(forceRefresh, 30000);
          return;
        }
        const pending = localWork();
        const delay = pending && chatId ? 1000 : (caseBusy || pending ? 5000 : 30000);
        const polling = forceNext || snapshotDue || failures || disconnected;
        const next = polling ? (forceNext ? 0 : snapshotDue && !failures ? 100 : delay * 2 ** failures) : Infinity;
        const untilDeadline = failures ? Infinity : Math.max(0, deadline - performance.now());
        const wait = Math.min(next, untilDeadline);
        if (Number.isFinite(wait)) timer = setTimeout(refresh, wait);
      }
    }
    function checkAccess(response) {
      if (stopped || window.PandectPrivateSession.clearIfAccessDenied(response)) return false;
      if (!response.ok) throw Error("Update unavailable");
      return window.PandectPrivateSession.matches(response.headers.get("X-Pandect-Session"));
    }
    function updateBadge(snapshot) {
      const parts = [];
      if (snapshot.queued) parts.push(snapshot.queued + " queued");
      if (snapshot.running) parts.push(snapshot.running + " running");
      badge.textContent = parts.join(" · ") || (snapshot.active ? "Active" : "");
      badge.hidden = !snapshot.active;
    }
    const disclosureKey = details => details.id || details.querySelector(":scope > summary")?.textContent.trim();
    function savedRowsChanged(region, fresh) {
      // Compare the displayed rows and their destinations. Open disclosures,
      // unsent field values and freshly masked CSRF tokens belong to the reader.
      if (region.textContent !== fresh.textContent) return true;
      if (region.querySelector("[data-live-key]")?.dataset.liveKey !==
          fresh.querySelector("[data-live-key]")?.dataset.liveKey) return true;
      const links = region.querySelectorAll("a[href]");
      const next = fresh.querySelectorAll("a[href]");
      return links.length !== next.length || [...links].some((link, index) =>
        link.getAttribute("href") !== next[index].getAttribute("href"));
    }
    function applyWaiting() {
      let outcome;
      for (const [region, fresh] of waiting) {
        if (!region.isConnected) { waiting.delete(region); continue; }
        if (region.querySelector("form[data-live-dirty]")) continue;
        const active = document.activeElement;
        if (region.dataset.liveGroup && active?.closest("[data-live-group]")?.dataset.liveGroup === region.dataset.liveGroup) continue;
        let nextFocus;
        if (region.contains(active)) {
          const disclosure = active.closest("details[data-live-keep-focus]");
          if (!disclosure) continue;
          const next = fresh.querySelector(`#${CSS.escape(disclosure.id)}`);
          const focusAttribute = active.hasAttribute("data-live-focus-key") ? "data-live-focus-key" : "href";
          nextFocus = next ? [...next.querySelectorAll("a[href]")].find(link =>
            link.getAttribute(focusAttribute) === active.getAttribute(focusAttribute)) || next.querySelector(":scope > summary") : region;
        }
        const disclosures = new Map([...region.querySelectorAll("details")].map(item => [disclosureKey(item), item.open]));
        for (const item of fresh.querySelectorAll("details")) {
          const key = disclosureKey(item);
          if (disclosures.has(key)) item.open = disclosures.get(key);
        }
        fresh.querySelectorAll('[role="status"]').forEach(item => item.setAttribute("aria-live", "off"));
        if (region.dataset.livePoll === "true" && fresh.dataset.liveOutcome) {
          outcome = fresh.dataset.liveOutcome;
        }
        region.replaceChildren(...fresh.childNodes);
        nextFocus?.focus({preventScroll: true});
        if (fresh.hasAttribute("data-live-poll")) region.dataset.livePoll = fresh.dataset.livePoll;
        if (fresh.hasAttribute("data-live-saved")) {
          region.dataset.liveSaved = fresh.dataset.liveSaved;
          changedSaved.delete(region.id);
        }
        waiting.delete(region);
      }
      if (savedControls) {
        savedControls.querySelector("a").href = location.href;
        if (!changedSaved.size && savedControls.contains(document.activeElement)) {
          const results = savedControls.nextElementSibling;
          results.tabIndex = -1;
          results.focus({preventScroll: true});
        }
        savedControls.hidden = !changedSaved.size;
      }
      showProgress(outcome);
    }
    async function refresh() {
      clearTimeout(timer);
      if (controller || document.hidden || stopped) return;
      const accessOnly = paused();
      if (accessOnly && !snapshotDue) return;
      const forced = forceNext || deadline <= performance.now();
      const loadSaved = !accessOnly && refreshSaved;
      if (loadSaved) refreshSaved = false;
      forceNext = false;
      snapshotDue = false;
      controller = new AbortController();
      const timeout = setTimeout(() => controller?.abort(), 15000);
      const options = {credentials: "same-origin", cache: "no-store", redirect: "manual", referrerPolicy: "no-referrer", signal: controller.signal};
      try {
        const statusUrl = new URL(activity.dataset.caseActivityUrl, location.href);
        const pendingChat = !accessOnly && chatId && localWork();
        if (pendingChat) statusUrl.searchParams.set("chat", chatId);
        const response = await fetch(statusUrl, {...options, headers: {Accept: "application/json"}});
        if (!checkAccess(response)) return;
        const snapshot = await response.json();
        if (stopped || !window.PandectPrivateSession.checkRole(snapshot.role)) return;
        if (source?.readyState === window.EventSource?.CLOSED && nextStreamAttempt && Date.now() >= nextStreamAttempt) {
          openStream(activity);
        }
        if (accessOnly) return;
        const changed = !versions || versions.work !== snapshot.versions.work ||
          (watchesTripWork && versions.evidence !== snapshot.versions.evidence) ||
          (versions.findings !== snapshot.versions.findings &&
            document.querySelector("#evidence-saved-findings, [data-live-watch-estimates]"));
        caseBusy = snapshot.active;
        updateBadge(snapshot);
        // Use the page URL including current filters and pagination.
        const currentChat = pendingChat ? JSON.stringify([
          snapshot.chat_progress, snapshot.chat_activity, snapshot.versions.evidence, snapshot.versions.findings,
        ]) : undefined;
        const progressChanged = pendingChat ? chatProgress !== currentChat : changed && (discoversWork || localWork());
        const needsFragment = (controls || discoversWork) && (forced || loadSaved || fragmentDue || progressChanged);
        if (needsFragment) {
          fragmentDue = true;
          const requestedUrl = location.href;
          const fragment = await window.PandectPrivateSession.fetchHTML(requestedUrl, {
            signal: controller.signal, headers: {"X-Pandect-Live": "1"},
          });
          if (!fragment || stopped) return;
          if (fragment.headers.get("X-Pandect-Live") !== "1") throw Error("Update unavailable");
          const next = fragment.page;
          if (requestedUrl !== location.href) {
            forceNext = true;
            if (loadSaved) refreshSaved = true;
            return;
          }
          deadline = refreshDeadline(next);
          for (const region of regions()) {
            const fresh = next.getElementById(region.id);
            if (!fresh?.hasAttribute("data-live-region")) throw Error("Missing section");
            if (region.hasAttribute("data-live-saved")) {
              if (!savedRowsChanged(region, fresh)) {
                changedSaved.delete(region.id);
                waiting.delete(region);
                continue;
              }
              if (region.dataset.liveSaved === "true") {
                changedSaved.add(region.id);
                if (!loadSaved) {
                  waiting.delete(region);
                  continue;
                }
              }
            }
            waiting.set(region, fresh);
          }
          applyWaiting();
          fragmentDue = false;
        }
        if (graph && !snapshotDue && !document.hidden) {
          await graph.refresh(snapshot.versions, controller.signal);
        }
        chatProgress = currentChat;
        versions = snapshot.versions;
        displayed ??= versions;
        showCollectionChange();
        if (!needsFragment && failures) showProgress();
        failures = 0;
        hideRetry();
      } catch {
        if (stopped || accessOnly || (graph && (snapshotDue || document.hidden))) return;
        if (loadSaved) refreshSaved = true;
        failures++;
        if (paused()) {
          if (!graph) closeStream();
          retry.hidden = false;
          if (controls) {
            retry.textContent = "Retry updates";
            retry.href = location.href;
          }
        }
        if (controls || paused()) feedback.hidden = false;
        announce(paused() ? "Automatic updates paused." :
          "Could not update progress. Retrying shortly.");
      } finally {
        clearTimeout(timeout);
        controller = null;
        schedule();
      }
    }
    function requestSnapshot() {
      snapshotDue = true;
      // Do not let a slow graph render hold up the next access check.
      if (graph?.loading) controller?.abort();
    }
    function forceRefresh() {
      if (stopped) return;
      // A missing page still needs an access check while progress is paused.
      requestSnapshot();
      forceNext = !paused();
      refresh();
    }
    savedControls?.addEventListener("click", event => {
      if (stopped || paused() || !event.target.closest("[data-live-refresh-saved]") || !window.PandectPage.isPlainClick(event)) return;
      event.preventDefault();
      refreshSaved = true;
      forceRefresh();
    }, listeners);
    function markEdited(event) {
      const form = event.target.closest("[data-live-region] form");
      if (form) form.dataset.liveDirty = "true";
    }
    document.addEventListener("input", markEdited, listeners);
    document.addEventListener("change", markEdited, listeners);
    document.addEventListener("pandect:access-lost", closeStream, listeners);
    document.addEventListener("focusout", () => {
      if (waiting.size) setTimeout(() => { if (waiting.size && !stopped && !paused()) applyWaiting(); }, 0);
    }, listeners);
    function retryUpdates() {
      failures = 0;
      openStream(activity);
      forceRefresh();
    }
    retry.addEventListener("click", event => {
      if (controls && !window.PandectPage.isPlainClick(event)) return;
      event.preventDefault();
      retryUpdates();
    }, listeners);
    retry.addEventListener("blur", () => { if (!failures) hideRetry(); }, listeners);
    document.addEventListener("visibilitychange", () => {
      clearTimeout(timer);
      if (document.hidden) {
        closeStream();
        if (graph?.loading) controller?.abort();
      } else if (!stopped) {
        if (!paused() || graph) openStream(activity);
        // An in-flight snapshot can predate the return to this tab.
        requestSnapshot();
        refresh();
      }
    }, listeners);
    document.addEventListener("pandect:refresh", forceRefresh, listeners);
    window.addEventListener("pagehide", () => {
      stopped = true;
      closeStream();
      clearTimeout(timer);
      controller?.abort();
    }, listeners);
    if (controls && localWork()) announce("Progress updates automatically.");
    hideRetry();
    refresh();
    return {
      invalidate() {
        if (snapshotDue || stopped || (paused() && !graph)) return;
        requestSnapshot();
        if (!controller) schedule();
      },
      fallback() {
        if (!controller) schedule();
      },
      destroy() {
        stopped = true;
        clearTimeout(timer);
        controller?.abort();
        waiting.clear();
        notice?.remove();
        noticeStatus?.remove();
      },
    };
  }
  window.PandectPage(signal => {
    const activity = document.querySelector("[data-case-activity-url]");
    if (activity) {
      page = mountPage(activity, signal);
      signal.addEventListener("abort", () => {
        page.destroy();
        page = null;
      }, {once: true});
      openStream(activity);
    } else {
      closeStream();
    }
  });
})();
