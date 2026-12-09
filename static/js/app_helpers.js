// Back links and responsive tables (was inline in base_app.html)
// Back arrows (<a data-back href="fallback">): go back to the page you came from inside SparkText, like the
// browser's Back. The link's own address is used when there's nowhere sensible to go back to: you opened
// the page directly or from another site, you came from the same page, or you just submitted a form
// (going "back" would reopen the form you saved).
document.addEventListener("click", function (e) {
  const link = e.target.closest && e.target.closest("a[data-back]");
  if (!link || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  try {
    if (!document.referrer || history.length < 2) return;
    const from = new URL(document.referrer);
    const isForm = /\/(new|edit|delete)\/?$/.test(from.pathname);
    if (from.origin === location.origin && from.pathname !== location.pathname && !isForm) {
      e.preventDefault();
      history.back();
    }
  } catch (err) { /* use the link */ }
});


// Responsive tables: a table marked .rtable shows as a normal table while it fits its box and turns each
// row into a labelled card (.is-stacked, styled in app.css) when it would scroll sideways or get cramped.
// Rows added later (live search, paging, pushes) get their labels from the column headings automatically.
(function () {
  const MIN_COL = 96;  // narrower than this per column and the table is too cramped to read
  const widths = new WeakMap();
  const sizes = typeof ResizeObserver === "function" ? new ResizeObserver(entries => {
    entries.forEach(e => {
      const w = Math.round(e.contentRect.width);
      if (widths.get(e.target) === w) return;   // only width matters (stacking changes the height)
      widths.set(e.target, w);
      e.target.querySelectorAll(":scope > table.rtable").forEach(fit);
    });
  }) : null;

  function headings(table) {
    const out = [];
    const row = table.tHead && table.tHead.rows[table.tHead.rows.length - 1];
    if (!row) return out;
    [...row.cells].forEach(th => {
      const text = th.textContent.trim().replace(/\s+/g, " ");
      for (let i = 0; i < (th.colSpan || 1); i++) out.push(text);
      if (th.dataset.rt === "title") out.titleCol = out.length - 1;   // <th data-rt="title"> picks the card title
    });
    return out;
  }

  function label(table) {
    if (table.dataset.rtLayout === "transpose") return false;   // labels come from the template (row names)
    const names = headings(table);
    let changed = false;
    [...table.tBodies].forEach(body => [...body.rows].forEach(tr => {
      if (tr.dataset.rt === String(names.length)) return;
      let col = 0, titled = false;
      [...tr.cells].forEach(td => {
        const span = td.colSpan || 1;
        const name = span >= names.length && names.length > 1 ? "" : (names[col] || "");
        const isTitle = names.titleCol === undefined ? !titled && !!name : names.titleCol === col;
        col += span;
        td.classList.remove("rt-title", "rt-check", "rt-actions", "rt-full");
        td.removeAttribute("data-label");
        if (span > 1 && !name) { td.classList.add("rt-full"); return; }
        if (td.querySelector("input[type=checkbox]") && !td.textContent.trim()) { td.classList.add("rt-check"); return; }
        if ((!name || /^actions?$/i.test(name)) && td.querySelector("a, button, form")) { td.classList.add("rt-actions"); return; }
        if (isTitle && !titled) { td.classList.add("rt-title"); titled = true; }
        td.setAttribute("data-label", name);
      });
      tr.dataset.rt = String(names.length);
      changed = true;
    }));
    return changed;
  }

  function fit(table) {
    const box = table.parentElement;
    if (!box || !box.clientWidth) return;
    table.classList.remove("is-stacked");
    const cols = headings(table).filter(Boolean).length;
    const tooWide = table.offsetWidth > box.clientWidth + 1;
    table.classList.toggle("is-stacked", tooWide || (cols > 2 && box.clientWidth < cols * MIN_COL));
  }

  function setup() {
    document.querySelectorAll("table.rtable").forEach(table => {
      const changed = label(table);
      if (!table.dataset.rtWatched) {
        table.dataset.rtWatched = "1";
        if (sizes && table.parentElement) sizes.observe(table.parentElement);
        fit(table);
      } else if (changed) {
        fit(table);   // new rows can make it wider
      }
    });
  }

  let queued = false;
  new MutationObserver(() => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; setup(); });
  }).observe(document.body, { childList: true, subtree: true });
  setup();
  window.addEventListener("load", setup);
})();

