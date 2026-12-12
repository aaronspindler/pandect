window.PandectPage(signal => {
  "use strict";
  const form = document.querySelector("#analysis-selection");
  const workspace = window.PandectWorkspace;
  if (!form || !workspace) return;
  const driver = document.querySelector("[data-workspace-status]");
  const loading = document.querySelector("[data-workspace-loading]");

  async function browseAnalysisSources(picker, submitter, url) {
    const start = form.querySelector("#analysis-source-start");
    const wasDisabled = start.disabled;
    const isCurrent = workspace.beginLocal();
    const values = new FormData(form, submitter);
    let browsing = true;
    let applied = false;
    function finish() {
      if (!browsing) return;
      browsing = false;
      picker.removeEventListener("input", cancelOnEdit);
      picker.removeAttribute("aria-busy");
      start.disabled = wasDisabled;
      if (isCurrent()) loading.textContent = "";
    }
    function cancelOnEdit() {
      finish();
      if (!isCurrent()) return;
      workspace.beginLocal();
      loading.textContent = "Source choices stayed on this page. Search or choose a page again.";
    }
    picker.addEventListener("input", cancelOnEdit);
    picker.setAttribute("aria-busy", "true");
    start.disabled = true;
    loading.textContent = "Updating sources…";
    try {
      await htmx.ajax("POST", url.pathname + url.search, {
        source: driver, target: picker, values,
        headers: {"X-Pandect-Analysis-Browse": "1"},
        handler: (_, {xhr}) => {
          if (!isCurrent() || !picker.isConnected) return;
          const session = window.PandectPrivateSession;
          if ([401, 403, 404].includes(xhr.status)) {
            session.clearPrivatePage();
            return;
          }
          if (xhr.status !== 200 || !session.matches(xhr.getResponseHeader("X-Pandect-Session")) ||
              new URL(xhr.responseURL).pathname !== url.pathname) return;
          const page = new DOMParser().parseFromString(xhr.responseText, "text/html");
          const update = page.querySelector("[data-analysis-source-update]");
          if (!update || !session.checkRole(update.dataset.caseRole)) return;
          const fresh = update.querySelector("#analysis-source-browser");
          const actions = form.querySelector("#analysis-source-submit");
          const freshActions = update.querySelector("#analysis-source-submit");
          if (!fresh || !actions || !freshActions) return;
          const focus = actions.contains(document.activeElement) ? document.activeElement.id : "";
          const focusPicker = picker.contains(document.activeElement);
          const search = ["search", "clear"].includes(submitter.value);
          for (const [element, replacement] of [[actions, freshActions], [picker, fresh]]) {
            htmx.swap(element, replacement.outerHTML, {swapStyle: "outerHTML", swapDelay: 0, settleDelay: 0});
          }
          if (focus) document.getElementById(focus)?.focus({preventScroll: true});
          else if (focusPicker) {
            const query = search && document.getElementById("analysis-query");
            (query || document.getElementById("analysis-source-heading"))?.focus();
          }
          driver.textContent = fresh.querySelector("#analysis-source-guidance")?.textContent.trim() ||
            fresh.querySelector(".empty-state p")?.textContent.trim() || "Source choices updated.";
          applied = true;
        },
      });
    } catch { /* Leave the draft in place after timeouts and network errors. */ }
    finally { finish(); }
    if (!applied && isCurrent() && form.isConnected) {
      loading.textContent = "Could not update sources. Your selection is still here. Try again.";
    }
  }
  form.addEventListener("submit", event => {
    if (event.defaultPrevented) return;
    const picker = form.querySelector("#analysis-source-browser");
    if (!picker) return;
    if (picker.hasAttribute("aria-busy")) {
      event.preventDefault();
      return;
    }
    const submitter = event.submitter;
    if (submitter?.matches('button[name="browse_sources"], button[name="remove_source"]')) {
      const url = new URL(form.action || location.href);
      if (workspace.canNavigate(url)) {
        event.preventDefault();
        void browseAnalysisSources(picker, submitter, url);
      }
    }
  }, {capture: true, signal});
});
