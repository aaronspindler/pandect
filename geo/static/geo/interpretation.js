(() => {
  "use strict";
  const form = document.getElementById("interpretation");
  if (!form) return;
  const {time_basis: basis, time_start: start} = form.elements;
  const times = form.querySelector("[data-time-fields]");
  const references = form.querySelector("[data-relative-fields]");
  function update() {
    const relative = basis.value === "anchored_relative";
    times.hidden = basis.value === "unresolved" && !start.value && !form.elements.time_end.value;
    references.hidden = !relative && !form.elements.reference_source.value && !form.elements.reference_quote.value;
    if (relative) references.open = true;
    start.required = basis.value !== "unresolved";
    form.elements.reference_source.required = relative;
    form.elements.reference_quote.required = relative;
  }
  basis.addEventListener("change", update);
  update();
})();
