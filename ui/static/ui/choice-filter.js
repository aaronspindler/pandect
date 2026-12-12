window.PandectPage((signal) => {
  "use strict";
  function mount(root) {
    for (const select of root.querySelectorAll(".field > select[id], .evidence-filter-field > select[id]")) {
      if (!document.getElementById(select.id + "-search")) enhance(select);
    }
  }
  mount(document);
  document.addEventListener("htmx:afterSwap", event => mount(event.target), {signal});

  function enhance(select) {
    if (select.multiple || select.disabled || select.options.length <= 20 || select.querySelector("optgroup")) return;
    const isZone = select.name === "timezone" || select.name === "reporting_timezone";
    const caption = select.labels[0]?.textContent.trim();
    if (!caption) return;
    const options = [...select.options];
    const search = document.createElement("input");
    search.type = "search";
    search.id = select.id + "-search";
    search.autocomplete = "off";
    const label = document.createElement("label");
    label.htmlFor = search.id;
    label.textContent = isZone ? "Find a timezone by city or region" : "Filter choices for " + caption;
    const example = document.createElement("p");
    example.className = "help-text";
    example.setAttribute("aria-live", "polite");
    const device = isZone && Intl.DateTimeFormat().resolvedOptions().timeZone;
    function preview() {
      if (!isZone) {
        example.textContent = "";
        return;
      }
      const zone = select.value || (select.name === "timezone" ? device : "UTC");
      try {
        const now = new Intl.DateTimeFormat(undefined, {
          timeZone: zone, dateStyle: "medium", timeStyle: "short",
        }).format(new Date());
        example.textContent = "Now in " + zone + " · " + now;
      } catch {
        example.textContent = "This browser cannot preview the selected timezone.";
      }
    }
    const field = select.parentElement;
    if (isZone) {
      const controls = document.createElement("div");
      controls.className = "field";
      controls.append(label, search);
      field.before(controls);
    } else {
      label.className = "visually-hidden";
      search.placeholder = "Filter choices";
      select.before(label, search);
    }
    field.append(example);
    function filter() {
      const term = search.value.toLowerCase().trim().replaceAll("_", " ");
      const value = select.value;
      const matches = new Set(options.filter(option => option.text.toLowerCase().replaceAll("_", " ").includes(term)));
      select.replaceChildren(...options.filter(option => matches.has(option) || option.value === value || !option.value));
      select.value = value;
      if (term) example.textContent = matches.size + (matches.size === 1 ? " match. " : " matches. ") + "Your selection is unchanged.";
      else preview();
    }
    search.addEventListener("input", filter, {signal});
    search.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        select.focus();
      }
    }, {signal});
    select.addEventListener("change", () => {
      if (!search.value && !isZone) return;
      search.value = "";
      filter();
    }, {signal});
    select.form?.addEventListener("reset", () => {
      search.value = "";
      select.replaceChildren(...options);
      queueMicrotask(preview);
    }, {signal});
    if (device && options.some(option => option.value === device)) {
      const use = document.createElement("button");
      use.type = "button";
      use.className = "button button-secondary";
      use.textContent = "Use device timezone · " + device;
      use.addEventListener("click", () => {
        search.value = "";
        filter();
        select.value = device;
        select.dispatchEvent(new Event("input", {bubbles:true}));
        select.dispatchEvent(new Event("change", {bubbles:true}));
        select.focus();
      }, {signal});
      field.append(use);
    }
    preview();
  }
});
