// The browser only filters the public tools in the selected evidence family.
(() => {
  const search = document.querySelector(".catalogue-search");
  const input = search.querySelector("input");
  const status = document.querySelector(".catalogue-count strong");
  const sections = document.querySelectorAll(".catalogue-section");

  function filterTools() {
    const query = input.value.trim().toLowerCase();
    let count = 0;
    for (const section of sections) {
      const start = count;
      for (const method of section.querySelectorAll(".catalogue-method")) {
        const text = method.querySelector("h3").textContent + " " + method.querySelector("p").textContent;
        method.hidden = !text.toLowerCase().includes(query);
        if (!method.hidden) count++;
      }
      section.hidden = count === start;
      const shortcut = document.querySelector(`.jump-links a[href="#${section.id}"]`);
      if (shortcut) shortcut.hidden = section.hidden;
    }
    status.textContent = count ? `${count} tool${count === 1 ? "" : "s"}` : "No matching tools. Try another name.";
  }

  search.hidden = false;
  input.addEventListener("input", filterTools);
  window.addEventListener("pageshow", filterTools);
  window.addEventListener("hashchange", () => {
    const target = document.querySelector(":target");
    if (target?.closest(".catalogue-section") && target.closest("[hidden]")) {
      input.value = "";
      filterTools();
      target.scrollIntoView();
    }
  });
})();
