window.PandectPage((signal) => {
  "use strict";

  const listeners = {signal};
  const sourceName = /^message_([1-9][0-9]{0,5})\.json$/;
  const collections = new Set(["inbox", "archived_threads", "message_requests", "filtered_threads"]);

  async function requestJSON(url, {body, token} = {}) {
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
    const result = json ? await response.json() : {};
    if (!response.ok || !json) {
      const error = new Error(result.error || (response.status === 413
        ? "The file exceeds the upload limit."
        : "The upload could not be confirmed. Retry to continue."));
      error.rejected = [400, 413, 415].includes(response.status);
      throw error;
    }
    return result;
  }

  function fileIndex(files) {
    const result = new Map();
    for (const file of files) {
      const path = file.webkitRelativePath.split("/").slice(1).join("/");
      if (!path) continue;
      if (result.has(path)) throw new Error("The selected folder contains an ambiguous file path.");
      result.set(path, file);
    }
    return result;
  }

  function pagePath(path) {
    const parts = path.split("/");
    const number = sourceName.exec(parts.pop());
    if (!number) return null;
    const collectionIndex = parts.length - 2;
    if (parts.length >= 2 && !collections.has(parts[collectionIndex])) return null;
    if (parts.length === 3 && parts[0] !== "messages") return null;
    if (parts.length === 4 && (parts[0] !== "your_instagram_activity" || parts[1] !== "messages")) return null;
    if (parts.length > 4) return null;
    return {directory: parts.join("/"), number: Number(number[1])};
  }

  function conversationChoices(files, rootName) {
    const groups = new Map();
    for (const path of files.keys()) {
      const page = pagePath(path);
      if (!page) continue;
      if (!groups.has(page.directory)) groups.set(page.directory, []);
      groups.get(page.directory).push({path, number: page.number});
    }
    return [...groups].sort(([left], [right]) => left.localeCompare(right)).map(([path, pages]) => ({
      label: path.split("/").at(-1) || rootName,
      path,
      pages: pages.sort((left, right) => left.number - right.number),
      submission: crypto.randomUUID(),
    }));
  }

  function showError(list, label, error) {
    if (list.children.length >= 10) return;
    const item = document.createElement("li");
    item.textContent = label ? `${label} — ${error.message}` : error.message;
    list.append(item);
    list.hidden = false;
  }

  function upload(url, path, file, token) {
    const body = new FormData();
    body.set("file", file);
    body.set("path", path);
    return requestJSON(url, {body, token});
  }

  async function stageMedia(url, attachments, resolveFile, token, status, errors) {
    const available = attachments.filter((item) => !item.received && resolveFile(item.path));
    let uploaded = 0;
    for (const [index, item] of available.entries()) {
      status.textContent = `Uploading attachment ${index + 1} of ${available.length}…`;
      try {
        await upload(url, item.path, resolveFile(item.path), token);
        uploaded += 1;
      } catch (error) {
        if (!error.rejected) throw error;
        showError(errors, item.path, error);
      }
    }
    return uploaded;
  }

  function mountFolderStart(section) {
    const form = document.querySelector("[data-instagram-start]");
    const feedback = section.querySelector("[data-instagram-status]");
    const folder = section.querySelector("[webkitdirectory]");
    const prepare = section.querySelector("[data-instagram-prepare]");
    const choices = section.querySelector("[data-instagram-choices]");
    const options = section.querySelector("[data-instagram-options]");
    const errors = section.querySelector("[data-instagram-errors]");
    const reviews = section.querySelector("[data-instagram-reviews]");
    let files = new Map();
    let selections = [];
    section.hidden = false;

    function updateButton() {
      prepare.disabled = !selections.some((choice) => choice.checkbox.checked);
    }

    folder.addEventListener("change", () => {
      options.replaceChildren();
      errors.replaceChildren();
      choices.hidden = errors.hidden = true;
      selections = [];
      feedback.textContent = "";
      try {
        files = fileIndex(folder.files);
        const rootName = folder.files[0]?.webkitRelativePath.split("/")[0];
        selections = conversationChoices(files, rootName);
        if (!selections.length) feedback.textContent = "No numbered Instagram message JSON pages were found in this folder.";
      } catch (error) {
        showError(errors, "", error);
      }
      for (const [index, choice] of selections.entries()) {
        const item = document.createElement("div");
        item.className = "field field-checkbox";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.id = `instagram-conversation-${index}`;
        checkbox.checked = selections.length === 1;
        checkbox.addEventListener("change", updateButton, listeners);
        const label = document.createElement("label");
        label.htmlFor = checkbox.id;
        label.textContent = choice.label;
        item.append(checkbox, label);
        options.append(item);
        if (choice.path && choice.path !== choice.label) {
          const details = document.createElement("details");
          details.className = "disclosure";
          const summary = document.createElement("summary");
          summary.textContent = `Full path for ${choice.label}`;
          const path = document.createElement("p");
          path.textContent = choice.path;
          details.append(summary, path);
          options.append(details);
        }
        choice.checkbox = checkbox;
      }
      choices.hidden = !selections.length;
      updateButton();
    }, listeners);

    prepare.addEventListener("click", async () => {
      const token = form.elements.csrfmiddlewaretoken.value;
      const selected = selections.filter((choice) => choice.checkbox.checked);
      const controls = [folder, ...selections.map((choice) => choice.checkbox), form.querySelector("button[type=submit]")];
      controls.forEach((control) => { control.disabled = true; });
      prepare.disabled = true;
      errors.replaceChildren();
      errors.hidden = true;
      let ready = 0;
      try {
        for (const choice of selected) {
          feedback.textContent = `Preparing ${choice.label}…`;
          try {
            if (!choice.links) {
              const body = new FormData(form);
              body.set("submission_id", choice.submission);
              choice.links = await requestJSON(form.action, {body, token});
              const row = document.createElement("li");
              const link = document.createElement("a");
              link.href = choice.links.review_url;
              link.textContent = `Open review for ${choice.label}`;
              choice.progress = document.createElement("span");
              row.append(link, choice.progress);
              reviews.append(row);
              reviews.hidden = false;
            }
            choice.progress.textContent = " · Preparing files";
            const {manifest_url, source_url, media_url} = choice.links;
            const before = await requestJSON(manifest_url);
            if (before.status !== "draft") throw new Error("This review has closed. Choose the folder again to start a fresh review.");
            const staged = new Set(before.sources);
            for (const {path} of choice.pages) {
              if (!staged.has(path)) await upload(source_url, path, files.get(path), token);
            }
            const state = await requestJSON(manifest_url);
            if (state.status !== "draft") throw new Error("This review closed before its files were staged.");
            if (state.errors.length) throw new Error(state.errors[0]);
            const selectedPages = new Set(choice.pages.map((page) => page.path));
            if (state.sources.length !== selectedPages.size || state.sources.some((path) => !selectedPages.has(path))) {
              throw new Error("The staged source files changed. Open the review to inspect them.");
            }
            const prefix = state.sources[0].slice(0, state.sources[0].lastIndexOf("/") + 1);
            const resolveFile = (path) => path.startsWith(prefix) ? files.get(path) : undefined;
            await stageMedia(media_url, state.attachments, resolveFile, token, feedback, errors);
            ready += 1;
            choice.progress.textContent = " · Check staged files";
          } catch (error) {
            if (choice.progress) choice.progress.textContent = " · Preparation interrupted";
            showError(errors, choice.label, error);
          }
          if (signal.aborted) return;
        }
        feedback.textContent = `${ready} of ${selected.length} conversation${selected.length === 1 ? "" : "s"} prepared. Open a review to continue.`;
      } finally {
        controls.forEach((control) => { control.disabled = false; });
        updateButton();
      }
    }, listeners);
  }

  async function exactConversationFolder(files, sourceDigests, sourceLimit) {
    const sources = Object.entries(sourceDigests);
    if (!sources.length) return false;
    for (const [path, digest] of sources) {
      const file = files.get(path.split("/").at(-1));
      if (!file || file.size > sourceLimit) return false;
      const bytes = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
      const hex = [...new Uint8Array(bytes)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
      if (hex !== digest) return false;
    }
    return true;
  }

  function mountMediaFolder(section) {
    const folder = section.querySelector("[webkitdirectory]");
    const attach = section.querySelector("[data-instagram-attach]");
    const status = section.querySelector("[data-instagram-status]");
    const errors = section.querySelector("[data-instagram-errors]");
    section.hidden = false;
    function updateButton() { attach.disabled = !folder.files.length; }
    folder.addEventListener("change", updateButton, listeners);
    updateButton();
    attach.addEventListener("click", async () => {
      folder.disabled = attach.disabled = true;
      errors.replaceChildren();
      errors.hidden = true;
      status.textContent = "Checking this conversation’s original JSON pages…";
      try {
        const files = fileIndex(folder.files);
        const state = await requestJSON(section.dataset.manifestUrl);
        if (state.status !== "draft") throw new Error("This review has closed. Start a fresh review.");
        if (!await exactConversationFolder(files, state.source_digests, Number(section.dataset.sourceLimit))) {
          throw new Error("Choose the conversation folder with the same original JSON pages as this review.");
        }
        const sourcePath = state.sources[0];
        const prefix = sourcePath.slice(0, sourcePath.lastIndexOf("/") + 1);
        const resolveFile = (path) => path.startsWith(prefix) ? files.get(path.slice(prefix.length)) : undefined;
        const token = section.querySelector("[name=csrfmiddlewaretoken]").value;
        const uploaded = await stageMedia(section.dataset.mediaUrl, state.attachments, resolveFile, token, status, errors);
        if (uploaded && errors.hidden) {
          const url = new URL(section.dataset.reviewUrl, location.href);
          const current = new URL(location.href);
          url.hash = "instagram-attachments";
          if (url.pathname === current.pathname) {
            history.replaceState(history.state, "", url.href);
            location.reload();
          } else {
            location.replace(url.href);
          }
        } else {
          status.textContent = uploaded
            ? `${uploaded} staged. Refresh the review to see what remains.`
            : "No unstaged attachments matched this folder.";
        }
      } catch (error) {
        showError(errors, "", error);
        status.textContent = "";
      } finally {
        folder.disabled = false;
        updateButton();
      }
    }, listeners);
  }

  for (const field of document.querySelectorAll("[data-instagram-participant]")) {
    const select = field.querySelector("select");
    const name = field.querySelector("[data-instagram-new-person]");
    function showNewName() { name.hidden = select.value !== "create"; }
    select.addEventListener("change", showNewName, listeners);
    showNewName();
  }

  if (!("webkitdirectory" in document.createElement("input"))) return;
  const start = document.querySelector("[data-instagram-folder-start]");
  if (start && crypto.randomUUID) mountFolderStart(start);
  const media = document.querySelector("[data-instagram-folder-media]");
  if (media && crypto.subtle) mountMediaFolder(media);
});
