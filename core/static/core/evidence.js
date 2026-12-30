window.PandectPage((signal) => {
  "use strict";
  const checked = document.querySelector("[data-packet-checked]");
  if (checked) {
    const picker = checked.closest("form");
    const update = () => {
      const count = picker.querySelectorAll('input[name="source"]:checked').length;
      checked.textContent = count + " checked · ";
      checked.hidden = false;
      picker.querySelector('button[name="action"][value="discard"]').hidden = count === 0;
    };
    picker.addEventListener("change", update, {signal});
    window.addEventListener("pageshow", update, {signal});
    update();
  }
  const announce = (message) => {
    const region = document.querySelector("[data-evidence-status]");
    if (region) region.textContent = message;
  };
  document.querySelectorAll("[data-copy-target]").forEach((button) => {
    button.hidden = !navigator.clipboard;
    if (button.hidden) return;
    button.addEventListener("click", async () => {
      const content = document.getElementById(button.dataset.copyTarget);
      try {
        await navigator.clipboard.writeText(content.value ?? content.textContent.trim());
        announce(button.dataset.copySuccess || "Checksum copied.");
      } catch {
        content.select?.();
        announce(button.dataset.copyFallback || "Copy is unavailable. Select the checksum text to copy it.");
      }
    });
  });
  const revealInfoAnchor = () => {
    const target = document.getElementById(location.hash.slice(1));
    const details = target?.closest(".evidence-info");
    if (details) {
      details.open = true;
      // The section may be taller than its panel. Start at its heading
      // after the panel has its final scroll area on a workspace visit.
      const reveal = () => {
        if (details.open && target.isConnected && location.hash === "#" + target.id) target.scrollIntoView();
      };
      const styles = document.querySelector("[data-evidence-styles]");
      if (styles && !styles.sheet) styles.addEventListener("load", reveal, {once:true, signal});
      else reveal();
    }
  };
  revealInfoAnchor();
  window.addEventListener("hashchange", revealInfoAnchor, {signal});
  const openLegacyAttachment = () => {
    const attachments = document.querySelector("[data-call-attachments]");
    const match = /^#attachment-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i.exec(location.hash);
    if (!attachments || attachments.hasAttribute("data-selected-call-attachment") || !match) return;
    const url = new URL(location.href);
    if (url.searchParams.has("audio_attachment")) return;
    url.searchParams.set("audio_attachment", match[1]);
    location.replace(url);
  };
  openLegacyAttachment();
  window.addEventListener("hashchange", openLegacyAttachment, {signal});
  const header = document.querySelector(".evidence-reader-header");
  if (header) {
    // The header survives a quick edit, but the title and its control change.
    const measureTitle = () => {
      const toggle = header.querySelector(".title-toggle");
      if (!toggle || toggle.getAttribute("aria-expanded") === "true") return;
      const title = header.querySelector("h1");
      toggle.hidden = title.scrollHeight <= 2 * parseFloat(getComputedStyle(title).lineHeight) + 1;
    };
    const observer = new ResizeObserver(measureTitle);
    observer.observe(header);
    signal.addEventListener("abort", () => observer.disconnect(), {once:true});
    header.addEventListener("click", event => {
      const toggle = event.target.closest(".title-toggle");
      if (!toggle) return;
      const expand = toggle.getAttribute("aria-expanded") === "false";
      toggle.setAttribute("aria-expanded", String(expand));
      toggle.textContent = expand ? "Shorten title" : "Show full title";
    }, {signal});
  }
  // A reload may reset the reader pane after the fragment was first located.
  if (document.querySelector(".calendar-review")) {
    window.addEventListener("pageshow", event => {
      if (!event.persisted) document.querySelector(".calendar-review :target")?.scrollIntoView();
    }, {signal});
  }
  const records = document.querySelector(".evidence-records");
  if (records) {
    records.addEventListener("keydown", event => {
      if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
          !event.target.matches(".evidence-row")) return;
      const row = event.target.closest("tr");
      const next = event.key === "ArrowDown" ? row?.nextElementSibling :
        event.key === "ArrowUp" ? row?.previousElementSibling : null;
      const link = next?.querySelector(".evidence-row");
      if (!link) return;
      event.preventDefault();
      link.focus();
      next.scrollIntoView({block: "nearest"});
    }, {signal});
    const selected = records.querySelector('[aria-current="true"]');
    // Only restore scrolling for the current navigation entry; keep evidence out
    // of persistent browser storage. Canonical links/Back remain the baseline.
    const state = history.state || {};
    const restorePosition = () => {
      if (typeof state.evidenceScroll === "number") records.scrollTop = state.evidenceScroll;
      else if (selected && selected.getBoundingClientRect().bottom > records.getBoundingClientRect().bottom) {
        selected.scrollIntoView({block:"nearest"});
      }
      // Locating the row moves the list, but the independent reader should
      // still show the cited words and the preceding lines.
      if (location.hash === "#cited-passage" || (selected && location.hash === "#" + selected.id)) {
        document.getElementById("cited-passage")?.scrollIntoView();
      }
    };
    // On a cold load WebKit can measure the list at its full content height
    // while a reader stylesheet is pending, even with workspace.css ready.
    const styles = document.querySelector("[data-evidence-styles]");
    if (document.readyState !== "complete" &&
        [...document.head.querySelectorAll('link[rel="stylesheet"]')].some(link => !link.sheet)) {
      window.addEventListener("load", restorePosition, {once:true, signal});
    } else if (styles && !styles.sheet) {
      styles.addEventListener("load", restorePosition, {once:true, signal});
    } else restorePosition();
    records.addEventListener("click", (event) => {
      if (event.target.closest(".evidence-row, .evidence-match-link")) {
        history.replaceState({...history.state, evidenceScroll: records.scrollTop}, "");
      }
    });
  }
  const methods = document.querySelectorAll("[data-intake-method]");
  if (methods.length && matchMedia("(max-width: 47.999rem)").matches) {
    for (const method of methods) {
      const heading = method.querySelector("h2");
      method.open = location.hash === "#" + heading.id;
      document.querySelector(`a[href="#${heading.id}"]`)?.addEventListener("click", () => {
        method.open = true;
      }, {signal});
    }
  }
  const form = document.querySelector("[data-bulk-upload]");
  if (!form) return;
  let formDirty = false;
  let entries = [];
  form.addEventListener("input", (event) => {
    if (!event.target.closest(".upload-entry")) formDirty = true;
  });
  form.addEventListener("submit", () => { formDirty = false; });
  window.addEventListener("beforeunload", (event) => {
    if (formDirty || entries.some((entry) => entry.state !== "added")) {
      event.preventDefault();
      event.returnValue = "";
    }
  }, {signal});
  if (!window.FormData || !window.XMLHttpRequest || !window.crypto?.randomUUID) return;
  const fileInput = form.querySelector('input[type="file"]');
  const section = document.getElementById("upload-queue");
  if (!fileInput || !section) return;
  const container = section.querySelector("[data-upload-entries]");
  const overall = section.querySelector("[data-upload-status]");
  const stopButton = section.querySelector("[data-stop-uploads]");
  const submit = form.querySelector('button[type="submit"]');
  const failedFilter = document.createElement("button");
  failedFilter.type = "button";
  failedFilter.className = "button button-secondary";
  failedFilter.hidden = true;
  overall.after(failedFilter);
  let failedOnly = false;
  const limit = Number(form.dataset.maxFileBytes);
  const maxFiles = Number(form.dataset.maxBatchFiles);
  const csrf = form.querySelector('[name="csrfmiddlewaretoken"]').value;
  const sharedDetails = form.querySelector("[data-shared-details]");
  const sharedInputs = Array.from(sharedDetails.querySelectorAll("input, textarea"));
  const collectedLabel = sharedDetails.querySelector('[name="collected_at"]').labels[0].textContent;
  const newBatch = form.querySelector("[data-new-batch]");
  const uploadActions = form.querySelector("[data-upload-actions]");
  let running = false, stopRequested = false, blocked = false;
  signal.addEventListener("abort", () => { blocked = true; }, {once: true});

  const summarize = () => {
    const count = (state) => entries.filter((entry) => entry.state === state).length;
    const failed = count("failed"), duplicates = count("duplicate"), unknown = count("unknown");
    const summary = [`${count("added")} of ${entries.length} files added.`];
    if (duplicates) summary.push(`${duplicates} exact duplicate${duplicates === 1 ? " needs" : "s need"} review.`);
    if (count("conflict")) summary.push(`${count("conflict")} saved with different details.`);
    if (failed) summary.push(`${failed} failed.`);
    if (unknown) summary.push(`${unknown} unconfirmed.`);
    if (stopRequested) summary.push(running ? "Stopping after this file." : "Pending uploads are paused.");
    overall.textContent = summary.join(" ");
  };
  const refreshControls = () => {
    const hasFailed = entries.some((entry) => entry.state === "failed");
    if (running || !hasFailed) failedOnly = false;
    failedFilter.hidden = running || !hasFailed || blocked;
    failedFilter.textContent = failedOnly ? "Show all files" : "Show failed files";
    entries.forEach((entry) => { entry.node.hidden = failedOnly && entry.state !== "failed"; });
    section.classList.toggle("is-uploading", running);
    const unknown = entries.some((entry) => entry.state === "unknown");
    const unfinished = entries.some((entry) => entry.state !== "added");
    submit.disabled = running || blocked || !entries.some((entry) => !entry.invalidFile && ["ready", "failed", "unknown"].includes(entry.state));
    fileInput.disabled = running || blocked || unknown;
    stopButton.hidden = !running;
    uploadActions.hidden = !entries.length;
    sharedDetails.disabled = running || blocked;
    newBatch.hidden = running || blocked || unfinished || !entries.length;
    form.querySelector("[data-file-label]").textContent = entries.length ? "Add more files" : "Select files";
    submit.textContent = failedOnly ? "Retry failed files" : entries.length === 1 ? "Upload file" : "Upload files";
    if (failedOnly) submit.disabled = !entries.some((entry) => entry.state === "failed" && !entry.invalidFile);
  };
  failedFilter.addEventListener("click", () => {
    failedOnly = !failedOnly;
    refreshControls();
  });
  const inheritShared = (entry) => {
    if (blocked || entry.frozen || !["ready", "failed", "duplicate"].includes(entry.state)) return;
    sharedInputs.forEach((shared) => {
      if (entry.overrides.has(shared.name)) return;
      entry.inputs.find((input) => input.dataset.fieldName === shared.name).value = shared.value;
    });
  };
  sharedInputs.forEach((input) => input.addEventListener("input", () => {
    entries.forEach(inheritShared);
    refreshControls();
  }));

  const element = (tag, text, attributes = {}) => {
    const node = document.createElement(tag);
    if (text !== null) node.textContent = text;
    Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
    return node;
  };
  const inputField = (parent, entry, name, label, type="text", value="") => {
    const wrapper = element("div", null);
    const id = `queue-${entry.id}-${name}`;
    wrapper.append(element("label", label, {for:id}));
    const input = element(type === "textarea" ? "textarea" : "input", null, {id});
    input.dataset.fieldName = name;
    if (type !== "textarea") input.type = type;
    input.value = value;
    if (name === "title") {input.maxLength = 255; input.required = true;}
    if (name === "source") input.maxLength = 255;
    if (name === "source_url") input.maxLength = 2048;
    if (name === "source_description") input.maxLength = 20000;
    if (name !== "title") {
      const inherited = element("span", "Shared", {class:"muted"});
      wrapper.append(inherited);
      input.addEventListener("input", () => {
        entry.overrides.set(name, inherited);
        inherited.textContent = "Edited for this file";
      });
    }
    wrapper.append(input);
    parent.append(wrapper);
    entry.inputs.push(input);
    return input;
  };
  const setStatus = (entry, state, message) => {
    entry.state = state;
    entry.status.textContent = message;
    entry.node.dataset.state = state;
    entry.retry.hidden = entry.invalidFile || !["failed", "unknown", "duplicate"].includes(state) || blocked;
    entry.retry.textContent = state === "duplicate" ? "Add duplicate anyway" : "Retry this file";
    entry.matches.hidden = state !== "duplicate" && state !== "conflict";
    entry.remove.hidden = ["uploading", "saving", "added", "unknown"].includes(state) || running;
    entry.inputs.forEach((input) => input.disabled = Boolean(entry.frozen) || state === "added" || blocked);
    entry.resetShared.disabled = Boolean(entry.frozen) || state === "added" || blocked || running;
    entry.progress.hidden = !["uploading", "saving"].includes(state);
  };
  const renderEntry = (file, defaults) => {
    const kind = file.type.startsWith("image/") ? "image" : file.type.startsWith("audio/") ? "audio" : "document";
    const entry = {id:crypto.randomUUID(), file, state:"ready", frozen:null, inputs:[], overrides:new Map()};
    entry.node = element("article", null, {class:"upload-entry"});
    const header = element("div", null, {class:"upload-entry-header"});
    header.append(element("strong", file.name));
    entry.remove = element("button", "Remove from queue", {type:"button", class:"button button-secondary"});
    entry.remove.addEventListener("click", () => {
      if (entry.state === "unknown") {announce("Retry this interrupted submission unchanged before removing it from the queue."); return;}
      entry.state = "removed"; entry.node.remove();
      entries = entries.filter((item) => item !== entry);
      refreshControls();
      if (!entries.length) {
        section.hidden = true;
        fileInput.focus();
      }
      summarize();
      announce(`${file.name} removed from the queue.`);
    });
    header.append(entry.remove); entry.node.append(header);
    const basic = element("div", null, {class:"upload-entry-fields"});
    entry.title = inputField(basic, entry, "title", "Title", "text", file.name);
    const category = element("div", null);
    const selectId = `queue-${entry.id}-kind`;
    category.append(element("label", "Category", {for:selectId}));
    const select = element("select", null, {id:selectId});
    select.dataset.fieldName = "kind";
    [["document","Document"],["image","Image"],["audio","Audio"]].forEach(([value,label]) => select.append(element("option", label, {value})));
    select.value = kind;
    entry.inputs.push(select); category.append(select); basic.append(category); entry.node.append(basic);
    const details = element("details", null);
    details.append(element("summary", "Source details"));
    inputField(details, entry, "source", "Source", "text", defaults.source);
    inputField(details, entry, "source_description", "Source description", "textarea", defaults.source_description);
    inputField(details, entry, "source_url", "Source URL", "url", defaults.source_url);
    inputField(details, entry, "collected_at", collectedLabel, "datetime-local", defaults.collected_at);
    details.append(element("p", "Source fields follow shared details until you edit them here. Clearing a field also overrides its shared value. Reset replaces all four fields for this file.", {class:"muted"}));
    entry.resetShared = element("button", "Reset to shared details", {type:"button", class:"button button-secondary"});
    entry.resetShared.addEventListener("click", () => {
      entry.overrides.forEach((label) => { label.textContent = "Shared"; });
      entry.overrides.clear();
      inheritShared(entry);
      announce(`Shared source details restored for ${file.name}.`);
    });
    details.append(entry.resetShared);
    entry.node.append(details);
    entry.status = element("p", null, {class:"upload-status", id:`status-${entry.id}`});
    entry.matches = element("div", null, {class:"notice", "aria-label":"Matching evidence"});
    entry.progress = element("progress", null, {max:"100", value:"0", "aria-label":`Upload progress for ${file.name}`});
    entry.retry = element("button", "Retry this file", {class:"button button-secondary", type:"button"});
    entry.retry.addEventListener("click", () => {
      if (running || blocked) return;
      setStatus(entry, "ready", "Ready to retry.");
      run([entry]);
    });
    entry.node.append(entry.status, entry.matches, entry.progress, entry.retry);
    container.append(entry.node);
    setStatus(entry, "ready", `${(file.size / 1024 / 1024).toFixed(2)} MiB · Ready`);
    if (!file.size || file.size > limit) {
      setStatus(entry, "failed", !file.size ? "This file is empty. Remove it and select a nonempty file." : "This file exceeds the configured limit. Remove it and select a smaller file.");
      entry.invalidFile = true;
      entry.retry.hidden = true;
    }
    return entry;
  };
  const loadFiles = (files) => {
    if (running || blocked) return;
    if (entries.some((entry) => entry.state === "unknown")) {
      overall.textContent = "Resolve the interrupted upload using Retry before selecting more files.";
      return;
    }
    const selected = Array.from(files);
    if (!selected.length) return;
    if (selected.length + entries.length > maxFiles) {
      section.hidden = false;
      const available = maxFiles - entries.length;
      overall.textContent = `This batch has room for ${available} more file${available === 1 ? "" : "s"} (${maxFiles} per batch). Your current queue is unchanged.`;
      refreshControls();
      return;
    }
    const defaults = Object.fromEntries(sharedInputs.map((input) => [input.name, input.value]));
    entries.push(...selected.map((file) => renderEntry(file, defaults)));
    section.hidden = !entries.length;
    overall.textContent = `${entries.length} file${entries.length === 1 ? "" : "s"} in this batch; ${entries.filter((entry) => entry.state === "added").length} added. Review titles and suggested categories before uploading.`;
    formDirty = false;
    blocked = false;
    failedOnly = false;
    refreshControls();
  };
  fileInput.addEventListener("change", () => {loadFiles(fileInput.files); fileInput.value = "";});
  form.addEventListener("dragover", (event) => {if (event.dataTransfer.types.includes("Files")) {event.preventDefault(); if (!fileInput.disabled) form.classList.add("drop-active");}});
  form.addEventListener("dragleave", () => form.classList.remove("drop-active"));
  form.addEventListener("drop", (event) => {if (event.dataTransfer.files.length) {event.preventDefault(); form.classList.remove("drop-active"); loadFiles(event.dataTransfer.files);}});
  const send = (entry) => new Promise((resolve) => {
    entry.inputs.forEach((input) => {input.removeAttribute("aria-invalid"); input.removeAttribute("aria-describedby");});
    if (!entry.frozen) {
      // Read the editable fields once, then reuse the exact payload on uncertain retries.
      entry.frozen = {};
      if (entry.duplicateConfirmation) entry.frozen.duplicate_confirmation = entry.duplicateConfirmation;
      for (const input of entry.inputs) entry.frozen[input.dataset.fieldName] = input.value;
    }
    const data = new FormData();
    Object.entries(entry.frozen).forEach(([key, value]) => data.set(key, value));
    data.set("csrfmiddlewaretoken", csrf); data.set("submission_id", entry.id); data.set("file", entry.file, entry.file.name);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", form.action);
    xhr.timeout = 180000;
    xhr.setRequestHeader("Accept", "application/json");
    xhr.setRequestHeader("X-CSRFToken", csrf);
    const abort = () => xhr.abort();
    signal.addEventListener("abort", abort, {once: true});
    xhr.addEventListener("loadend", () => signal.removeEventListener("abort", abort), {once: true});
    xhr.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable) {
        entry.progress.value = event.loaded / event.total * 100;
        if (event.loaded === event.total) {setStatus(entry, "saving", "Saving original…"); entry.progress.removeAttribute("value");}
      }
    });
    xhr.addEventListener("load", () => {
      if (window.PandectPrivateSession.clearIfAccessDenied(xhr)) {
        resolve();
        return;
      }
      let result;
      try {result = JSON.parse(xhr.responseText);} catch {result = null;}
      if (result && [200, 201, 400, 409].includes(xhr.status) &&
          !window.PandectPrivateSession.matches(xhr.getResponseHeader("X-Pandect-Session"))) {
        resolve();
        return;
      }
      if ((xhr.status === 200 || xhr.status === 201) && result?.detail_url) {
        setStatus(entry, "added", "Added to this case.");
        const link = element("a", "View evidence (opens in a new tab)", {href:result.detail_url, target:"_blank", rel:"noopener", class:"record-link"});
        entry.node.append(link); announce(`${entry.file.name} added.`);
      } else if (xhr.status === 409 && result?.code === "submission_conflict" && result.detail_url) {
        setStatus(entry, "conflict", result.message);
        entry.matches.replaceChildren(element("a", "Review saved evidence (opens in a new tab)", {href:result.detail_url, target:"_blank", rel:"noopener", class:"record-link"}));
        announce(`${entry.file.name}: ${result.message}`);
      } else if (xhr.status === 409 && result?.code === "duplicate_evidence") {
        entry.frozen = null;
        entry.duplicateConfirmation = result.confirmation;
        entry.matches.replaceChildren(element("p", "Matching evidence already exists. Review matches in a new tab, remove this file from the queue, or add a separate copy for its source."));
        const list = element("ul", null);
        result.matches.forEach((match) => {
          const row = element("li", null);
          row.append(element("a", `${match.title} · ${match.label}${match.is_archived ? " · Archived" : ""} (opens in a new tab)`, {href:match.url, target:"_blank", rel:"noopener", class:"record-link"}));
          list.append(row);
        });
        entry.matches.append(list);
        if (result.has_more) {
          const more = element("p", "Showing the first 10 matches. ");
          more.append(element("a", "Review all matches (opens in a new tab)", {href:result.all_matches_url, target:"_blank", rel:"noopener"}));
          entry.matches.append(more);
        }
        setStatus(entry, "duplicate", "Exact duplicate found in this case. This file has not been added.");
        announce(`${entry.file.name}: exact duplicate found. Review matching evidence before adding another copy.`);
      } else if (xhr.status === 413 || (xhr.status === 400 && result) ||
                 (xhr.status === 409 && result?.code === "evidence_capacity")) {
        entry.frozen = null;
        entry.id = crypto.randomUUID();
        const errors = result?.errors || {};
        const fieldErrors = [];
        for (const [name, messages] of Object.entries(errors)) {
          const input = entry.inputs.find((field) => field.dataset.fieldName === name);
          if (input) {
            input.setAttribute("aria-invalid", "true");
            input.setAttribute("aria-describedby", entry.status.id);
            const details = input.closest("details");
            if (details) details.open = true;
          }
          const label = input?.labels?.[0]?.textContent;
          for (const error of messages) {
            const message = typeof error === "string" ? error : error.message;
            if (message) fieldErrors.push(label ? `${label}: ${message}` : message);
          }
        }
        const message = xhr.status === 413 ? "This file exceeds the server's upload limit. Remove it and select a smaller file, or ask the operator to review the configured limit." : fieldErrors.join(" ") || result?.message || "Review this file and its details, then retry.";
        setStatus(entry, "failed", message);
        announce(`${entry.file.name}: ${message}`);
      } else {
        setStatus(entry, "unknown", "The save could not be confirmed. Retry unchanged to check the result without creating a duplicate.");
      }
      resolve();
    });
    ["error", "timeout", "abort"].forEach((name) => xhr.addEventListener(name, () => {
      setStatus(entry, "unknown", "Confirmation was interrupted. Retry unchanged to resolve this submission safely.");
      resolve();
    }));
    setStatus(entry, "uploading", "Uploading original…");
    entry.progress.value = 0; announce(`Uploading ${entry.file.name}.`); xhr.send(data);
  });
  const run = async (pending) => {
    if (running || blocked) return;
    running = true; stopRequested = false;
    refreshControls(); summarize(); stopButton.disabled = false;
    entries.forEach((entry) => {
      entry.resetShared.disabled = true;
      entry.remove.hidden = true;
      entry.retry.disabled = true;
    });
    for (const entry of pending) {
      if (stopRequested || blocked) break;
      if (entry.invalidFile || !["ready", "failed", "unknown"].includes(entry.state)) continue;
      if (!entry.frozen && !entry.title.value.trim()) {setStatus(entry, "failed", "Enter a title before uploading."); continue;}
      await send(entry);
      if (!blocked) summarize();
    }
    running = false; stopButton.disabled = true;
    entries.forEach((entry) => {entry.retry.disabled = blocked; setStatus(entry, entry.state, entry.status.textContent);});
    refreshControls();
    if (blocked) overall.textContent = "Uploads stopped because case access is unavailable. No remaining queue entries will be sent. Check your case access before continuing.";
    else summarize();
    announce(overall.textContent);
    formDirty = false;
  };
  stopButton.disabled = true;
  stopButton.addEventListener("click", () => {stopRequested = true; stopButton.disabled = true; overall.textContent = "The current file will finish; pending files will stay queued.";});
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    run(entries.filter((entry) => !failedOnly || entry.state === "failed"));
  });
  form.noValidate = true;
  form.hidden = false;
  document.querySelector("[data-bulk-fallback]").hidden = true;
  refreshControls();
});
