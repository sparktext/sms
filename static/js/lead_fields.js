// Lead information: click-to-edit, search, show empty fields (was inline in contacts/partials/custom_fields_layout.html)
(function () {
  const root = document.getElementById("cfLayout");
  if (!root) return;
  const rows = Array.from(root.querySelectorAll("[data-cf-row]"));
  const search = document.getElementById("cfSearch");
  const toggle = document.getElementById("cfToggleEmpty");
  const noMatch = document.getElementById("cfNoMatch");
  const nothing = document.getElementById("cfNothing");
  const form = root.closest("form");
  let showEmpty = false;
  try { showEmpty = localStorage.getItem("cfShowEmpty") === "yes"; } catch (_) {}

  const sections = Array.from(root.querySelectorAll("[data-cf-section]")).map((el) => ({
    el, cards: Array.from(el.querySelectorAll("[data-cf-card]")).map((card) => ({
      el: card, rows: Array.from(card.querySelectorAll("[data-cf-row]")) })) }));

  // Whether a row shows, worked out from its attributes (mirrors the CSS rules above) instead of asking the
  // browser for computed styles, which on a lead with hundreds of fields made the page re-layout again and again
  const shown = (row) => !row.hasAttribute("data-hidden") && (showEmpty || !row.hasAttribute("data-empty") ||
    row.hasAttribute("data-match") || row.hasAttribute("data-editing") || row.hasAttribute("data-changed"));

  // Cards and sections with nothing visible are hidden too; a search opens the sections it matches in
  function apply() {
    const q = (search ? search.value : "").trim().toLowerCase();
    root.toggleAttribute("data-show-empty", showEmpty);
    let matches = 0, anyShown = false;
    rows.forEach((row) => {
      const hit = !!q && row.dataset.search.includes(q);
      row.toggleAttribute("data-match", hit);
      row.toggleAttribute("data-hidden", !!q && !hit);
      if (hit) matches += 1;
    });
    sections.forEach((sec) => {
      let secAny = false;
      sec.cards.forEach((card) => {
        const any = card.rows.some(shown);
        card.el.style.display = any ? "block" : "none";
        secAny = secAny || any;
      });
      sec.el.style.display = secAny ? "block" : "none";
      if (q && secAny) sec.el.open = true;
      anyShown = anyShown || secAny;
    });
    if (noMatch) {
      noMatch.classList.toggle("hidden", !q || matches > 0);
      noMatch.textContent = `No field matches "${search.value.trim()}"`;
    }
    if (nothing) nothing.classList.toggle("hidden", anyShown || !!q);
    if (toggle) {
      toggle.textContent = showEmpty ? "Hide empty fields" : "Show empty fields";
      toggle.setAttribute("aria-pressed", showEmpty ? "true" : "false");
    }
  }

  // ---- click a value to change it --------------------------------------------------------------
  const inputOf = (row) => row.querySelector(".cf-input");

  function open(row) {
    const input = inputOf(row);
    if (!input) return;
    row.setAttribute("data-editing", "");
    input.focus();
    input.select();
  }

  function close(row, undo) {
    const input = inputOf(row);
    if (undo) input.value = input.defaultValue;
    row.removeAttribute("data-editing");
    const changed = input.value.trim() !== input.defaultValue.trim();
    row.toggleAttribute("data-changed", changed);
    row.toggleAttribute("data-empty", !input.value.trim());
    if (changed) {
      // show what was typed (the saved page shows it formatted again)
      const text = row.querySelector(".cf-text");
      text.textContent = input.value.trim() || "—";
      text.classList.toggle("cf-dash", !input.value.trim());
    } else if (row.dataset.original !== undefined) {
      row.querySelector(".cf-text").innerHTML = row.dataset.original;
    }
    input.dispatchEvent(new Event("input", { bubbles: true }));   // the save bar recounts
    apply();
  }

  rows.forEach((row) => {
    const text = row.querySelector(".cf-text");
    if (text) row.dataset.original = text.innerHTML;
  });

  root.addEventListener("click", (e) => {
    const edit = e.target.closest("[data-cf-edit], label[for^='cf_']");
    if (edit) { e.preventDefault(); open(edit.closest("[data-cf-row]")); return; }
    const go = e.target.closest("[data-cf-goto]");
    if (go && form) {
      const name = go.dataset.cfGoto === "name" ? "first_name" : go.dataset.cfGoto;
      const target = form.elements[name];
      if (target) { target.scrollIntoView({ behavior: "smooth", block: "center" }); target.focus({ preventScroll: true }); }
    }
  });
  root.addEventListener("keydown", (e) => {
    const input = e.target.closest(".cf-input");
    if (!input) return;
    if (e.key === "Enter") { e.preventDefault(); close(input.closest("[data-cf-row]"), false); }
    if (e.key === "Escape") { e.preventDefault(); close(input.closest("[data-cf-row]"), true); }
  });
  root.addEventListener("focusout", (e) => {
    const input = e.target.closest(".cf-input");
    if (input && input.closest("[data-cf-row]").hasAttribute("data-editing")) close(input.closest("[data-cf-row]"), false);
  });

  if (toggle) toggle.addEventListener("click", () => {
    showEmpty = !showEmpty;
    try { localStorage.setItem("cfShowEmpty", showEmpty ? "yes" : "no"); } catch (_) {}
    apply();
  });
  if (search) {
    search.addEventListener("input", apply);
    search.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { search.value = ""; apply(); }
      if (e.key === "Enter") e.preventDefault();          // never submit the contact form from here
    });
  }
  // Discard in the save bar resets the form: put every value back as it was
  if (form) form.addEventListener("reset", () => setTimeout(() => {
    rows.forEach((row) => {
      row.removeAttribute("data-editing");
      row.removeAttribute("data-changed");
      row.toggleAttribute("data-empty", row.dataset.initEmpty === "1");
      const text = row.querySelector(".cf-text");
      if (text && row.dataset.original !== undefined) text.innerHTML = row.dataset.original;
    });
    apply();
  }, 0));
  apply();
})();
