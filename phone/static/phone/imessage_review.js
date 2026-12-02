window.PandectPage((signal) => {
  "use strict";

  const listeners = {signal};
  let uploading = false;

  async function requestJSON(url, body, token) {
    let response;
    try {
      response = await fetch(url, {
        method: body ? "POST" : "GET",
        headers: {Accept: "application/json", ...(token && {"X-CSRFToken": token})},
        cache: "no-store",
        redirect: "manual",
        body,
        signal,
      });
    } catch {
      throw new Error("The connection was interrupted. Retry to continue.");
    }

    const session = window.PandectPrivateSession;
    if (session.clearIfAccessDenied(response) ||
        (response.ok && !session.matches(response.headers.get("X-Pandect-Session")))) {
      throw new Error("Case access is unavailable.");
    }

    const json = response.headers.get("content-type")?.includes("application/json");
    const state = json ? await response.json() : {};
    if (!response.ok || !json) {
      const message = response.status === 413
        ? "The file exceeds the upload limit."
        : "The upload could not be confirmed. Retry to continue.";
      const error = new Error(state.error || message);
      error.fileRejected = state.code === "attachment_file_rejected" ||
        response.status === 413 || (!state.code && [400, 409].includes(response.status));
      throw error;
    }
    return state;
  }

  function addError(list, label, error) {
    if (list.children.length >= 10) return;
    const item = document.createElement("li");
    item.textContent = `${label} — ${error.message}`;
    list.append(item);
    list.hidden = false;
  }

  function enableHTMLBatch(form) {
    const field = form.elements.file;
    const help = form.querySelector("[data-html-batch-help]");
    const feedback = form.querySelector("[data-html-batch-feedback]");
    const errors = form.querySelector("[data-html-batch-errors]");
    const recovery = form.querySelector("[data-html-batch-recovery]");
    const open = form.querySelector("[data-html-batch-open]");
    const submit = form.querySelector("button[type=submit]");
    const limit = Number(form.dataset.htmlBatchLimit);
    const nativeLabel = submit.textContent;
    let files = [];
    let frozenData;
    const completed = new Set();

    field.multiple = true;
    help.id = "message-html-batch-help";
    help.hidden = false;
    const description = [field.getAttribute("aria-describedby"), help.id].filter(Boolean);
    field.setAttribute("aria-describedby", description.join(" "));
    field.addEventListener("change", () => {
      files = [...field.files];
      submit.textContent = files.length > 1 ? "Prepare conversation reviews" : nativeLabel;
      feedback.hidden = true;
    }, listeners);

    document.addEventListener("submit", async (event) => {
      if (event.target !== form || files.length < 2) return;
      event.preventDefault();
      if (uploading) return;
      feedback.hidden = false;
      if (files.length > limit || form.elements.document?.value) {
        feedback.textContent = files.length > limit
          ? `Select up to ${limit} conversation files.`
          : "Clear the retained HTML selection before uploading new files.";
        return;
      }

      const controls = [...form.elements].filter((control) => !control.disabled);
      const data = frozenData || new FormData(form);
      data.delete("title");
      uploading = true;
      controls.forEach((control) => { control.disabled = true; });
      errors.replaceChildren();
      errors.hidden = true;
      recovery.hidden = true;
      try {
        for (const [index, file] of files.entries()) {
          if (completed.has(index)) continue;
          feedback.textContent = `Uploading conversation ${index + 1} of ${files.length}…`;
          data.set("batch_index", String(index));
          data.set("file", file);
          try {
            const state = await requestJSON(form.action, data, data.get("csrfmiddlewaretoken"));
            if (!state.batch_url) throw new Error("The conversation upload could not be confirmed.");
            completed.add(index);
            open.href = state.batch_url;
            open.hidden = false;
          } catch (error) {
            addError(errors, file.name, error);
            if (!error.fileRejected) break;
          }
        }

        if (completed.size === files.length) {
          uploading = false;
          location.assign(open.href);
          return;
        }
        feedback.textContent = `${completed.size} of ${files.length} conversations queued. Retry remaining files or choose different files.`;
        recovery.hidden = false;
        submit.textContent = "Retry conversation uploads";
      } finally {
        uploading = false;
        for (const control of controls) {
          // Once part of the selection is queued, retries must use the same
          // filenames and interpretation as the conversations already queued.
          if (!completed.size || control === submit) control.disabled = false;
        }
        if (completed.size) frozenData = data;
      }
    }, listeners);
  }

  function syncSingleReview(section, state, manifestField) {
    if (!manifestField || state.status !== "ready") return;
    manifestField.value = state.manifest;
    const supplied = new Set(state.supplied);
    for (const item of section.querySelectorAll("[data-image-path]")) {
      const present = supplied.has(item.dataset.imagePath);
      item.querySelector("form").hidden = present;
      item.querySelector("[data-supplied-label]").hidden = !present;
    }
    return `${supplied.size} of ${state.paths.length} referenced files supplied.`;
  }

  async function uploadAttachments(button) {
    const section = button.closest("[data-image-staging]");
    const field = section.querySelector("[webkitdirectory]");
    const status = section.querySelector("[data-image-upload-status]");
    const progress = section.querySelector("[data-folder-progress]");
    const errors = section.querySelector("[data-attachment-errors]");
    if (!field.files.length) {
      status.textContent = "Choose the export’s attachments folder first.";
      field.focus();
      return;
    }

    const manifestField = document.querySelector("[name=attachment_manifest_sha256]");
    const single = Boolean(section.dataset.manifestUrl);
    const reviews = single ? [section] : document.querySelectorAll("[data-attachment-review]");
    const token = section.querySelector("[name=csrfmiddlewaretoken]").value;
    const controls = [field, ...section.querySelectorAll("button"), ...(manifestField
      ? manifestField.form.querySelectorAll("button")
      : [])].filter((control) => !control.disabled);
    let matches = 0;
    let uploaded = 0;
    let missing = 0;
    let rejected = 0;
    let preparing = 0;
    let blocked = "";
    let singleStatus = "";
    errors.replaceChildren();
    errors.hidden = true;
    status.textContent = "Matching referenced attachments…";
    uploading = true;
    controls.forEach((control) => { control.disabled = true; });

    try {
      // Index directory entries by path without opening any file.
      const folder = new Map();
      for (const file of field.files) {
        const path = file.webkitRelativePath;
        if (path.includes("/")) folder.set(path.slice(path.indexOf("/") + 1), file);
      }
      for (const review of reviews) {
        const state = await requestJSON(review.dataset.manifestUrl);
        if (state.status === "preparing") preparing += 1;
        if (state.status !== "ready") {
          if (single) blocked = state.error || "This conversation no longer accepts attachments.";
          continue;
        }

        singleStatus = syncSingleReview(section, state, manifestField) || singleStatus;
        const supplied = new Set(state.supplied);
        const pending = [];
        for (const path of state.paths) {
          if (folder.has(path)) {
            matches += 1;
            if (!supplied.has(path)) pending.push(path);
          } else if (!supplied.has(path)) {
            missing += 1;
          }
        }
        if (!pending.length) continue;
        const name = review.querySelector("a")?.textContent.trim();
        status.textContent = single
          ? `Uploading ${pending.length} matched attachments…`
          : `Uploading ${pending.length} matched attachments for ${name}…`;
        progress.max = pending.length;
        progress.value = 0;
        progress.hidden = false;
        try {
          for (const path of pending) {
            const body = new FormData();
            body.set("path", path);
            body.set("file", folder.get(path));
            try {
              const receipt = await requestJSON(state.upload_url, body, token);
              if (!receipt.supplied) throw new Error("The attachment upload could not be confirmed.");
              uploaded += 1;
            } catch (error) {
              rejected += 1;
              addError(errors, path, error);
              if (!error.fileRejected) throw error;
            }
            progress.value += 1;
          }
        } finally {
          if (single && !signal.aborted && section.isConnected) {
            const latest = await requestJSON(review.dataset.manifestUrl);
            singleStatus = syncSingleReview(section, latest, manifestField) || singleStatus;
          }
        }
      }
    } catch (error) {
      blocked = error.message;
    } finally {
      uploading = false;
      controls.forEach((control) => { control.disabled = false; });
      progress.hidden = true;
    }

    const outcome = [];
    if (singleStatus) outcome.push(singleStatus);
    else if (uploaded) outcome.push(`${uploaded} referenced attachment${uploaded === 1 ? "" : "s"} uploaded.`);
    else if (matches && !rejected && !blocked) outcome.push("All matched attachments have already been supplied.");
    else if (!matches && !preparing && !blocked) outcome.push("No referenced attachments found in this folder.");
    if (missing) outcome.push(`${missing} unsupplied reference${missing === 1 ? " was" : "s were"} missing from the selected folder.`);
    if (preparing) outcome.push(`${preparing} conversation${preparing === 1 ? " is" : "s are"} still preparing. Match the folder again when ready.`);
    if (rejected) outcome.push(`${rejected} attachment upload${rejected === 1 ? "" : "s"} failed.`);
    if (blocked) outcome.push(blocked);
    status.textContent = outcome.join(" ");
    button.textContent = rejected || blocked ? "Retry attachment uploads" : "Match and upload attachments";
  }

  document.addEventListener("change", (event) => {
    const person = event.target;
    if (!person.matches("select[data-imessage-create]")) return;
    person.closest("fieldset").querySelector("[data-imessage-new-person]").open =
      person.value === person.dataset.imessageCreate;
  }, listeners);

  if (window.fetch) {
    const form = document.querySelector("form[data-html-batch-limit]");
    if (form) enableHTMLBatch(form);
    for (const controls of document.querySelectorAll("[data-folder-controls]")) {
      if ("webkitdirectory" in controls.querySelector("input[type=file]")) {
        controls.hidden = false;
        const fallback = controls.closest("section").querySelector("[data-folder-fallback]");
        if (fallback) fallback.hidden = true;
      }
    }
    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-match-folder]");
      if (button && !button.disabled && !uploading) void uploadAttachments(button);
    }, listeners);
  }
  window.addEventListener("beforeunload", (event) => {
    if (!uploading) return;
    event.preventDefault();
    event.returnValue = "";
  }, listeners);
});
