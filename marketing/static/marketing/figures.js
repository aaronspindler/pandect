(() => {
  const viewer = document.querySelector(".figure-viewer");
  if (!viewer || typeof viewer.showModal !== "function") return;

  const title = viewer.querySelector("h2");
  const scroll = viewer.querySelector(".viewer-scroll");
  const image = scroll.querySelector("img");
  const help = viewer.querySelector("#viewer-help");
  let opener;

  function show(link) {
    const example = link.closest(".interface-example");
    const original = example?.querySelector(".interface-image");
    const disclosure = link.closest("details");
    if (disclosure) disclosure.open = true;
    opener = link;
    title.textContent = link.dataset.title || example.querySelector("h2, h3").textContent;
    image.src = link.href;
    image.alt = original?.alt || link.dataset.alt;
    image.width = Number(original?.getAttribute("width") || link.dataset.width);
    image.height = Number(original?.getAttribute("height") || link.dataset.height);
    viewer.showModal();
    scroll.scrollTo(0, 0);
    help.hidden = scroll.scrollWidth <= scroll.clientWidth && scroll.scrollHeight <= scroll.clientHeight;
  }

  for (const link of document.querySelectorAll("[data-enlarge]")) {
    link.setAttribute("aria-haspopup", "dialog");
    link.addEventListener("click", event => {
      if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      history.pushState({ ...history.state, marketingImage: link.closest("section").id }, "");
      show(link);
    });
  }

  viewer.addEventListener("close", () => {
    if (history.state?.marketingImage) history.back();
  });

  function restoreViewer() {
    const link = document.getElementById(history.state?.marketingImage)?.querySelector("[data-enlarge]");
    if (link && !viewer.open) show(link);
    else if (!link && opener) {
      if (viewer.open) viewer.close();
      const returnLink = opener;
      opener = null;
      requestAnimationFrame(() => returnLink.focus({ preventScroll: true }));
    }
  }

  window.addEventListener("popstate", restoreViewer);
  restoreViewer();
})();
