window.PandectPage((signal) => {
  "use strict";

  function setupViewer(figure, image, controls) {
    const viewport = figure.querySelector("[data-image-viewer-viewport]");
    const pan = figure.querySelector(".image-viewer-pan");
    const status = controls.querySelector("[data-image-zoom-status]");
    const zoomIn = controls.querySelector('[data-image-zoom="in"]');
    const zoomOut = controls.querySelector('[data-image-zoom="out"]');
    const reset = controls.querySelector('[data-image-zoom="fit"]');
    const levels = [1, 1.5, 2, 3, 4];
    let level = 0;

    const resize = () => {
      if (!level || !image.naturalWidth) return;
      const height = parseFloat(getComputedStyle(viewport).maxHeight);
      const fitWidth = Math.min(
        viewport.clientWidth,
        image.naturalWidth,
        height * image.naturalWidth / image.naturalHeight,
      );
      viewport.style.setProperty("--image-zoom-width", fitWidth * levels[level] + "px");
    };

    function zoom(next) {
      if (next === level || next < 0 || next >= levels.length) return;
      const x = (viewport.scrollLeft + viewport.clientWidth / 2) / viewport.scrollWidth;
      const y = (viewport.scrollTop + viewport.clientHeight / 2) / viewport.scrollHeight;
      level = next;
      viewport.toggleAttribute("data-image-zoomed", level > 0);
      pan.hidden = !level;
      if (level) {
        viewport.tabIndex = 0;
        viewport.setAttribute("aria-describedby", pan.id);
        resize();
        viewport.scrollLeft = viewport.scrollWidth * x - viewport.clientWidth / 2;
        viewport.scrollTop = viewport.scrollHeight * y - viewport.clientHeight / 2;
      } else {
        viewport.removeAttribute("tabindex");
        viewport.removeAttribute("aria-describedby");
        viewport.scrollLeft = 0;
        viewport.scrollTop = 0;
      }
      zoomOut.setAttribute("aria-disabled", String(!level));
      reset.setAttribute("aria-disabled", String(!level));
      zoomIn.setAttribute("aria-disabled", String(level === levels.length - 1));
      status.textContent = level ? levels[level] * 100 + "% of fit" : "Fit";
    }

    zoomIn.addEventListener("click", () => zoom(level + 1), {signal});
    zoomOut.addEventListener("click", () => zoom(level - 1), {signal});
    reset.addEventListener("click", () => zoom(0), {signal});
    viewport.addEventListener("keydown", (event) => {
      if (!level || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      const step = {
        ArrowLeft: [-40, 0], ArrowRight: [40, 0],
        ArrowUp: [0, -40], ArrowDown: [0, 40],
      }[event.key];
      if (!step) return;
      event.preventDefault();
      viewport.scrollBy(...step);
    }, {signal});
    window.addEventListener("resize", resize, {signal});
  }

  document.querySelectorAll("[data-image-preview]").forEach((figure) => {
    const image = figure.querySelector("img");
    const caption = figure.querySelector("figcaption");
    const controls = figure.querySelector("[data-image-viewer-controls]");
    if (controls) setupViewer(figure, image, controls);
    const update = () => {
      image.hidden = !image.naturalWidth;
      if (controls) controls.hidden = image.hidden;
      caption.textContent = image.naturalWidth
        ? (figure.dataset.previewCaption || "Resized preview. Download the original for full detail.")
        : "Image preview unavailable. Download the original to inspect it.";
    };
    image.addEventListener("load", update, {signal});
    image.addEventListener("error", update, {signal});
    if (image.complete) update();
    else caption.textContent = "Loading image preview…";
  });
});
