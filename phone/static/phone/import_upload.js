// Each importer knows which rejections allow the batch to continue with the next file.
window.PandectPhoneImport = function (signal, fileRejected) {
  "use strict";

  async function requestJSON(url, {body, token} = {}) {
    const deadline = new AbortController();
    // Retain the combined signal through body parsing, including in WebKit.
    const requestSignal = AbortSignal.any([signal, deadline.signal]);
    const timer = setTimeout(() => deadline.abort(), body ? 180000 : 10000);
    let response, result;
    try {
      response = await fetch(url, {
        method: body ? "POST" : "GET",
        headers: {Accept: "application/json", ...(token && {"X-CSRFToken": token})},
        cache: "no-store",
        redirect: "manual",
        body,
        signal: requestSignal,
      });
      requestSignal.throwIfAborted();
      const session = window.PandectPrivateSession;
      if (session.clearIfAccessDenied(response) ||
          (response.ok && !session.matches(response.headers.get("X-Pandect-Session")))) {
        throw new Error("Case access is unavailable.");
      }
      if (response.headers.get("content-type")?.includes("application/json")) {
        result = await response.json();
        requestSignal.throwIfAborted();
      }
    } catch (error) {
      if (signal.aborted) throw error;
      throw new Error(deadline.signal.aborted
        ? "The request timed out. Retry to continue."
        : "The connection was interrupted. Retry to continue.");
    } finally {
      clearTimeout(timer);
    }
    if (!response.ok || !result) {
      const message = response.status === 413
        ? "The file exceeds the upload limit."
        : "The upload could not be confirmed. Retry to continue.";
      const error = new Error(result?.error || message);
      error.fileRejected = fileRejected(response.status, result?.code);
      throw error;
    }
    return result;
  }

  function addError(list, label, error) {
    if (list.children.length >= 10) return;
    const item = document.createElement("li");
    item.textContent = label ? `${label} — ${error.message}` : error.message;
    list.append(item);
    list.hidden = false;
  }

  return {requestJSON, addError};
};
