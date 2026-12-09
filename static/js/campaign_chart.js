// Campaign Analytics chart: a crosshair and read-out for the day under the pointer (or keyboard focus).
(function () {
  const box = document.querySelector("[data-cr-chart]");
  const data = document.getElementById("cr-points");
  if (!box || !data) return;
  const points = JSON.parse(data.textContent);
  const svg = box.querySelector("svg");
  const hit = box.querySelector("[data-cr-hit]");
  const cross = box.querySelector("[data-cr-cross]");
  const tip = box.querySelector("[data-cr-tip]");
  const dots = {};
  box.querySelectorAll("[data-cr-hover]").forEach((d) => { dots[d.dataset.crHover] = d; });
  const esc = (t) => String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  function show(i) {
    const p = points[i];
    if (!p) return;
    cross.setAttribute("x1", p.x); cross.setAttribute("x2", p.x); cross.setAttribute("visibility", "visible");
    p.values.forEach((v) => {
      const d = dots[v.key];
      if (d) { d.setAttribute("cx", p.x); d.setAttribute("cy", v.y); d.setAttribute("visibility", "visible"); }
    });
    tip.innerHTML = `<div class="font-semibold mb-1">${esc(p.label)}</div>` + p.values.map((v) =>
      `<div class="flex items-center gap-2"><span style="background:${v.colour}" class="inline-block w-2.5 h-0.5 rounded-full"></span>` +
      `<span class="flex-1">${esc(v.label)}</span><span class="font-semibold tabular-nums">${v.value}</span></div>`).join("");
    tip.classList.remove("hidden");
    const scale = box.clientWidth / svg.viewBox.baseVal.width;
    const left = p.x * scale + 12;
    tip.style.left = Math.min(left, box.clientWidth - tip.offsetWidth - 4) + "px";
    tip.style.top = "8px";
  }
  function hide() {
    cross.setAttribute("visibility", "hidden");
    Object.values(dots).forEach((d) => d.setAttribute("visibility", "hidden"));
    tip.classList.add("hidden");
  }
  function nearest(clientX) {
    const rect = svg.getBoundingClientRect();
    const x = (clientX - rect.left) * (svg.viewBox.baseVal.width / rect.width);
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
})();
