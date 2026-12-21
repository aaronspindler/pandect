window.PandectPage((signal) => {
  "use strict";
  // One tooltip layer avoids clipping inside scrolling lists and disclosures.
  const tooltip = document.createElement("div");
  tooltip.id = "ui-tooltip";
  tooltip.className = "ui-tooltip";
  tooltip.setAttribute("role", "tooltip");
  tooltip.hidden = true;
  document.body.append(tooltip);
  const navigation = document.querySelector(".case-page .app-navigation");
  const hasSidebar = () => navigation && getComputedStyle(navigation).position === "fixed";
  const tooltipSelector = "[data-tooltip], .leaflet-control-zoom a[title], .leaflet-popup-close-button[aria-label], .leaflet-marker-icon[aria-label]";
  document.querySelectorAll("[data-tooltip]").forEach((control) => control.removeAttribute("title"));
  let tooltipControl = null;
  let tooltipTimer;
  const hideTooltip = () => {
    clearTimeout(tooltipTimer);
    if (tooltipControl) {
      const descriptions = (tooltipControl.getAttribute("aria-describedby") || "").split(/\s+/).filter((id) => id && id !== tooltip.id);
      if (descriptions.length) tooltipControl.setAttribute("aria-describedby", descriptions.join(" "));
      else tooltipControl.removeAttribute("aria-describedby");
    }
    tooltip.hidden = true;
    tooltipControl = null;
  };
  signal.addEventListener("abort", () => { hideTooltip(); tooltip.remove(); }, {once: true});
  const positionTooltip = () => {
    if (!tooltipControl) return;
    const anchor = tooltipControl.getBoundingClientRect();
    if (anchor.bottom <= 0 || anchor.top >= innerHeight || anchor.right <= 0 || anchor.left >= innerWidth) { hideTooltip(); return; }
    const box = tooltip.getBoundingClientRect();
    const rail = hasSidebar() && navigation.contains(tooltipControl);
    const left = rail ? anchor.right + 8 : anchor.left + (anchor.width - box.width) / 2;
    let top = rail ? anchor.top + (anchor.height - box.height) / 2 : anchor.bottom + 8;
    if (!rail && top + box.height > innerHeight - 8) top = anchor.top - box.height - 8;
    tooltip.style.left = `${Math.max(8, Math.min(left, innerWidth - box.width - 8))}px`;
    tooltip.style.top = `${Math.max(8, Math.min(top, innerHeight - box.height - 8))}px`;
  };
  const showTooltip = (control) => {
    clearTimeout(tooltipTimer);
    if (tooltipControl === control) return;
    hideTooltip();
    const label = control.dataset.tooltip || control.getAttribute("aria-label") || control.title;
    if (!label) return;
    // Retain native title tooltips as the no-JavaScript fallback only.
    control.dataset.tooltip = label;
    control.removeAttribute("title");
    tooltipControl = control;
    tooltip.textContent = control.parentElement?.open && control.dataset.tooltipOpen || label;
    tooltip.hidden = false;
    tooltip.style.left = "0px";
    tooltip.style.top = "0px";
    positionTooltip();
    const descriptions = (control.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean);
    control.setAttribute("aria-describedby", [...descriptions, tooltip.id].join(" "));
  };
  const scheduleTooltipHide = () => {
    clearTimeout(tooltipTimer);
    tooltipTimer = setTimeout(hideTooltip, 120);
  };
  document.addEventListener("pointerover", (event) => {
    if (event.pointerType === "touch") return;
    const control = event.target.closest(tooltipSelector);
    if (control) showTooltip(control);
  }, {signal});
  document.addEventListener("pointerout", (event) => {
    if (tooltipControl && tooltipControl.contains(event.target) && !tooltipControl.contains(event.relatedTarget) && tooltipControl !== document.activeElement) scheduleTooltipHide();
  }, {signal});
  document.addEventListener("focusin", (event) => {
    const control = event.target.closest(tooltipSelector);
    if (control) showTooltip(control);
    else hideTooltip();
  }, {signal});
  document.addEventListener("focusout", scheduleTooltipHide, {signal});
  tooltip.addEventListener("pointerenter", () => clearTimeout(tooltipTimer));
  tooltip.addEventListener("pointerleave", scheduleTooltipHide);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !tooltip.hidden) {
      hideTooltip();
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, {signal});
  document.addEventListener("click", hideTooltip, {signal});
  document.addEventListener("scroll", (event) => { if (!tooltip.contains(event.target)) positionTooltip(); }, {capture: true, signal});
  window.addEventListener("resize", positionTooltip, {signal});
  const menu = navigation?.querySelector(".rail-menu");
  if (menu) {
    // Text resizing and zoom can change the layout without a viewport resize.
    let sidebar;
    const syncMenu = () => {
      const current = hasSidebar();
      if (current !== sidebar) menu.open = current;
      sidebar = current;
    };
    syncMenu();
    const observer = new ResizeObserver(syncMenu);
    observer.observe(navigation);
    signal.addEventListener("abort", () => observer.disconnect(), {once:true});
  }
  const disclosures = Array.from(document.querySelectorAll("[data-disclosure]"));
  const isOpenDisclosure = (details) =>
    details.open && details.querySelector(":scope > summary")?.getClientRects().length > 0;
  const closeDisclosure = (details, restoreFocus = false) => {
    details.open = false;
    if (restoreFocus) details.querySelector(":scope > summary")?.focus();
  };
  disclosures.forEach((details) => {
    details.addEventListener("toggle", () => {
      if (isOpenDisclosure(details)) disclosures.forEach((other) => {
        if (other !== details && isOpenDisclosure(other)) closeDisclosure(other);
      });
    }, {signal});
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const open = disclosures.find(isOpenDisclosure);
    if (open) {
      event.preventDefault();
      closeDisclosure(open, true);
    }
  }, {signal});
  function closeOutside(event) {
    if (event.target.closest("dialog[open]")) return;
    // WebKit can move focus to main between pointerdown and a button click.
    if (event.type === "focusin" && !event.target.matches(":focus-visible")) return;
    disclosures.forEach((details) => {
      if (event.type === "focusin" && details.dataset.disclosure !== "overlay") return;
      if (!details.contains(event.target) && isOpenDisclosure(details)) closeDisclosure(details);
    });
  }
  document.addEventListener("pointerdown", closeOutside, {signal});
  document.addEventListener("focusin", closeOutside, {signal});
  const error = document.querySelector("[data-error-summary]");
  for (let parent = error?.parentElement; parent; parent = parent.parentElement) {
    if (parent.tagName === "DETAILS") parent.open = true;
  }
  error?.focus();
  document.addEventListener("click", event => {
    const link = event.target.closest("[data-error-summary] a");
    if (event.defaultPrevented || !link?.hash) return;
    const field = document.getElementById(link.hash.slice(1));
    if (!field) return;
    for (let parent = field.parentElement; parent; parent = parent.parentElement) {
      if (parent.tagName === "DETAILS") parent.open = true;
    }
    field.focus();
  }, {signal});
  const dirtyForms = new Set(document.querySelectorAll("[data-unsaved-form][data-dirty]"));
  document.addEventListener("input", (event) => {
    const form = event.target.closest("[data-unsaved-form]:not([data-evidence-upload])");
    if (form && event.target.name && !form.closest("dialog")) dirtyForms.add(form);
  }, {signal});
  document.addEventListener("submit", (event) => {
    if (!event.defaultPrevented) dirtyForms.delete(event.target);
  }, {signal});
  document.addEventListener("pandect:check-navigation", (event) => {
    if (!dirtyForms.size) return;
    if (window.confirm("Discard your unsaved changes?")) dirtyForms.clear();
    else event.preventDefault();
  }, {signal});
  window.addEventListener("beforeunload", (event) => {
    if (dirtyForms.size) {
      event.preventDefault();
      event.returnValue = "";
    }
  }, {signal});
});
