/* The sieve: every case is a grain. What a model passes falls through the mesh
   and piles up below; what it fails stays caught on top. Canvas, drawn only
   while something moves. */
"use strict";
window.Sieve = (() => {
  const H = 232, MESH = 92, FLOOR = 184;
  let R = 2.7, STEP = 6.3;        // shrink together when lanes get narrow
  const GROUPS = { agentic: "#a78bfa", english: "#5eead4", polish: "#f472b6" };
  const SPARE = ["#fbbf24", "#60a5fa", "#a3e635", "#fb923c"];
  const calm = matchMedia("(prefers-reduced-motion: reduce)");

  // Slots of a heap resting on the floor, in the order grains fill them:
  // low and central first, which makes a mound instead of a block.
  function heap(n, width) {
    const half = Math.max(1, Math.floor(width / 2 / STEP)), out = [];
    for (let row = 0; out.length < n * 3 && row < 90; row++)
      for (let i = -half; i <= half; i++) {
        const x = (i + (row % 2) / 2) * STEP;
        if (Math.abs(x) <= width / 2) out.push({ x, y: row * STEP * 0.87 });
      }
    return out.sort((a, b) => (a.y + Math.abs(a.x) * 0.42) - (b.y + Math.abs(b.x) * 0.42)).slice(0, n);
  }
  const bounce = t => t < 0.78 ? (t / 0.78) ** 2
    : 1 - 0.07 * Math.sin((t - 0.78) / 0.22 * Math.PI);

  /* onPick(model, testId | null), tip(text, clientX, clientY) */
  function create({ onPick, tip }) {
    const box = document.createElement("div");
    box.className = "sieve";
    const cv = document.createElement("canvas");
    cv.setAttribute("role", "img");
    const labels = document.createElement("div");
    labels.className = "sieve-lanes";
    const legend = document.createElement("div");
    legend.className = "sieve-legend";
    box.append(cv, labels, legend);
    const g = cv.getContext("2d");
    let lanes = [], grains = [], W = 0, t0 = 0, raf = 0, hot = null, colors = {}, key = "";

    function layout() {
      W = box.clientWidth;
      if (!W || !lanes.length) return;
      const dpr = Math.min(3, devicePixelRatio || 1);
      cv.width = W * dpr; cv.height = H * dpr;
      cv.style.height = H + "px";
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      const lw = W / lanes.length;
      const wide = Math.min(lw - 10, 150);
      const top = n => Math.max(0, ...heap(n, wide).map(s => s.y));
      for (STEP = 6.3; STEP > 2; STEP -= 0.4)
        if (lanes.every(L => top(L.pass) < FLOOR - MESH - 22 && top(L.total - L.pass) < MESH - 24)) break;
      R = STEP * 0.43;
      grains = [];
      lanes.forEach((L, li) => {
        const cx = (li + 0.5) * lw;
        const passed = [], stuck = [];
        L.cells.forEach(c => {
          const ok = Math.round(c.n * (c.score ?? 0) / 100);
          for (let i = 0; i < c.n; i++) (i < ok ? passed : stuck).push(c);
        });
        const place = (list, base, through) => heap(list.length, wide).forEach((s, i) => grains.push({
          li, cell: list[i], through, x: cx + s.x, y: base - R - 1 - s.y,
          sx: cx + s.x * 0.55 + Math.sin(i * 12.9) * 7,
          at: (through ? 0 : 60) + i * 7 + li * 45,
        }));
        place(passed, FLOOR, true);
        place(stuck, MESH - 3, false);
      });
    }

    function mesh() {
      // woven like the logo: a row of flat hexagons
      const a = 7, h = 4.2;
      const grad = g.createLinearGradient(0, 0, W, 0);
      grad.addColorStop(0, "#5eead4"); grad.addColorStop(1, "#a78bfa");
      g.save();
      g.strokeStyle = grad; g.lineWidth = 1.1;
      g.shadowColor = "rgba(94,234,212,.55)"; g.shadowBlur = 7;
      g.beginPath();
      for (let x = 0; x < W + a * 2; x += a * 2) {
        g.moveTo(x - a, MESH + h); g.lineTo(x - a / 2, MESH); g.lineTo(x + a / 2, MESH);
        g.lineTo(x + a, MESH + h); g.lineTo(x + a / 2, MESH + h * 2);
        g.lineTo(x - a / 2, MESH + h * 2); g.lineTo(x - a, MESH + h);
      }
      g.stroke(); g.restore();
    }

    function draw(now) {
      raf = 0;
      if (!box.isConnected) return;
      const t = calm.matches ? 1e9 : now - t0;
      g.clearRect(0, 0, W, H);
      const lw = W / lanes.length;
      if (hot) {
        g.fillStyle = "rgba(94,234,212,.05)";
        g.fillRect(hot.li * lw + 3, 0, lw - 6, FLOOR);
      }
      g.fillStyle = "rgba(154,165,184,.16)";
      lanes.forEach((_, i) => g.fillRect(i * lw + 8, FLOOR, lw - 16, 1));
      let moving = false;
      for (const s of grains) {
        const e = (t - s.at) / (s.through ? 900 : 560);
        if (e < 0) { moving = true; continue; }
        if (e < 1) moving = true;
        const p = e >= 1 ? 1 : bounce(e);
        const x = s.sx + (s.x - s.sx) * Math.min(1, p * 1.15), y = -8 + (s.y + 8) * p;
        const dim = hot?.cell && (hot.cell !== s.cell || hot.li !== s.li);
        g.globalAlpha = (s.through ? 0.95 : 0.8) * (dim ? 0.22 : 1);
        g.beginPath(); g.arc(x, y, R, 0, 6.3);
        const c = colors[s.cell.group];
        if (s.through || e < 0.99) { g.fillStyle = c; g.fill(); }
        else { g.strokeStyle = c; g.lineWidth = 1.1; g.stroke(); }     // caught: hollow
      }
      g.globalAlpha = 1;
      mesh();
      if (moving) raf = requestAnimationFrame(draw);
    }
    const paint = () => { if (!raf) raf = requestAnimationFrame(draw); };

    function at(ev) {
      const r = cv.getBoundingClientRect(), x = ev.clientX - r.left, y = ev.clientY - r.top;
      const li = Math.min(lanes.length - 1, Math.max(0, Math.floor(x / (W / lanes.length))));
      let best = null, d = 60;
      for (const s of grains) {
        const q = (s.x - x) ** 2 + (s.y - y) ** 2;
        if (s.li === li && q < d) { d = q; best = s; }
      }
      return { li, cell: best?.cell || null };
    }
    cv.addEventListener("pointermove", ev => {
      const h = at(ev);
      if (h.li !== hot?.li || h.cell !== hot?.cell) { hot = h; paint(); }
      const L = lanes[h.li];
      tip(h.cell ? `${h.cell.test} · ${Math.round(h.cell.score ?? 0)} · ${h.cell.n} case${h.cell.n > 1 ? "s" : ""} — click for details`
        : `${L.model} · ${L.pass} of ${L.total} cases through`, ev.clientX, ev.clientY);
    });
    cv.addEventListener("pointerleave", () => { hot = null; tip(null); paint(); });
    cv.addEventListener("click", ev => { const h = at(ev); tip(null); onPick(lanes[h.li].model, h.cell?.test || null); });
    new ResizeObserver(() => { if (box.clientWidth !== W) { layout(); paint(); } }).observe(box);

    /* data: [{model, overall, cells: [{test, group, n, score}]}], best first */
    function set(data) {
      const k = JSON.stringify(data);
      if (k === key) return;
      key = k;
      box.classList.toggle("hidden", !data.length);
      const names = [...new Set(data.flatMap(m => m.cells.map(c => c.group)))].sort();
      let spare = 0;
      colors = Object.fromEntries(names.map(n => [n, GROUPS[n] || SPARE[spare++ % SPARE.length]]));
      lanes = data.map(m => ({ ...m, total: m.cells.reduce((a, c) => a + c.n, 0),
        pass: m.cells.reduce((a, c) => a + Math.round(c.n * (c.score ?? 0) / 100), 0) }));
      cv.setAttribute("aria-label", "Cases passed per model: " +
        lanes.map(L => `${L.model} ${L.pass} of ${L.total}`).join(", "));
      labels.replaceChildren(...lanes.map((L, i) => {
        const b = document.createElement("button");
        b.type = "button"; b.className = "sieve-lane" + (i ? "" : " first");
        const s = document.createElement("b"), n = document.createElement("span");
        s.textContent = L.overall == null ? "–" : Math.round(L.overall * 10) / 10;
        s.className = L.overall >= 70 ? "s-good" : L.overall >= 40 ? "s-mid" : "s-bad";
        n.textContent = L.model.split("/").pop();
        b.append(s, n);
        b.dataset.tip = `${L.model} — overall score; click to see every test`;
        b.onclick = () => onPick(L.model, null);
        return b;
      }));
      legend.replaceChildren(...names.map(n => {
        const s = document.createElement("span"), i = document.createElement("i");
        i.style.background = colors[n]; s.append(i, n); return s;
      }), Object.assign(document.createElement("span"), { textContent: "1 grain = 1 case · hollow = caught", className: "dim" }));
      layout();
      t0 = performance.now();
      paint();
    }
    return { el: box, set };
  }
  return { create };
})();
