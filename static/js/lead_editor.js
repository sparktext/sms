// Lead details editor (was inline in contacts/partials/lead_editor.html)
(function () {
  const root = document.getElementById("leadDetails");
  if (!root) return;
  const search = document.getElementById("leadSearch");
  const clearBtn = document.getElementById("leadSearchClear");
  const kbd = document.getElementById("leadSearchKbd");
  const info = document.getElementById("leadSearchInfo");
  const toggle = document.getElementById("leadToggleEmpty");
  const unsaved = document.getElementById("leadUnsaved");
  const rows = Array.from(root.querySelectorAll("[data-lead-row]"));
  let hideEmpty = false;
  try { hideEmpty = localStorage.getItem("leadHideEmpty") === "yes"; } catch (_) {}

  const show = (el, on) => { el.style.display = on ? "" : "none"; };

  // One pass decides what's visible: search matches always show (even empty ones), otherwise the empty toggle applies
  const inputsOf = (row) => Array.from(row.querySelectorAll("input[data-original]"));
  const rowText = (row) => inputsOf(row).map((i) => i.value.trim()).join(" ").trim();
  const emptyRows = () => rows.filter((r) => rowText(r) === "").length;

  // One pass decides what's visible: search matches always show (even empty ones), otherwise the empty toggle applies
  function apply() {
    const q = (search ? search.value : "").trim().toLowerCase();
    let matches = 0;
    rows.forEach((row) => {
      const value = rowText(row);
      // a row matches by its label or any of its values; a title match (e.g. "toyota") shows that whole box
      const hit = !!q && (row.dataset.label.includes(q) || value.toLowerCase().includes(q));
      const inCard = !!q && (row.closest("[data-lead-card]").dataset.title || "").includes(q);
      row.toggleAttribute("data-match", hit);
      show(row, q ? (hit || inCard) : (!hideEmpty || value !== ""));
      if (hit || inCard) matches += 1;
    });
    root.querySelectorAll("[data-col-title]").forEach((th) => th.toggleAttribute("data-match", !!q && th.dataset.colTitle.includes(q)));
    root.querySelectorAll("[data-lead-card]").forEach((card) => {
      show(card, Array.from(card.querySelectorAll("[data-lead-row]")).some((r) => r.style.display !== "none"));
    });
    root.querySelectorAll("[data-lead-section]").forEach((sec) => {
      const any = Array.from(sec.querySelectorAll("[data-lead-card]")).some((c) => c.style.display !== "none");
      show(sec, any);
      if (q && any) sec.open = true;
    });
    if (info) {
      info.classList.toggle("hidden", !q);
      info.textContent = matches ? `${matches} matching field${matches === 1 ? "" : "s"}` : `Nothing matches "${search.value.trim()}"`;
    }
    if (clearBtn) clearBtn.classList.toggle("hidden", !q);
    if (kbd) kbd.classList.toggle("hidden", !!q);
    if (toggle) {
      const n = emptyRows();
      toggle.style.display = n ? "" : "none";
      toggle.textContent = (hideEmpty ? "Show " : "Hide ") + n + " empty";
      toggle.setAttribute("aria-pressed", hideEmpty ? "true" : "false");
    }
  }

  // Edited values are highlighted (per value) and counted, so it's clear what Save Changes will write
  function refreshUnsaved() {
    let changed = 0;
    root.querySelectorAll("input[data-original]").forEach((input) => {
      const isChanged = input.value.trim() !== input.dataset.original;
      input.closest("[data-lead-cell]").toggleAttribute("data-changed", isChanged);
      if (isChanged) changed += 1;
    });
    if (unsaved) {
      unsaved.textContent = changed + (changed === 1 ? " unsaved change" : " unsaved changes");
      unsaved.classList.toggle("hidden", changed === 0);
    }
  }

  if (toggle) {
    toggle.addEventListener("click", () => {
      hideEmpty = !hideEmpty;
      try { localStorage.setItem("leadHideEmpty", hideEmpty ? "yes" : "no"); } catch (_) {}
      apply();
    });
  }
  if (search) {
    search.addEventListener("input", apply);
    search.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { search.value = ""; apply(); search.blur(); }
      if (e.key === "Enter") e.preventDefault();   // never submit the contact form from the search box
    });
  }
  if (clearBtn) clearBtn.addEventListener("click", () => { search.value = ""; apply(); search.focus(); });

  // "/" jumps to the search box (unless you're already typing somewhere)
  document.addEventListener("keydown", (e) => {
    const t = e.target;
    if (e.key !== "/" || !search || (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)))) return;
    e.preventDefault();
    search.focus();
    search.scrollIntoView({ behavior: "smooth", block: "center" });
  });

  root.querySelectorAll("[data-jump]").forEach((a) => {
    a.addEventListener("click", (e) => {
      const target = document.getElementById(a.dataset.jump);
      if (!target) return;
      e.preventDefault();
      const sec = target.closest("details");
      if (sec) sec.open = true;
      target.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });

  root.addEventListener("input", (e) => {
    if (e.target.matches("input[data-original]")) { refreshUnsaved(); if (search && search.value) apply(); }
  });

  apply();
})();
