"use strict";

// The normal POST form remains available without JavaScript.
window.PandectPage((signal) => {
  for (const form of document.querySelectorAll("[data-prepare-trips][data-auto-prepare]")) {
    const status = form.querySelector("[data-prepare-status]");
    const button = form.querySelector("button");
    const prepare = async () => {
      if (form.dataset.busy || signal.aborted) return;
      form.dataset.busy = "1";
      button.disabled = true;
      status.textContent = "Requesting trip preparation…";
      try {
        const response = await fetch(form.action, {
          method: "POST", credentials: "same-origin", redirect: "manual",
          signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
          headers: { Accept: "application/json" }, body: new FormData(form),
        });
        const session = window.PandectPrivateSession;
        if (signal.aborted || !form.isConnected || session.clearIfAccessDenied(response)) return;
        if (!response.ok) throw new Error("unavailable");
        if (!session.matches(response.headers.get("X-Pandect-Session"))) return;
        status.textContent = "Trip preparation requested.";
        document.dispatchEvent(new Event("pandect:refresh"));
      } catch {
        if (!signal.aborted && form.isConnected) {
          status.textContent = "Trip preparation could not be confirmed. Try Prepare trips again.";
        }
      } finally {
        delete form.dataset.busy;
        button.disabled = false;
      }
    };
    form.addEventListener("submit", (event) => { event.preventDefault(); prepare(); }, {signal});
    prepare();
  }
});
