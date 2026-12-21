window.PandectPage((signal) => {
  "use strict";
  const opener = document.querySelector("[data-compare-open]");
  if (!opener) return;
  const desktop = matchMedia("(min-width:72rem) and (min-height:36rem)");
  const dialog = document.querySelector("[data-compare-picker]");
  const view = document.querySelector("[data-compare-view]");
  const transcript = document.querySelector("[data-conversation-workspace] [data-conversation-scroll]");
  const leftEndpoint = new URL(opener.dataset.paneUrl, location.href);
  const listUrl = new URL(opener.dataset.listUrl, location.href);
  const params = new URL(location.href).searchParams;
  const uuid = /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i;
  const rows = root => [...root.querySelectorAll("[data-message-key]")];
  let originalAnchor;

  function readingRow(container, top, bottom) {
    let partial = null;
    for (const row of rows(container)) {
      const box = row.getBoundingClientRect();
      if (box.bottom <= top + 1) continue;
      if (box.top >= bottom - 1) break;
      if (box.top >= top - 1 && box.bottom <= bottom + 1) return row;
      partial ||= row;
    }
    return partial;
  }

  function singleUrl(anchor) {
    const url = new URL(location.pathname, location.origin);
    for (const key of ["list_page", "q", "match", "weak"]) {
      if (params.has(key)) url.searchParams.set(key, params.get(key));
    }
    if (opener.dataset.sourceReturn) url.searchParams.set("source_return", opener.dataset.sourceReturn);
    if (anchor) {
      url.searchParams.set("focus", anchor);
      url.hash = "message-" + anchor;
    }
    return url;
  }

  async function fetchDocument(url, requestSignal) {
    const result = await window.PandectPrivateSession.fetchHTML(url, {
      signal: AbortSignal.any([signal, requestSignal, AbortSignal.timeout(15000)]),
    });
    if (!result) throw Error("Access changed");
    return result.page;
  }

  let listRequest;
  const options = dialog.querySelector("[data-compare-options]");
  const pickerStatus = dialog.querySelector("[data-compare-picker-status]");
  async function loadOptions(url, refocus = false) {
    listRequest?.abort();
    const request = listRequest = new AbortController();
    pickerStatus.textContent = "Loading conversations…";
    try {
      const page = await fetchDocument(url, request.signal);
      if (request.signal.aborted || signal.aborted || !dialog.open) return;
      const choices = [];
      for (const link of page.querySelectorAll("[data-conversation-items] a.collection-row")) {
        const href = new URL(link.getAttribute("href"), url);
        if (href.pathname === location.pathname) continue;
        const pair = href.pathname.split("/").filter(Boolean).slice(-2);
        const target = singleUrl(originalAnchor);
        target.searchParams.set("compare", pair.join(","));
        target.hash = "";
        link.href = target;
        link.setAttribute("data-workspace-document", "");
        choices.push(link);
      }
      const nav = document.createElement("div");
      nav.className = "actions";
      for (const link of page.querySelectorAll("[data-conversation-edge] [data-conversation-page]")) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "button button-secondary";
        button.textContent = link.textContent;
        button.addEventListener("click", () => loadOptions(new URL(link.getAttribute("href"), url), true));
        nav.append(button);
      }
      options.replaceChildren(...choices, nav);
      pickerStatus.textContent = choices.length ? "" : "No other conversations on this page.";
      if (refocus) options.querySelector("a, button")?.focus();
    } catch {
      if (signal.aborted || request.signal.aborted) return;
      pickerStatus.textContent = "Could not load the conversations.";
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "button button-secondary";
      retry.textContent = "Retry";
      retry.addEventListener("click", () => loadOptions(url, true));
      options.replaceChildren(retry);
    }
  }
  opener.hidden = !desktop.matches;
  opener.addEventListener("click", () => {
    const header = transcript.querySelector(".conversation-section-header");
    const inset = Math.max(0, Math.min(innerHeight - 1, header?.getBoundingClientRect().bottom || 0));
    originalAnchor = readingRow(transcript, inset, innerHeight)?.dataset.messageKey ||
      transcript.querySelector("[data-selected-message], [data-message-key]")?.dataset.messageKey;
    dialog.showModal();
    loadOptions(listUrl);
  }, {signal});
  dialog.querySelector("[data-compare-cancel]").addEventListener("click", () => dialog.close(), {signal});
  dialog.addEventListener("close", () => listRequest?.abort(), {signal});

  const pair = (params.get("compare") || "").split(",");
  const validPair = pair.length === 2 && pair.every(id => uuid.test(id));
  const otherDetail = validPair ? new URL(pair.sort().join("/") + "/", listUrl) : null;
  if (!view || !otherDetail || otherDetail.pathname === location.pathname || !desktop.matches) {
    desktop.addEventListener("change", () => {
      opener.hidden = !desktop.matches;
      if (!desktop.matches && dialog.open) dialog.close();
    }, {signal});
    return;
  }

  const status = view.querySelector("[data-compare-status]");
  const otherEndpoint = new URL(leftEndpoint.pathname.slice(location.pathname.length), otherDetail);
  const panes = [...view.querySelectorAll("[data-compare-column]")].map((column, index) => ({
    endpoint: index ? otherEndpoint : leftEndpoint,
    scroll: column.querySelector("[data-compare-scroll]"),
    heading: column.querySelector("[data-compare-heading]"),
    error: column.querySelector("[data-compare-error]"),
    retry: column.querySelector("[data-compare-retry]"),
    revision: "", request: null, previousTop: 0, expectedScroll: null, recover: null, changed: false,
  }));
  const [left, right] = panes;
  let driver = left;
  let scrollDirection = 0;
  let frame = 0;
  let lastKey;
  let following;
  const start = params.get("focus") || params.get("message");
  let leftAnchor = start;
  const viewportTop = pane => pane.scroll.getBoundingClientRect().top + pane.scroll.clientTop;
  const pages = pane => [...pane.scroll.querySelectorAll("[data-compare-page]")];

  function currentRow(pane) {
    if (!desktop.matches) return null;
    const top = viewportTop(pane);
    const row = readingRow(pane.scroll, top, top + pane.scroll.clientHeight);
    if (pane === left && row) leftAnchor = row.dataset.messageKey;
    return row;
  }

  function sizeTail(pane) {
    // Even a two-message transcript can drive from its last message.
    const area = pane.scroll;
    const last = rows(area).at(-1);
    area.style.setProperty("--compare-tail", Math.max(0, last ? area.clientHeight - last.offsetHeight : 0) + "px");
  }

  function move(pane, row, inset = 0) {
    if (!row || !desktop.matches) return;
    pane.scroll.scrollTop += row.getBoundingClientRect().top - viewportTop(pane) - inset;
    // A user scroll back can arrive before the browser reports this movement.
    pane.previousTop = pane.expectedScroll = pane.scroll.scrollTop;
    if (pane === left) leftAnchor = row.dataset.messageKey;
  }

  // A pane has at most one outstanding read. Superseded responses never touch its DOM.
  async function read(pane, query, apply, {retry, obsolete} = {}) {
    pane.request?.abort();
    const request = pane.request = new AbortController();
    pane.retry.hidden = true;
    pane.error.hidden = true;
    const url = new URL(pane.endpoint);
    url.search = new URLSearchParams(query);
    if (pane.revision) url.searchParams.set("revision", pane.revision);
    try {
      const doc = await fetchDocument(url, request.signal);
      if (signal.aborted || request.signal.aborted || panes.some(item => item.changed)) return;
      const page = doc.querySelector("[data-compare-page]");
      if (!page?.dataset.revision) throw Error();
      if (pane.revision && pane.revision !== page.dataset.revision) throw Error("revision");
      pane.revision = page.dataset.revision;
      pane.heading.textContent = page.dataset.title;
      apply(page);
    } catch (error) {
      if (signal.aborted || request.signal.aborted) return;
      const changed = error.status === 409 || error.message === "revision";
      if (!changed && obsolete?.()) {
        retry();
        return;
      }
      pane.changed = changed;
      pane.error.hidden = false;
      pane.error.textContent = changed ? "Messages changed. Reopen the comparison." : "Could not load this conversation.";
      pane.retry.textContent = changed ? "Reopen comparison" : "Retry";
      if (changed) {
        const reopen = singleUrl();
        reopen.searchParams.set("compare", pair.join(","));
        pane.recover = () => location.replace(reopen);
      } else pane.recover = retry || (() => read(pane, query, apply));
      pane.retry.hidden = false;
      markTimes();
      status.textContent = "";
    } finally {
      if (pane.request === request) pane.request = null;
    }
  }

  function findRow(root, key) {
    return key ? root.querySelector('[data-message-key="' + CSS.escape(key) + '"]') : null;
  }

  // Date.parse retains milliseconds. Keep the remaining precision for tie decisions.
  function instant(row) {
    const stamp = row.dataset.at;
    const micros = stamp.match(/\.(\d+)/)?.[1].padEnd(6, "0").slice(3, 6);
    return Date.parse(stamp) * 1000 + Number(micros || 0);
  }

  function localMatch(windowPages, anchor) {
    if (!windowPages.length) return null;
    const messages = windowPages.flatMap(rows);
    const firstPage = windowPages[0].dataset.page === "1";
    const finalPage = windowPages.at(-1).dataset.page === windowPages.at(-1).dataset.pages;
    const timed = messages.filter(row => row.dataset.at);
    if (!anchor.dataset.at || (!timed.length && firstPage && finalPage)) {
      if (!anchor.dataset.day) return {kind: "none"};
      if (!firstPage) return null;
      const row = messages.find(row => row.dataset.day === anchor.dataset.day);
      return row ? {kind: "day", row} : finalPage ? {kind: "none"} : null;
    }
    if (!timed.length) return null;
    const time = instant(anchor);
    // An unloaded page could contain a closer row, or an earlier row at the same instant.
    const first = instant(timed[0]), last = instant(timed.at(-1));
    if ((time <= first && !firstPage) || (time > last && !finalPage)) return null;
    let best = timed[0];
    for (const row of timed) {
      if (Math.abs(instant(row) - time) < Math.abs(instant(best) - time)) best = row;
    }
    // The earliest loaded row at this time may have another tied row on the preceding page.
    if (instant(best) === first && !firstPage) return null;
    return {kind: "time", row: best};
  }

  function followPosition() {
    if (!following || following.hold) return;
    const {pane, anchor, row} = following;
    const sourceBox = anchor.getBoundingClientRect();
    let inset = sourceBox.top - viewportTop(driver);
    if (inset < 0) {
      // Only scale progress through long messages. A short message can sit
      // half a pixel above the pane after scrollTop rounding.
      const sourceRange = sourceBox.height - driver.scroll.clientHeight;
      const targetRange = Math.max(0, row.offsetHeight - pane.scroll.clientHeight);
      inset = sourceRange > 0 ? Math.max(-1, inset / sourceRange) * targetRange : 0;
    } else {
      // Keep leading context without letting another entire message precede the match.
      inset = Math.min(inset, Math.max(0, (row.previousElementSibling?.offsetHeight || 0) - 2));
    }
    move(pane, row, inset);
  }

  // A calendar day alone never identifies a pair of comparable timestamps.
  function markTimes(anchor, match) {
    for (const row of view.querySelectorAll("[data-message-key][aria-current]")) {
      row.removeAttribute("aria-current");
    }
    if (anchor && match) {
      anchor.setAttribute("aria-current", "true");
      match.setAttribute("aria-current", "true");
    }
  }

  function showMatch(pane, anchor, row, kind) {
    pane.retry.hidden = true;
    pane.error.hidden = true;
    let label;
    markTimes(anchor, kind === "time" ? row : null);
    if (kind === "time" && row) {
      // A quiet pane may match the same row for many source messages. Keep it steady.
      const hold = following?.row === row && (following.hold || following.anchor !== anchor);
      following = {pane, anchor, row, hold};
      followPosition();
      const diff = instant(row) - instant(anchor);
      const seconds = Math.abs(diff) / 1e6;
      let value = seconds, unit = "second";
      if (seconds >= 86400) { value = seconds / 86400; unit = "day"; }
      else if (seconds >= 3600) { value = seconds / 3600; unit = "hour"; }
      else if (seconds >= 60) { value = seconds / 60; unit = "minute"; }
      const number = Number(value.toFixed(1));
      const gap = seconds < 1 ? "less than a second" : number + " " + unit + (number === 1 ? "" : "s");
      label = pane.heading.textContent + (diff ? " · " + gap + (diff < 0 ? " earlier" : " later") : " · Same time");
    } else if (kind === "day") {
      following = null;
      move(pane, row);
      label = pane.heading.textContent + " · Same day";
    } else {
      following = null;
      label = anchor.dataset.day ? "No messages on that day in the other conversation." : "No recorded date to follow.";
    }
    if (status.textContent !== label) status.textContent = label;
  }

  function showsDay(pane, day) {
    const top = viewportTop(pane), bottom = top + pane.scroll.clientHeight;
    return rows(pane.scroll).some(row => {
      if (row.dataset.day !== day) return false;
      const box = row.getBoundingClientRect();
      return box.bottom > top && box.top < bottom;
    });
  }

  function usePage(pane, page, row) {
    const loaded = row && findRow(pane.scroll, row.dataset.messageKey);
    if (loaded) return loaded;
    if (row || !pages(pane).length) {
      pane.scroll.replaceChildren(page);
      sizeTail(pane);
    }
    return row;
  }

  function synchronize(source) {
    const anchor = currentRow(source);
    if (!anchor || source !== driver || panes.some(pane => pane.changed)) return;
    const key = anchor.dataset.messageKey;
    if (lastKey === key) {
      if (following?.anchor === anchor) followPosition();
      return;
    }
    lastKey = key;
    const other = source === left ? right : left;
    const query = {};
    if (anchor.dataset.at) query.at = anchor.dataset.at;
    if (anchor.dataset.day) {
      query.day = anchor.dataset.day;
      query.recorded = "1";
    }
    if (!query.at && query.day && showsDay(other, query.day)) {
      showMatch(other, anchor, null, "day");
      return;
    }
    const loaded = localMatch(pages(other), anchor);
    if (loaded) {
      const row = loaded.kind === "day" && showsDay(other, query.day) ? null : loaded.row;
      showMatch(other, anchor, row, loaded.kind);
      return;
    }
    markTimes();
    status.textContent = "";
    // Let this lookup finish even if scrolling advances by another row on each frame.
    if (other.request) return;
    if (!query.at && !query.day) query.page = "1";
    const retry = () => {
      lastKey = null;
      schedule(source);
    };
    read(other, query, page => {
      if (driver !== source) return;
      const latest = currentRow(source);
      if (!latest) return;
      let match;
      if (latest.dataset.messageKey === key) {
        match = {kind: page.dataset.match, row: findRow(page, page.dataset.anchor)};
      } else {
        // Prefer already rendered rows. An arriving page can also cover the new reading time.
        const current = localMatch(pages(other), latest);
        match = current || localMatch([page], latest);
        if (!match || (match.kind === "none" && !pages(other).length && page.dataset.page !== "1")) {
          retry();
          return;
        }
      }
      lastKey = latest.dataset.messageKey;
      if (match.kind === "day" && showsDay(other, latest.dataset.day)) {
        showMatch(other, latest, null, "day");
        return;
      }
      showMatch(other, latest, usePage(other, page, match.row), match.kind);
    }, {retry, obsolete: () => currentRow(source)?.dataset.messageKey !== key});
  }

  function schedule(pane) {
    if (driver !== pane || signal.aborted || frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (pane === driver) synchronize(pane);
    });
  }

  // Extend the page window in the user's direction, keeping at most three batches.
  function extend(pane, direction) {
    if (signal.aborted || pane !== driver || !direction || panes.some(item => item.changed)) return;
    scrollDirection = direction;
    if (pane.request || !pane.retry.hidden) return;
    const earlier = direction < 0;
    const area = pane.scroll;
    // Leave three screenfuls for the request during a quick swipe.
    const nearEdge = () => {
      const remaining = earlier ? area.scrollTop : area.scrollHeight - area.scrollTop - area.clientHeight;
      return remaining <= area.clientHeight * 3;
    };
    if (!nearEdge()) return;
    const old = pages(pane);
    if (!old.length) return;
    const edge = earlier ? old[0] : old.at(-1);
    const discard = old.length >= 3 ? (earlier ? old.at(-1) : old[0]) : null;
    const n = Number(edge.dataset.page) + (earlier ? -1 : 1);
    if (n < 1 || n > Number(edge.dataset.pages)) return;
    const obsolete = () => scrollDirection !== direction || !nearEdge();
    const retry = () => {
      pane.retry.hidden = true;
      pane.error.hidden = true;
      // The completed request releases its slot before the next edge is checked.
      queueMicrotask(() => extend(pane, scrollDirection));
    };
    read(pane, {page: n}, page => {
      if (pane !== driver || !edge.isConnected) return;
      if (obsolete()) {
        retry();
        return;
      }
      const anchor = currentRow(pane);
      if (!anchor || discard?.contains(anchor)) return;
      const inset = anchor.getBoundingClientRect().top - viewportTop(pane);
      if (earlier) area.prepend(page);
      else area.append(page);
      if (discard?.contains(document.activeElement)) area.focus({preventScroll: true});
      discard?.remove();
      sizeTail(pane);
      move(pane, anchor, inset);
    }, {retry, obsolete});
  }

  function setDriver(pane) {
    cancelAnimationFrame(frame);
    frame = 0;
    for (const item of panes) {
      item.request?.abort();
      item.request = null;
      if (!item.changed) {
        item.retry.hidden = true;
        item.error.hidden = true;
        item.recover = null;
      }
    }
    driver = pane;
    scrollDirection = 0;
    lastKey = null;
    following = null;
  }

  function takeControl(pane, moved = false) {
    if (driver === pane || !pages(pane).length) return;
    if (!driver) {
      // A shared date jump (including a retry) yields only to actual scrolling.
      if (!moved) return;
      status.textContent = "";
    }
    setDriver(pane);
  }

  view.querySelector("[data-compare-date-form]")?.addEventListener("submit", event => {
    event.preventDefault();
    if (panes.some(pane => pane.changed)) {
      status.textContent = "Reopen the comparison before jumping to a date.";
      return;
    }
    const day = event.currentTarget.elements.day.value;
    if (!day) return;
    setDriver(null);
    markTimes();
    const missing = new Set();
    let received = 0;
    status.textContent = "Opening " + day + "…";
    for (const pane of panes) {
      // A scroll event queued before submission can arrive while the jump is pending.
      pane.previousTop = pane.scroll.scrollTop;
      pane.expectedScroll = null;
      read(pane, {day}, page => {
        const row = findRow(page, page.dataset.anchor);
        move(pane, usePage(pane, page, row));
        if (!row) missing.add(pane.heading.textContent);
        received++;
        if (received === panes.length) {
          driver = left;
          status.textContent = missing.size
            ? "No messages on " + day + " in " + [...missing].join(" or ") + "."
            : "Both conversations are showing " + day + ".";
        }
      });
    }
  }, {signal});

  for (const pane of panes) {
    pane.retry.addEventListener("click", () => pane.recover?.(), {signal});
    pane.scroll.addEventListener("wheel", event => {
      takeControl(pane);
      extend(pane, Math.sign(event.deltaY));
    }, {signal, passive: true});
    pane.scroll.addEventListener("pointerdown", () => takeControl(pane), {signal, passive: true});
    pane.scroll.addEventListener("keydown", event => {
      const up = ["ArrowUp", "PageUp", "Home"].includes(event.key);
      const down = ["ArrowDown", "PageDown", "End", " "].includes(event.key);
      if (up || down) {
        takeControl(pane);
        extend(pane, up || (event.key === " " && event.shiftKey) ? -1 : 1);
      }
    }, {signal});
    pane.scroll.addEventListener("scroll", () => {
      const position = pane.scroll.scrollTop;
      const direction = Math.sign(position - pane.previousTop);
      pane.previousTop = position;
      if (!direction || (pane.expectedScroll !== null && Math.abs(position - pane.expectedScroll) < 1)) return;
      pane.expectedScroll = null;
      takeControl(pane, true);
      schedule(pane);
      extend(pane, direction);
    }, {signal, passive: true});
  }

  window.addEventListener("resize", () => {
    if (desktop.matches) panes.forEach(sizeTail);
  }, {signal});
  function end(replace = false) {
    const url = singleUrl(currentRow(left)?.dataset.messageKey || leftAnchor);
    if (replace) location.replace(url);
    else location.assign(url);
  }
  // Back from an original or from the single reader should reopen the time just visited.
  view.addEventListener("click", event => {
    if (!event.target.closest("a[href], [data-compare-end]") || !window.PandectPage.isPlainClick(event)) return;
    const key = currentRow(left)?.dataset.messageKey;
    if (!key) return;
    const url = new URL(location.href);
    url.searchParams.set("focus", key);
    window.PandectWorkspace?.replaceLocal(url, {});
  }, {signal, capture: true});
  view.querySelector("[data-compare-end]").addEventListener("click", event => {
    event.preventDefault();
    end();
  }, {signal});
  desktop.addEventListener("change", () => { if (!desktop.matches) end(true); }, {signal});
  signal.addEventListener("abort", () => {
    cancelAnimationFrame(frame);
    document.body.classList.remove("is-comparing");
  }, {once: true});

  document.body.classList.add("is-comparing");
  view.hidden = false;
  window.scrollTo(0, 0);
  read(left, start ? {focus: start} : {page: params.get("page") || "1"}, page => {
    left.scroll.replaceChildren(page);
    sizeTail(left);
    move(left, findRow(left.scroll, page.dataset.anchor));
    synchronize(left);
  });
});
