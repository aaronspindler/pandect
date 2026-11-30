document.addEventListener("change", (event) => {
  const person = event.target;
  if (!person.matches("select[data-imessage-create]")) return;
  person.closest("fieldset").querySelector("[data-imessage-new-person]").open =
    person.value === person.dataset.imessageCreate;
});

function enableImageFolders() {
  document.querySelectorAll("[data-folder-controls]").forEach((controls) => {
    const input = controls.querySelector("input[type=file]");
    controls.hidden = !("webkitdirectory" in input && window.fetch);
  });
}

enableImageFolders();

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-match-folder]");
  if (!button || button.disabled) return;
  const section = button.closest("[data-image-staging]");
  const field = section.querySelector("[webkitdirectory]");
  const paths = JSON.parse(section.querySelector("script[type='application/json']").textContent);
  const wanted = new Set(paths);
  const matched = new Map();
  for (const file of field.files) {
    const path = file.webkitRelativePath.split("/").slice(1).join("/");
    if (wanted.has(path)) matched.set(path, file);
  }
  const status = section.querySelector("[data-image-upload-status]");
  if (!matched.size) {
    status.textContent = "No referenced images found in this folder.";
    return;
  }
  const token = section.querySelector("[name=csrfmiddlewaretoken]").value;
  const confirmForm = document.querySelector("input[name=attachment_manifest_sha256]").form;
  const submit = confirmForm.querySelector("button[type=submit]");
  button.disabled = true;
  field.disabled = true;
  submit.disabled = true;
  let done = 0;
  try {
    status.textContent = `Supplying ${matched.size} referenced files…`;
    for (const [path, file] of matched) {
      const body = new FormData();
      body.set("path", path);
      body.set("file", file);
      if (done + 1 === matched.size) body.set("include_state", "1");
      const response = await fetch(section.dataset.uploadUrl, {
        method: "POST",
        headers: { "X-CSRFToken": token, Accept: "application/json" },
        body,
      });
      if (!response.headers.get("content-type")?.includes("application/json")) {
        throw new Error("The upload could not be confirmed. Refresh the review and retry.");
      }
      const state = await response.json();
      if (!response.ok || !state.supplied) throw new Error(state.error || "The upload failed.");
      done += 1;
      if (state.manifest) {
        confirmForm.elements.attachment_manifest_sha256.value = state.manifest;
        status.textContent = `${state.count} of ${wanted.size} referenced files supplied.`;
      }
    }
    for (const item of section.querySelectorAll("[data-image-path]")) {
      if (!matched.has(item.dataset.imagePath)) continue;
      item.querySelector("form")?.remove();
      item.querySelector("p").textContent = `${item.dataset.imagePath} · Supplied`;
    }
  } catch (error) {
    status.textContent = `${done} uploads confirmed. ${error.message} Retry the folder or refresh the review.`;
  } finally {
    button.disabled = false;
    field.disabled = false;
    submit.disabled = false;
  }
});
