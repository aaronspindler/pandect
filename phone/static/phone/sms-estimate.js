// The estimator has no submit action, storage or network client.
(() => {
  "use strict";
  if (!window.Intl?.Segmenter || !window.BigInt) return;

  const field = name => document.getElementById("sms-" + name);
  const route = field("route");
  const draft = field("message");
  const names = field("names");
  const link = field("link");
  const rate = field("rate");
  const currency = field("currency");
  const source = field("source");
  const total = field("total");
  const rows = field("rows");

  const basic = new Set("@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà");
  const extended = new Set("\f^{}\\[~]|€");
  const characters = new Intl.Segmenter("en", {granularity: "grapheme"});

  function estimate(text) {
    const chars = Array.from(text);
    const first = chars.find(c => !basic.has(c) && !extended.has(c));
    // Once Unicode is needed even a GSM escape like "[" takes one UTF-16 unit.
    const widths = first
      ? Array.from(characters.segment(text), item => item.segment.length)
      : chars.map(c => extended.has(c) ? 2 : 1);
    const units = widths.reduce((sum, n) => sum + n, 0);
    const limit = first ? 700 : 1600;
    if (units > limit) return {error: "exceeds the " + limit + "-unit estimate limit."};
    const single = first ? 70 : 160;
    const multipart = (first ? 67 : 153) - (route.value === "toll-free" ? 1 : 0);
    const capacity = units <= single ? single : multipart;
    const parts = [0];
    for (const width of widths) {
      if (width > capacity) return {error: "has a combined character too long for a segment."};
      if (parts.at(-1) + width > capacity) parts.push(0);
      parts[parts.length - 1] += width;
    }
    const encoding = first ? "Unicode" : "GSM-7";
    const length = encoding + " · " + units + (units === 1 ? " unit" : " units");
    const detail = parts.length > 1 ? " · " + parts.join(" + ") : " · " + (capacity - units) + " left";
    const reason = first
      ? "Character " + (chars.indexOf(first) + 1) + " (“" + first + "”, U+" +
        first.codePointAt(0).toString(16).toUpperCase().padStart(4, "0") + ") switches the whole message to Unicode."
      : units > text.length ? "GSM-7 extension characters count twice." : "";
    return {segments: parts.length, length: length + detail, reason};
  }

  // Keep the supplied decimal precision, including fractional cents.
  function price() {
    const amount = rate.value.trim();
    const code = currency.value.trim();
    const validAmount = /^(?:[0-9]{1,8}(?:\.[0-9]{1,8})?|\.[0-9]{1,8})$/.test(amount);
    const validCode = /^[A-Za-z]{3}$/.test(code);
    const error = field("rate-error");
    source.parentElement.hidden = !amount;
    rate.setAttribute("aria-invalid", Boolean(amount && !validAmount));
    currency.setAttribute("aria-invalid", Boolean(amount && !validCode));
    error.hidden = !amount || (validAmount && validCode);
    error.textContent = error.hidden ? "" : !validAmount
      ? "Enter a nonnegative rate with up to eight digits on each side of the decimal point."
      : "Enter a three-letter currency code, such as CAD.";
    if (!amount || !error.hidden) return () => "Cost unavailable";
    const [whole, fraction = ""] = amount.split(".");
    const places = Math.max(2, fraction.length);
    const value = BigInt(whole + fraction.padEnd(places, "0"));
    return count => {
      const digits = (value * BigInt(count)).toString().padStart(places + 1, "0");
      return code.toUpperCase() + " " + digits.slice(0, -places) + "." + digits.slice(-places);
    };
  }

  function summary(count, cost) {
    return count + (count === 1 ? " segment" : " segments") + " · " + cost(count);
  }

  function reviewed() {
    const checked = rows.querySelectorAll("input:checked");
    const count = Array.from(checked).reduce((sum, input) => sum + Number(input.value), 0);
    total.textContent = checked.length + " of " + rows.children.length + " reviewed" +
      (checked.length ? " · " + summary(count, price()) : "");
  }

  function update() {
    const body = draft.value;
    const personal = body.includes("{name}");
    const linked = body.includes("{link}");
    names.parentElement.hidden = !personal;
    link.parentElement.hidden = !linked;
    rows.replaceChildren();
    field("heading").textContent = "Estimated cost";
    field("review").hidden = true;
    field("pricing").textContent = "";
    const cost = price();
    if (!body.trim()) return "Enter a message to see its length and cost.";
    if (route.value === "unknown") return "This sender or route is unsupported. Choose a documented route.";
    // Both placeholders take six code units and need a nonempty replacement.
    if (body.length > 6 * 1600 || (linked && link.value.length > 1600)) return "The message exceeds the estimate limit.";
    if (personal && names.value.length > 2420) return "Use up to 20 names of 120 characters each.";
    const recipients = personal ? names.value.split("\n") : [""];
    if (personal && (recipients.length > 20 || recipients.some(name => !name.trim() || name.length > 120))) {
      return "Enter one name on each line, up to 20 names of 120 characters each.";
    }
    if (linked && (!link.value || /\s/.test(link.value))) return "Enter the final link without spaces or line breaks.";
    const batch = recipients.length > 1;
    const output = document.createDocumentFragment();
    for (const [index, name] of recipients.entries()) {
      // Replace once so replacement text (including $ and braces) stays literal.
      const text = body.replace(/\{(name|link)\}/g, (_, key) => key === "name" ? name : link.value);
      const label = "Message " + (index + 1);
      if (text.length > 1600) return label + " exceeds the 1600-unit estimate limit.";
      const result = estimate(text);
      if (result.error) return label + " " + result.error;
      const row = field("row").content.cloneNode(true);
      const amount = summary(result.segments, cost);
      row.querySelector("h3").textContent = batch ? label + " · " + amount : "Final text";
      row.querySelector(".sms-length").textContent = result.length;
      row.querySelector(".sms-reason").textContent = result.reason;
      row.querySelector(".sms-copy").textContent = text;
      row.querySelector("label").hidden = !batch;
      row.querySelector("input").value = result.segments;
      row.querySelector("span").textContent = "Reviewed message " + (index + 1);
      output.append(row);
      if (!batch) {
        total.textContent = amount;
        const length = document.createElement("span");
        length.className = "sr-only";
        length.textContent = " · " + result.length;
        total.append(length);
      }
    }
    rows.append(output);
    if (rate.value.trim() && field("rate-error").hidden) {
      field("pricing").textContent = cost(1) + " per segment · " + (source.value.trim() || "Rate entered by you");
    }
    if (batch) {
      field("heading").textContent = "Reviewed total";
      field("review").hidden = false;
      reviewed();
    }
  }

  function refresh() {
    const help = update();
    if (help) total.textContent = help;
  }

  function clear() {
    for (const input of [draft, names, link, rate, currency, source]) input.value = "";
    route.selectedIndex = 0;
    // A session change may have already removed this page before pagehide.
    if (draft.isConnected) refresh();
  }

  field("inputs").addEventListener("input", event => {
    if (event.target === route) rate.value = source.value = "";
    refresh();
  });
  rows.addEventListener("change", reviewed);
  field("clear").addEventListener("click", () => {
    clear();
    draft.focus();
  });
  document.addEventListener("pandect:access-lost", clear);
  window.addEventListener("pagehide", clear);
  clear();
  field("fallback").hidden = true;
  field("limits").open = false;
  field("estimator").hidden = field("clear").hidden = false;
})();
