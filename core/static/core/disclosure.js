// The unnamed controls live outside the submission form. No storage or remote search.
(() => {
  "use strict";
  const panel = document.querySelector("[data-disclosure-check]");
  const form = document.querySelector("[data-disclosure-form]");
  if (!panel || !form || !window.PandectPrivateSession) return;
  const terms = panel.querySelector("textarea");
  const status = panel.querySelector("[role=status]");
  const results = panel.querySelector("ul");
  const approval = panel.querySelector("[data-check-approval]");
  const confirmed = approval.querySelector("input");
  const packet = form.hasAttribute("data-packet-form");
  const labels = {
    title: "title", cutoff: "evidence cutoff", conclusion: "interpretation", questions: "open questions",
    number: "number", kind: "role", date: "date", wording: "wording", citation: "source citation",
    excerpt: "excerpt", include_checksum: "source checksum"
  };
  const preview = () => document.querySelector(".packet-preview");
  const words = value => value.normalize("NFKC").toLowerCase()
    .replace(/\p{Cf}/gu, "").replace(/[^\p{L}\p{N}\p{M}]+/gu, " ").trim();

  // Group repeated displays by their editor field, even when the preparer
  // has numbered the exhibits in a different order from the source picker.
  function fields(copy) {
    const groups = new Map();
    const numbers = new Map();
    for (const row of form.querySelectorAll("[data-editor-prefix]")) {
      numbers.set(row.dataset.exhibit, row.dataset.editorPrefix);
    }
    function add(key, number, text, node) {
      if (!text) return;
      const prefix = number ? (numbers.get(number) || "exhibit-" + number) + "-" : "";
      const name = prefix + key;
      if (!groups.has(name)) {
        let label = labels[key] || key;
        if (number) label = (packet && !copy ? "selected source " : "Exhibit ") + number + " " + label;
        else if (key === "title") label = packet ? "packet title" : "brief title";
        groups.set(name, {name, key, label, node, values: [], hits: 0, lines: new Set()});
      }
      groups.get(name).values.push(words(text));
    }

    if (!copy) {
      for (const field of form.elements) {
        const match = /^(?:exhibit-(\d+)-)?(\w+)$/.exec(field.name);
        if (!match || !Object.hasOwn(labels, match[2]) || field.type === "hidden") continue;
        const row = field.closest("fieldset");
        if (row?.querySelector("[name$='-remove']:checked")) continue;
        let text = field.value;
        if (field.tagName === "SELECT") text = field.selectedOptions[0]?.text;
        if (field.type === "checkbox") text = field.checked && row.dataset.checksum;
        // An unfinished draft may contain duplicate numbers. Use the source slot.
        add(match[2], match[1], text, field);
      }
      return groups;
    }

    for (const node of copy.querySelectorAll("[data-copy]")) {
      const number = node.closest("[data-exhibit]")?.dataset.exhibit;
      add(node.dataset.copy, number, node.textContent, node);
      const time = node.querySelector("time");
      if (time) add("date", number, time.dateTime, node);
      // The same title also appears in the offline browser tab.
      if (node.dataset.copy === "title" && !number) add("title", null, node.textContent, node);
    }
    const fixed = copy.cloneNode(true);
    fixed.querySelectorAll("[data-copy], #brief-preview").forEach(node => node.remove());
    add("Packet labels and revision", null, fixed.textContent, copy);

    // The schedule formats have identical columns and values, apart from the
    // visible CSV safety prefix. Check each row once and label fixed text.
    const json = document.querySelector('[data-schedule="json"]');
    if (json) {
      const rows = JSON.parse(json.textContent);
      const keys = {role: "kind", source_sha256: "include_checksum"};
      for (const row of rows) {
        add("title", null, row.brief_title, json);
        add("cutoff", null, row.cutoff, json);
        for (const key of ["title", "role", "date", "wording", "excerpt", "citation", "source_sha256"]) {
          add(keys[key] || key, String(row.number), row[key], json);
        }
      }
      const csv = document.querySelector('[data-schedule="csv"]');
      const prefix = csv.textContent.includes('"Text · ') ? "Text" : "";
      add("Schedule labels and numbering", null,
        [Object.keys(rows[0]).join(" "), rows[0].schema, rows[0].revision, ...rows.map(row => row.number), prefix].join(" "), json);
    }
    return groups;
  }

  function findMatches(groups, phrases) {
    const editable = [...groups.values()].filter(group =>
      ["title", "citation", "excerpt", "conclusion", "questions"].includes(group.key)
    );
    for (const group of groups.values()) {
      for (const value of group.values) {
        const line = " " + value + " ";
        for (const [phrase, lineNumber] of phrases) {
          let start = 0;
          while ((start = line.indexOf(" " + phrase + " ", start)) !== -1) {
            group.hits++;
            group.lines.add(lineNumber);
            start += phrase.length + 1;
          }
        }
      }
    }
    // A name split between two fields can survive checking each one alone.
    for (const [phrase, lineNumber] of phrases) {
      for (let at = phrase.indexOf(" "); at >= 0; at = phrase.indexOf(" ", at + 1)) {
        const left = phrase.slice(0, at);
        const right = phrase.slice(at + 1);
        const before = editable.filter(group => group.values.some(v => v === left || v.endsWith(" " + left)));
        const after = editable.filter(group => group.values.some(v => v === right || v.startsWith(right + " ")));
        for (const a of before) for (const b of after) {
          if (a === b) continue;
          a.split = b.split = true;
          a.lines.add(lineNumber);
          b.lines.add(lineNumber);
        }
      }
    }
    return [...groups.values()].filter(group => group.hits || group.split);
  }

  function focus(node) {
    const details = node.closest("details");
    if (details) details.open = true;
    if (node.tabIndex < 0) node.tabIndex = -1;
    node.focus();
    node.scrollIntoView({block: "center"});
  }

  function warning(group, copy) {
    const row = document.createElement("li");
    const revise = document.querySelector("[data-revise-brief]");
    const editable = Object.hasOwn(labels, group.key) && (packet || group.key !== "number");
    const link = copy && editable && revise;
    const button = document.createElement(link ? "a" : "button");
    button.className = "button button-secondary";
    const action = editable && (!copy || packet || revise) ? "Edit " : "Inspect ";
    button.textContent = action + group.label;
    if (link) {
      button.href = link.href + "#id_" + group.name;
    } else {
      button.type = "button";
      button.addEventListener("click", () => {
        if (copy && packet && editable) changeStep("edit", group.name);
        else focus(group.node);
      });
    }
    row.append(button);
    if (group.hits) row.append(" · " + group.hits + (group.hits === 1 ? " match" : " matches"));
    if (group.split) row.append(" · Possible split across fields");
    row.append(" · List " + (group.lines.size === 1 ? "line " : "lines ") + [...group.lines].join(", "));
    return row;
  }

  let snapshot;
  function check() {
    const copy = preview();
    results.replaceChildren();
    approval.hidden = true;
    status.textContent = "";
    if (!terms.value.trim()) {
      confirmed.checked = false;
      snapshot = null;
      return true;
    }
    const lines = terms.value.length <= 2500 ? terms.value.split(/\r?\n/) : [];
    const phrases = new Map();
    if (lines.length <= 20) {
      lines.forEach((line, index) => {
        const phrase = words(line);
        if (line.trim() && !phrases.has(phrase)) phrases.set(phrase, index + 1);
      });
    }
    if (!phrases.size || lines.some(line => line.length > 120) || phrases.has("")) {
      status.textContent = "Check unavailable. Use up to 20 lines of 120 characters, with a letter or number on each line.";
      confirmed.checked = false;
      return false;
    }
    try {
      const groups = fields(copy);
      const state = JSON.stringify([terms.value, ...[...groups.values()].map(group => group.values)]);
      if (state !== snapshot) confirmed.checked = false;
      snapshot = state;
      const matches = findMatches(groups, phrases);
      for (const group of matches) results.append(warning(group, copy));
      const summary = matches.length ? "Check the fields below." : "No matching words found.";
      status.textContent = summary + (copy
        ? " Review all disclosure text before continuing."
        : " Preview the copy to check repeated fields and generated text.");
      approval.hidden = !copy;
      return !copy || confirmed.checked;
    } catch {
      status.textContent = "Check unavailable. Clear the terms to continue with manual review.";
      confirmed.checked = false;
      return false;
    }
  }

  // When the list is in use, keep it outside the server-rendered step.
  // The server still validates the original forms and signs the exact preview.
  async function changeStep(action, field) {
    if (form.inert) return;
    const body = new FormData(form);
    body.set("action", action);
    form.inert = true;
    try {
      const session = window.PandectPrivateSession;
      const response = await fetch(location.href, {
        method: "POST", body, cache: "no-store", redirect: "manual",
        signal: AbortSignal.timeout(15000),
      });
      if (session.clearIfAccessDenied(response)) return;
      if (!response.ok && response.status !== 409) throw new Error();
      if (!session.matches(response.headers.get("X-Pandect-Session"))) return;
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const role = page.querySelector("script[data-case-role]")?.dataset.caseRole;
      if (!form.isConnected || !session.checkRole(role)) return;
      const incoming = page.querySelector("[data-packet-form]");
      const heading = page.querySelector("[data-step-heading]");
      const unavailable = page.querySelector("[data-packet-unavailable]");
      if (!heading || (!incoming && !unavailable)) throw new Error();
      document.querySelector("[data-step-heading]").replaceWith(heading);
      if (unavailable) {
        clear();
        panel.hidden = true;
        form.replaceWith(unavailable);
        focus(unavailable.querySelector("[role=alert]"));
        return;
      }
      form.replaceChildren(...incoming.childNodes);
      form.inert = false;
      confirmed.checked = false;
      check();
      const target = field && form.elements.namedItem(field);
      focus(form.querySelector("[data-error-summary]") || target || heading.querySelector("h1"));
    } catch {
      panel.open = true;
      status.textContent = "Could not reopen this selection. Check access and availability or retry.";
      focus(status);
    } finally {
      form.inert = false;
    }
  }

  function clear() {
    terms.value = "";
    check();
  }

  form.addEventListener("submit", event => {
    if (!terms.value.trim()) return;
    const action = event.submitter?.value;
    if (packet && ["preview", "edit"].includes(action)) {
      event.preventDefault();
      changeStep(action);
    } else if (preview() && !check()) {
      event.preventDefault();
      panel.open = true;
      focus(approval.hidden ? terms : confirmed);
    }
  });
  panel.querySelector("[data-clear-terms]").addEventListener("click", () => {
    clear();
    terms.focus();
  });
  form.addEventListener("input", check);
  terms.addEventListener("input", check);
  document.addEventListener("pandect:access-lost", clear);
  window.addEventListener("pagehide", clear);
  clear();
  document.querySelector("[data-check-fallback]").hidden = true;
  panel.hidden = false;
})();
