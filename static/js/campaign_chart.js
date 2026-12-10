// Campaign Analytics charts: the chart-type switch (remembered), and the read-out for the day under the pointer
// (or keyboard focus): a crosshair with dots on the line chart, a highlighted day on the bar chart.
(function () {
  const esc = (t) => String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  // Chart type: Running total | Per day | Breakdown
  const views = document.querySelector("[data-cr-views]");
  if (views) {
    const buttons = [...views.querySelectorAll("[data-cr-view-btn]")];
    const pick = (name) => {
      if (!buttons.some((b) => b.dataset.crViewBtn === name)) return;
      buttons.forEach((b) => b.setAttribute("aria-pressed", b.dataset.crViewBtn === name ? "true" : "false"));
      views.querySelectorAll("[data-cr-view]").forEach((v) => { v.hidden = v.dataset.crView !== name; });
      views.querySelectorAll("[data-cr-view-note]").forEach((v) => { v.hidden = v.dataset.crViewNote !== name; });
    };
    let saved = null;
    try { saved = localStorage.getItem("campaignChartView"); } catch (e) { /* private mode */ }
    if (saved) pick(saved);
    buttons.forEach((b) => b.addEventListener("click", () => {
      pick(b.dataset.crViewBtn);
      try { localStorage.setItem("campaignChartView", b.dataset.crViewBtn); } catch (e) { /* private mode */ }
    }));
  }

  // Lead tiles: click one to see the leads behind its number, below the chart (one list open at a time)
  const tileButtons = [...document.querySelectorAll("[data-cr-people-btn]")];
  const openList = (key) => {
    tileButtons.forEach((b) => b.setAttribute("aria-expanded", b.dataset.crPeopleBtn === key ? "true" : "false"));
    document.querySelectorAll("[data-cr-people]").forEach((p) => {
      p.hidden = p.dataset.crPeople !== key;
      if (!p.hidden) p.scrollIntoView({ behavior: "smooth", block: "nearest" });   // it's below the chart
    });
  };
  tileButtons.forEach((b) => b.addEventListener("click", () => {
    openList(b.getAttribute("aria-expanded") === "true" ? null : b.dataset.crPeopleBtn);
  }));
  document.querySelectorAll("[data-cr-people-close]").forEach((b) => b.addEventListener("click", () => openList(null)));

  document.querySelectorAll("[data-cr-chart]").forEach((box) => {
    const data = document.getElementById(box.dataset.crPoints);
    if (!data) return;
    const points = JSON.parse(data.textContent);
    const svg = box.querySelector("svg");
    const hit = box.querySelector("[data-cr-hit]");
    const cross = box.querySelector("[data-cr-cross]");
    const band = box.querySelector("[data-cr-band]");
    const tip = box.querySelector("[data-cr-tip]");
    const dots = {};
    box.querySelectorAll("[data-cr-hover]").forEach((d) => { dots[d.dataset.crHover] = d; });
    const viewWidth = () => svg.viewBox.baseVal.width;

    function show(i) {
      const p = points[i];
      if (!p) return;
      if (cross) { cross.setAttribute("x1", p.x); cross.setAttribute("x2", p.x); cross.setAttribute("visibility", "visible"); }
      if (band) { band.setAttribute("x", p.band_x); band.setAttribute("visibility", "visible"); }
      p.values.forEach((v) => {
        const d = dots[v.key];
        if (d && v.y !== undefined) { d.setAttribute("cx", p.x); d.setAttribute("cy", v.y); d.setAttribute("visibility", "visible"); }
      });
      tip.innerHTML = `<div class="font-semibold mb-1">${esc(p.label)}</div>` + p.values.map((v) =>
        `<div class="flex items-center gap-2"><span style="background:${v.colour}" class="inline-block w-2.5 h-2.5 rounded-sm"></span>` +
        `<span class="flex-1">${esc(v.label)}</span><span class="font-semibold tabular-nums">${v.value}</span></div>`).join("");
      tip.classList.remove("hidden");
      const scale = box.clientWidth / viewWidth();
      const right = p.x * scale + 12;
      // to the right of the day, or to its left near the right edge
      tip.style.left = (right + tip.offsetWidth > box.clientWidth ? Math.max(0, p.x * scale - 12 - tip.offsetWidth) : right) + "px";
      tip.style.top = "8px";
    }
    function hide() {
      if (cross) cross.setAttribute("visibility", "hidden");
      if (band) band.setAttribute("visibility", "hidden");
      Object.values(dots).forEach((d) => d.setAttribute("visibility", "hidden"));
      tip.classList.add("hidden");
    }
    function nearest(clientX) {
      const rect = svg.getBoundingClientRect();
      const x = (clientX - rect.left) * (viewWidth() / rect.width);
      let best = 0;
      points.forEach((p, i) => { if (Math.abs(p.x - x) < Math.abs(points[best].x - x)) best = i; });
      return best;
    }
    let current = points.length - 1;
    hit.addEventListener("pointermove", (e) => { current = nearest(e.clientX); show(current); });
    hit.addEventListener("pointerleave", hide);
    svg.setAttribute("tabindex", "0");
    svg.addEventListener("focus", () => show(current));
    svg.addEventListener("blur", hide);
    svg.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft") { current = Math.max(0, current - 1); show(current); e.preventDefault(); }
      if (e.key === "ArrowRight") { current = Math.min(points.length - 1, current + 1); show(current); e.preventDefault(); }
      if (e.key === "Escape") hide();
    });
  });
})();
