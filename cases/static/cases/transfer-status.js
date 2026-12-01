(() => {
  "use strict";
  window.PandectPage(signal => {
    const stage = document.getElementById("transfer-stage");
    if (stage?.dataset.transferProgress !== "true") return;
    const announcement = document.getElementById("transfer-announcement");
    let timer;
    let failures = 0;

    async function refresh() {
      if (signal.aborted) return;
      if (!document.hidden && !stage.contains(document.activeElement)) {
        try {
          const response = await fetch(location.href, {
            cache: "no-store", redirect: "manual",
            headers: {"X-Pandect-Live": "1"}, signal: AbortSignal.timeout(10000),
          });
          const session = window.PandectPrivateSession;
          if (signal.aborted || session.clearIfAccessDenied(response)) return;
          if (!response.ok || response.headers.get("X-Pandect-Live") !== "1") throw Error();
          if (!session.matches(response.headers.get("X-Pandect-Session"))) return;
          const html = new DOMParser().parseFromString(await response.text(), "text/html");
          const update = html.getElementById(stage.id);
          if (!update) throw Error();
          failures = 0;
          if (signal.aborted) return;
          const label = stage.querySelector("[data-transfer-status-label]");
          const nextLabel = update.querySelector("[data-transfer-status-label]");
          if (!stage.contains(document.activeElement) && label.textContent !== nextLabel.textContent) {
            stage.replaceChildren(...update.childNodes);
            stage.dataset.transferProgress = update.dataset.transferProgress;
            announcement.textContent = nextLabel.textContent;
          }
          if (stage.dataset.transferProgress !== "true") return;
        } catch {
          failures += 1;
          if (failures >= 3) return;
        }
      }
      if (!signal.aborted) timer = setTimeout(refresh, 2500 * 2 ** failures);
    }

    timer = setTimeout(refresh, 2500);
    signal.addEventListener("abort", () => clearTimeout(timer), {once: true});
  });
})();
