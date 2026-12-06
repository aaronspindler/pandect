window.PandectPage(signal => {
  "use strict";
  if (!document.getElementById("writing-message-count")) return;
  document.addEventListener("htmx:beforeRequest", ({detail: {target}}) => {
    if (target?.id === "writing-message-count") target.textContent = "Updating message count…";
  }, {signal});
  document.addEventListener("htmx:beforeSwap", event => {
    const {target, xhr} = event.detail;
    if (target?.id !== "writing-message-count") return;
    const session = window.PandectPrivateSession;
    if ([401, 403, 404].includes(xhr.status)) {
      session.clearPrivatePage();
      event.preventDefault();
    } else if (xhr.status === 200 && !session.matches(xhr.getResponseHeader("X-Pandect-Session"))) {
      event.preventDefault();
    }
  }, {signal});
  function writingCountUnavailable({detail: {target}}) {
    if (target?.id === "writing-message-count" && target.isConnected) {
      target.textContent = "Message count unavailable. You can still start analysis.";
    }
  }
  document.addEventListener("htmx:afterRequest", event => {
    const {xhr, failed} = event.detail;
    if (failed && xhr.status !== 0) writingCountUnavailable(event);
  }, {signal});
  document.addEventListener("htmx:sendError", writingCountUnavailable, {signal});
  document.addEventListener("htmx:timeout", writingCountUnavailable, {signal});
});
