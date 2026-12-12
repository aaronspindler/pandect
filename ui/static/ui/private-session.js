(() => {
  "use strict";
  const {session, sessionUrl, caseRole, requestMethod, casesUrl} = document.currentScript.dataset;
  const root = document.documentElement;
  let check, accessLost = false, restoring = false;

  function clearPrivatePage() {
    if (accessLost) return;
    accessLost = true;
    document.dispatchEvent(new Event("pandect:access-lost", {cancelable: true}));
    document.dispatchEvent(new Event("pandect:before-navigate"));
    for (const media of document.querySelectorAll("audio, video")) media.pause();
    const main = document.createElement("main");
    main.id = "main-content";
    main.className = "main-content";
    const recovery = document.createElement("section");
    recovery.className = "empty-state";
    const heading = document.createElement("h1");
    heading.textContent = "Your session or access changed";
    heading.tabIndex = -1;
    const link = document.createElement("a");
    link.href = casesUrl;
    link.textContent = "All cases";
    link.className = "button button-primary";
    recovery.append(heading, link);
    main.append(recovery);
    document.title = "Session or access changed · Pandect";
    document.body.classList.remove("app-page", "case-page");
    document.body.removeAttribute("data-workspace-case");
    document.body.removeAttribute("data-workspace-root");
    document.body.replaceChildren(main);
    root.style.display = "";
    heading.focus();
  }

  function matches(responseSession) {
    if (accessLost) return false;
    if (responseSession === session) return true;
    clearPrivatePage();
    return false;
  }

  function clearIfAccessDenied(response) {
    const denied = response.type === "opaqueredirect" || [401, 403, 404].includes(response.status);
    if (denied) clearPrivatePage();
    return denied;
  }

  function reload() {
    if (["GET", "HEAD"].includes(requestMethod)) location.reload();
    // A fresh read must not replay the request that produced a private form.
    else location.replace(location.pathname + location.search);
  }

  function checkRole(role) {
    if (role === caseRole) return true;
    clearPrivatePage();
    return false;
  }

  async function verifySession() {
    check?.abort();
    check = new AbortController();
    const signal = AbortSignal.any([check.signal, AbortSignal.timeout(10000)]);
    try {
      const response = await fetch(sessionUrl, {
        cache: "no-store", redirect: "manual", referrerPolicy: "no-referrer",
        headers: {Accept: "application/json"}, signal,
      });
      return !signal.aborted && !clearIfAccessDenied(response) && response.ok &&
        matches(response.headers.get("X-Pandect-Session"));
    } catch {
      return false;
    }
  }

  document.addEventListener("visibilitychange", () => {
    // Case activity responses also check the role, including while progress is paused.
    if (document.hidden || accessLost || restoring || caseRole) return;
    // Keep an active draft through a connection error. A confirmed change clears it.
    void verifySession();
  });

  window.addEventListener("pagehide", event => {
    check?.abort();
    if (event.persisted) {
      restoring = true;
      root.style.display = "none";
    }
  });
  window.addEventListener("pageshow", async event => {
    if (!event.persisted) return;
    if (accessLost) {
      root.style.display = "";
      return;
    }
    document.dispatchEvent(new Event("pandect:before-navigate"));
    // Before reloading a saved search, prove the account is still the same.
    // A fresh document must then recheck access to the individual records.
    if (!caseRole && !await verifySession()) {
      clearPrivatePage();
      return;
    }
    reload();
  });
  window.PandectPrivateSession = {matches, checkRole, clearPrivatePage, clearIfAccessDenied};
})();
