(() => {
  "use strict";

  class UploadInterrupted extends Error {}

  function bindChunkUpload(stage, signal) {
    const form = stage.querySelector("[data-upload-chunk-url]");
    if (!form?.dataset.uploadChunkUrl || !window.crypto?.randomUUID) return;
    const chunkSize = Number(form.dataset.maxUploadChunkBytes);
    const maxSize = Number(form.dataset.maxPackageBytes);
    if (!(chunkSize > 0 && chunkSize < maxSize)) return;
    const input = form.elements.namedItem("package");
    const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
    const button = form.querySelector('button[type="submit"]');
    const errorMessage = form.querySelector("[data-upload-error]");
    const progress = form.querySelector("[data-upload-progress]");
    const status = form.querySelector("[data-upload-status]");
    const bar = form.querySelector("[data-upload-bar]");
    let upload;
    let sending = false;

    function showError(message) {
      errorMessage.textContent = message;
      errorMessage.hidden = false;
      errorMessage.focus();
    }

    async function request(offset) {
      const {id, file} = upload;
      const headers = {
        "Accept": "application/json",
        "X-Pandect-Upload-ID": id,
        "X-Pandect-Upload-Size": String(file.size),
      };
      const options = {
        cache: "no-store", redirect: "manual", headers,
        signal: AbortSignal.any([signal, AbortSignal.timeout(offset === undefined ? 10000 : 180000)]),
      };
      if (offset !== undefined) {
        headers["X-CSRFToken"] = csrf;
        headers["X-Pandect-Upload-Offset"] = String(offset);
        options.method = "POST";
        options.body = new FormData();
        options.body.set("package", file.slice(offset, offset + chunkSize), "chunk.pandect");
      }

      let response;
      try {
        response = await fetch(form.dataset.uploadChunkUrl, options);
      } catch {
        throw new UploadInterrupted();
      }
      const session = window.PandectPrivateSession;
      if (session.clearIfAccessDenied(response)) return null;
      const result = await response.json().catch(() => null);
      if (response.status >= 500 || [408, 429].includes(response.status) || result?.code === "busy" ||
          (offset !== undefined && response.status === 409 && result?.code === "state")) {
        throw new UploadInterrupted();
      }
      if (!response.ok) {
        if (response.status === 413 || result?.code === "limit") {
          throw new Error("The receiving server rejected the upload because of its size.");
        }
        if (result?.code === "expired") {
          throw new Error("This import expired. Return to Import case and start again.");
        }
        throw new Error("This upload could not continue. Cancel this import and start another.");
      }
      if (!session.matches(response.headers.get("X-Pandect-Session"))) return null;
      if (!Number.isSafeInteger(result?.received) || result.received < 0 || result.received > file.size ||
          result.complete !== (result.received === file.size) ||
          (offset !== undefined && result.received <= offset)) {
        throw new UploadInterrupted();
      }
      return result;
    }

    form.addEventListener("submit", async event => {
      if (event.defaultPrevented) return;
      const file = upload?.file || input.files[0];
      if (!file || file.size <= chunkSize) return;
      event.preventDefault();
      if (sending) return;
      if (file.size > maxSize) {
        showError("The package exceeds the receiving installation’s size limit.");
        return;
      }

      upload ||= {id: crypto.randomUUID(), file, received: 0};
      sending = true;
      input.disabled = true;
      button.disabled = true;
      errorMessage.hidden = true;
      progress.hidden = false;
      status.textContent = "Uploading the case package. Keep this page open.";
      bar.max = file.size;
      bar.value = upload.received;
      let offset;
      let failures = 0;
      try {
        while (!signal.aborted) {
          try {
            const result = await request(offset);
            if (!result || signal.aborted) return;
            if (result.received > upload.received) failures = 0;
            upload.received = result.received;
            bar.value = result.received;
            if (result.complete) {
              const next = new URL(result.next, location.href);
              if (next.origin !== location.origin || next.pathname !== location.pathname) {
                throw new UploadInterrupted();
              }
              location.assign(next.href);
              return;
            }
            offset = result.received;
          } catch (error) {
            if (!(error instanceof UploadInterrupted) || ++failures >= 3 || signal.aborted) throw error;
            offset = undefined;
            // The server may have saved the bytes before the response was lost.
            await new Promise(resolve => setTimeout(resolve, 400 * 2 ** (failures - 1)));
          }
        }
      } catch (error) {
        if (!signal.aborted) {
          status.textContent = "Upload paused.";
          showError(error instanceof UploadInterrupted
            ? "Connection interrupted. Choose Upload package to resume from the last saved part."
            : error.message);
          sending = false;
          button.disabled = false;
        }
      }
    }, {signal});
  }

  window.PandectPage(signal => {
    const stage = document.getElementById("transfer-stage");
    if (stage) bindChunkUpload(stage, signal);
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
            headers: {"X-Pandect-Live": "1"},
            signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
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
          if (signal.aborted) return;
          if (++failures >= 3) {
            announcement.classList.remove("visually-hidden");
            announcement.textContent = "Automatic updates paused. Use Refresh status to check this transfer.";
            return;
          }
        }
      }
      if (!signal.aborted) timer = setTimeout(refresh, 2500 * 2 ** failures);
    }

    timer = setTimeout(refresh, 2500);
    signal.addEventListener("abort", () => clearTimeout(timer), {once: true});
  });
})();
