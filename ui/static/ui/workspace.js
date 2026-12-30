(() => {
  "use strict";
  const caseId = document.body.dataset.workspaceCase;
  const driver = document.querySelector("[data-workspace-status]");
  if (!caseId || !driver || !window.htmx) return;
  const root = document.body.dataset.workspaceRoot;
  const navLinks = ["[data-workspace-link]", ".app-rail-links a", ".case-shortcuts a", ".case-context",
    ".case-tools-latest a", ".collection-row", ".evidence-row", ".evidence-match-link", ".analysis-finding-link",
    ".image-gallery-link", ".back-link", ".breadcrumb a", ".case-search-option", "[data-collection-kind] .record-link", ".pagination a", "[data-collection-pagination] a"].join(",");
  const currentUrl = () => new URL(location.href);
  const accountLink = document.querySelector(".app-rail-account");
  const processingPath = document.querySelector("#rail-processing")?.pathname;
  const loading = document.querySelector("[data-workspace-loading]");

  function syncAccountReturn() {
    if (!accountLink?.hasAttribute("data-return-filters")) return;
    const accountFilters = new Set(accountLink.dataset.returnFilters.split(" "));
    const selectors = JSON.parse(accountLink.dataset.readerSelectors || "{}");
    const current = currentUrl();
    const query = new URLSearchParams([...current.searchParams].filter(
      ([name, value]) => value.length <= 500 && (accountFilters.has(name) ||
        (Object.hasOwn(selectors, name) && new RegExp("^(?:" + selectors[name] + ")$").test(value)))
    ));
    const search = document.getElementById("case-search");
    if (query.size && search && current.pathname === new URL(search.action).pathname) {
      query.set("local_only", "1");
    }
    const anchor = /^#[a-zA-Z0-9_-]{1,100}$/.test(current.hash) ? current.hash : "";
    const destination = current.pathname + (query.size ? "?" + query : "") + anchor;
    const accountUrl = new URL(accountLink.href);
    accountUrl.searchParams.set("return_to", destination);
    accountLink.href = accountUrl.href;
  }
  window.addEventListener("hashchange", syncAccountReturn);
  syncAccountReturn();
  let revision = 0;
  let loadingTimer;
  let accessLost = false;
  let restoringHistory = false;
  let renderedUrl = location.href;
  let renderedIndex = history.state?.workspaceIndex || 0;
  const needsDocument = doc => doc.querySelector("[data-workspace-document]:not(a), [data-bulk-upload]");
  const canNavigate = url => !accessLost && !needsDocument(document) &&
    url.origin === location.origin && url.pathname.startsWith(root);
  const mayLeave = reason => document.dispatchEvent(new CustomEvent("pandect:check-navigation", {cancelable: true, detail: {reason}}));
  function coordinates(focus = document.activeElement) {
    return {
      scroll: window.scrollY,
      list: document.querySelector(".evidence-records")?.scrollTop,
      reader: document.getElementById("evidence-reader")?.scrollTop,
      focus: focus?.id || "",
    };
  }
  function remember(focus) {
    history.replaceState({...history.state, workspace: coordinates(focus), workspaceIndex: renderedIndex}, "");
  }
  function useUrl(url, restore) {
    if (!restore && location.href !== url.href) {
      history.pushState({workspace: {}, workspaceIndex: renderedIndex + 1}, "", url);
    }
    renderedIndex = history.state?.workspaceIndex || 0;
    renderedUrl = location.href;
    syncAccountReturn();
  }
  function finishVisit() {
    restoringHistory = false;
    clearTimeout(loadingTimer);
    loading.textContent = "";
    driver.removeAttribute("aria-busy");
  }
  function cancelVisit() {
    revision++;
    htmx.trigger(driver, "htmx:abort");
    finishVisit();
  }
  function beginLocal() {
    cancelVisit();
    const sequence = revision;
    return () => sequence === revision;
  }
  function pushLocal(url, focus) {
    cancelVisit();
    remember(focus);
    useUrl(new URL(url, location.href));
  }
  function replaceLocal(url, state) {
    // Back has already changed the URL while the outgoing page can still scroll.
    if (restoringHistory) return false;
    history.replaceState({...history.state, ...state}, "", url);
    useUrl(currentUrl(), true);
    return true;
  }
  function headingFocus(scope, preventScroll = true) {
    const target = scope.querySelector("[data-error-summary]") ||
      scope.querySelector("h1") || scope.querySelector("h2, h3, summary") || scope;
    if (!target.hasAttribute("tabindex")) target.tabIndex = -1;
    target.focus({preventScroll});
  }
  function swap(element, fresh) {
    htmx.swap(element, fresh.outerHTML, {swapStyle: "outerHTML", swapDelay: 0, settleDelay: 0});
  }
  function stylesheetLinks(doc) {
    return [...doc.head.querySelectorAll('link[rel="stylesheet"]')];
  }
  // The browser enforces a document's original CSP for its whole lifetime.
  // Maps, uploads, and specialist controllers explicitly request document visits.
  function acceptPage(page) {
    return page.body.dataset.workspaceCase === caseId && !needsDocument(page) &&
      page.getElementById("main-content") &&
      page.getElementById("case-search")?.elements.local_only.type ===
        document.getElementById("case-search")?.elements.local_only.type;
  }
  function applyPage(page, url, {restore, preserve, keepList}) {
    const oldMain = document.getElementById("main-content");
    const oldRail = document.querySelector(".app-navigation");
    const freshRail = page.querySelector(".app-navigation");
    if (!freshRail) return false;
    const point = preserve || keepList ? coordinates() : restore || {};
    document.dispatchEvent(new Event("pandect:before-navigate"));
    const wanted = stylesheetLinks(page);
    const existing = stylesheetLinks(document);
    for (const link of wanted) {
      if (!existing.some(item => item.href === link.href)) document.head.append(link.cloneNode(true));
    }
    for (const link of existing) {
      if (!wanted.some(item => item.href === link.href)) link.remove();
    }
    document.title = page.title;
    document.body.className = page.body.className;
    // Keep the rail in the document and synchronize its role and current link.
    for (const link of oldRail.querySelectorAll("a")) {
      const incoming = link === accountLink
        ? freshRail.querySelector(".app-rail-account")
        : [...freshRail.querySelectorAll("a")].find(candidate => candidate.href === link.href);
      if (!incoming) continue;
      if (link === accountLink && incoming.hasAttribute("data-return-filters")) {
        link.dataset.returnFilters = incoming.dataset.returnFilters;
        link.dataset.readerSelectors = incoming.dataset.readerSelectors || "{}";
      }
      if (incoming.hasAttribute("aria-current")) link.setAttribute("aria-current", incoming.getAttribute("aria-current"));
      else link.removeAttribute("aria-current");
      if (incoming.dataset.tooltip) link.dataset.tooltip = incoming.dataset.tooltip;
    }
    useUrl(url, restore);
    swap(oldMain, page.getElementById("main-content"));
    const search = document.getElementById("case-search");
    const incoming = page.getElementById("case-search");
    if (search && incoming) {
      // The query field survives soft visits. Its validation belongs to the new page.
      for (const name of ["aria-invalid", "aria-describedby"]) {
        const value = incoming.elements.q.getAttribute(name);
        if (value) search.elements.q.setAttribute(name, value);
        else search.elements.q.removeAttribute(name);
      }
      if (new URL(search.action).pathname === url.pathname) {
        search.elements.q.value = incoming.elements.q.value;
        search.elements.local_only.checked = incoming.elements.local_only.checked;
      }
    }
    const versions = page.getElementById("case-activity-versions");
    if (versions) document.querySelector(".case-header").prepend(versions);
    document.dispatchEvent(new Event("pandect:navigated"));
    const main = document.getElementById("main-content");
    const restorePanes = () => {
      const list = main.querySelector(".evidence-records");
      const reader = main.querySelector("#evidence-reader");
      if (list && point.list !== undefined) list.scrollTop = point.list;
      if (reader && !keepList && point.reader !== undefined) reader.scrollTop = point.reader;
    };
    const styles = document.querySelector("[data-evidence-styles]");
    if (styles && !styles.sheet) styles.addEventListener("load", restorePanes, {once: true});
    else restorePanes();
    const anchor = url.hash && !restore && !preserve ? document.getElementById(url.hash.slice(1)) : null;
    const focus = restore?.focus ? document.getElementById(restore.focus) : null;
    if (focus?.closest(".rail-menu:not([open])")) focus.closest(".rail-menu").querySelector("summary").focus({preventScroll: true});
    else if (focus) focus.focus({preventScroll: true});
    else if (anchor && anchor.matches('[data-workspace-anchor-focus], mark[tabindex="-1"]')) anchor.focus({preventScroll: true});
    else if (!preserve) headingFocus(main);
    if (anchor) anchor.scrollIntoView();
    else window.scrollTo(0, point.scroll || 0);
    const callPager = anchor?.closest("[data-call-attachments]")?.querySelector(".pagination span");
    driver.textContent = callPager?.textContent || document.title;
    if (keepList) remember();
    return true;
  }
  function sectionFor(link) {
    if (link.hasAttribute("data-workspace-filter-reset")) return link.closest("[data-workspace-form-region]");
    if (!link.closest(".pagination")) return null;
    // Graph pages must replace the selection and its activity baseline together.
    if (link.closest(".graph-workspace")) return null;
    // A profile page change also updates signed return links in its other sections.
    if (link.closest(".record-profile, [data-timeline], [data-conversation-scroll]")) return null;
    // Within Processing, individual open history sections page independently.
    return link.closest("[data-workspace-region], [data-live-region][id]") ||
      link.closest("section[id], details[id], section[aria-labelledby]");
  }
  async function visit(url, {region, restore, preserve = false, keepList = false} = {}) {
    cancelVisit();
    restoringHistory = Boolean(restore);
    const sequence = revision;
    const superseded = () => sequence !== revision || (restore && location.href !== url.href);
    let applied = false;
    const live = region?.closest("[data-live-region]");
    driver.setAttribute("aria-busy", "true");
    if (!preserve) {
      loadingTimer = setTimeout(() => {
        loading.textContent = region ? "Loading results…" : "Loading page…";
      }, 200);
    }
    try {
      await htmx.ajax("GET", url.pathname + url.search, {
        source: driver, target: region || "#main-content",
        headers: live ? {"X-Pandect-Live": "1"} : restore || preserve ? {"X-Pandect-Restore": "1"} : {},
        handler: (_, {xhr}) => {
          if (superseded() || document.querySelector("dialog[open]")) return;
          if (xhr.status !== 200 || new URL(xhr.responseURL).pathname !== url.pathname) return;
          if (!window.PandectPrivateSession.matches(xhr.getResponseHeader("X-Pandect-Session"))) return;
          const page = new DOMParser().parseFromString(xhr.responseText, "text/html");
          const role = page.querySelector("script[data-case-role]")?.dataset.caseRole;
          if (role && !window.PandectPrivateSession.checkRole(role)) return;
          if (region) {
            const selector = region.id ? `#${CSS.escape(region.id)}` :
              `section[aria-labelledby="${CSS.escape(region.getAttribute("aria-labelledby"))}"]`;
            const fresh = page.querySelector(selector);
            if (!region.isConnected || !fresh) return;
            if (live ? xhr.getResponseHeader("X-Pandect-Live") !== "1" : !acceptPage(page)) return;
            useUrl(url, restore);
            swap(region, fresh);
            const next = document.querySelector(selector);
            // Other pagination links carry the complete query for their own page.
            for (const pager of page.querySelectorAll("nav.pagination[aria-label]")) {
              const existing = document.querySelector(`nav.pagination[aria-label="${CSS.escape(pager.getAttribute("aria-label"))}"]`);
              if (existing && !next.contains(existing)) existing.replaceChildren(...pager.childNodes);
            }
            headingFocus(next, false);
            driver.textContent = next.querySelector(".pagination span")?.textContent || "Page updated.";
            applied = true;
          } else if (acceptPage(page)) {
            applied = applyPage(page, url, {restore, preserve, keepList});
          }
        },
      });
    } catch { /* A regular visit still provides navigation and error recovery. */ }
    if (sequence === revision) finishVisit();
    return applied || sequence !== revision || Boolean(document.querySelector("dialog[open]"));
  }
  document.addEventListener("click", event => {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || !window.PandectPage.isPlainClick(event) ||
        link.target || link.hasAttribute("download") || link.hasAttribute("data-quick-form") || !link.matches(navLinks)) return;
    const url = new URL(link.href);
    if (!canNavigate(url)) return;
    if (link.hasAttribute("data-workspace-document") || (url.pathname === processingPath && url.pathname !== location.pathname)) {
      cancelVisit();
      return;
    }
    if (url.pathname === location.pathname && url.search === location.search && url.hash) return;
    if (link.closest("[data-collection-kind], [data-collection-pagination]") && link.closest(".pagination, [data-collection-pagination]")) return;
    event.preventDefault();
    if (!mayLeave("visit")) return;
    remember(link);
    // Call pagination also changes Info and reader return links outside the recordings section.
    const callPagination = Boolean(link.closest("[data-call-attachments] .pagination"));
    const region = !callPagination && url.pathname === location.pathname ? sectionFor(link) : null;
    visit(url, {region, keepList: callPagination}).then(ok => { if (!ok) location.assign(url); });
  });
  document.addEventListener("submit", event => {
    const form = event.target;
    if (event.defaultPrevented || !form.matches("#case-search, form[data-collection-form], form[data-workspace-form]") || form.method !== "get") return;
    const url = new URL(form.action || location.href);
    if (!canNavigate(url)) return;
    event.preventDefault();
    if (!mayLeave("visit")) return;
    url.search = new URLSearchParams(new FormData(form)).toString();
    remember();
    const region = form.closest("[data-workspace-form-region]");
    visit(url, {region}).then(ok => { if (!ok) location.assign(url); });
  });
  window.addEventListener("popstate", () => {
    // Forward can return to the rendered page while Back is still loading.
    cancelVisit();
    if (needsDocument(document) || !history.state?.workspace || renderedUrl === location.href) return;
    if (accessLost) { location.reload(); return; }
    const previous = new URL(renderedUrl);
    if (!mayLeave("history")) {
      const delta = renderedIndex - history.state.workspaceIndex;
      if (delta) history.go(delta);
      return;
    }
    if (previous.pathname === location.pathname) {
      if (!document.dispatchEvent(new Event("pandect:restore-local", {cancelable: true}))) {
        useUrl(currentUrl(), history.state.workspace);
        return;
      }
      if (previous.search === location.search) return;
    }
    visit(currentUrl(), {restore: history.state.workspace}).then(ok => { if (!ok) location.reload(); });
  });
  document.addEventListener("pandect:access-lost", () => {
    accessLost = true;
    cancelVisit();
  });
  window.addEventListener("pagehide", cancelVisit);
  if (!needsDocument(document)) remember();
  window.PandectWorkspace = {
    beginLocal,
    canNavigate,
    pushLocal,
    replaceLocal,
    refresh: () => accessLost || needsDocument(document) ? Promise.resolve(false) : visit(currentUrl(), {preserve: true}),
  };
})();
