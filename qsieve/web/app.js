/* QuantSieve UI — vanilla JS SPA, hash routing, SSE for live runs */
"use strict";

// ---------------------------------------------------------------- helpers
const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => [...(r || document).querySelectorAll(s)];

function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  if (attrs) for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v;
    else if (k === "html") n.innerHTML = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined) n.setAttribute(k, v);
  }
  for (const k of kids.flat()) {
    if (k === null || k === undefined || k === false) continue;
    n.append(k.nodeType ? k : document.createTextNode(String(k)));
  }
  return n;
}

// raw Node.append() stringifies null/undefined ("null" text nodes) and arrays —
// use this for multi-arg appends with conditionals; same kid rules as el().
function appx(n, ...kids) {
  for (const k of kids.flat()) {
    if (k === null || k === undefined || k === false) continue;
    n.append(k);
  }
}

async function _apiErr(r) {
  const j = await r.json().catch(() => null);
  return new Error(j?.detail || `HTTP ${r.status}`);
}
const _fetch = (p, init) => fetch(p, { signal: AbortSignal.timeout(20000), ...init });
const api = {
  async get(p) { const r = await _fetch(p); if (!r.ok) throw await _apiErr(r); return r.json(); },
  async post(p, body) {
    const r = await _fetch(p, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    if (!r.ok) throw await _apiErr(r);
    return r.json();
  },
  async put(p, body) {
    const r = await _fetch(p, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    if (!r.ok) throw await _apiErr(r);
    return r.json();
  },
  async del(p) { const r = await _fetch(p, { method: "DELETE" }); if (!r.ok) throw await _apiErr(r); return r.json(); },
};

const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const scoreClass = s => s == null ? "" : s >= 70 ? "s-good" : s >= 40 ? "s-mid" : "s-bad";
const fmtScore = s => s == null ? "–" : (Math.round(s * 10) / 10).toString();
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;

// '*' = score was overridden by human review or the LLM judge.
// `note` carries provenance ('[judge <model>] …' or a human's note).
const ovMark = tip => el("sup", { class: "ov-mark",
  "data-tip": tip ? `override — ${tip}` : "score overridden by human review / judge" }, "*");

function scoreCell(score, pending, nHuman) {
  return el("span", { class: "scorebar" },
    el("span", { class: "track" }, el("span", { class: "fill", style: `width:${score ?? 0}%` })),
    el("span", { class: "score-num " + scoreClass(score) }, fmtScore(score)),
    nHuman ? ovMark(`${plural(nHuman, "case")} overridden by human review / judge`) : null,
    pending ? el("span", { class: "chip", "data-tip": `${plural(pending, "case")} awaiting human review` }, `${pending}⧖`) : null);
}

// opencode --format json event stream → compact action log for review.
// Text deltas are skipped (they're already shown as the response).
function transcriptEl(jsonStr) {
  let evs = [];
  try { evs = JSON.parse(jsonStr || "[]"); } catch {}
  if (!Array.isArray(evs)) return null;
  const box = el("div", { class: "transcript" });
  evs.slice(0, 300).forEach(ev => {
    const part = ev.part || {};
    const t = part.type || ev.type;
    if (!t || t === "text" || t === "step-start" || t === "step-finish") return;
    if (t === "tool" || t === "tool_use" || t === "tool-result" || t === "tool_call") {
      const name = part.tool || part.name || "tool";
      const st = part.state || {};
      const call = st.title || JSON.stringify(st.input ?? part.input ?? {});
      const out = typeof st.output === "string" ? st.output
        : st.output != null ? JSON.stringify(st.output) : (st.error || "");
      box.append(el("div", { class: "t-ev" },
        el("span", { class: "t-badge" }, "⚙ " + name),
        call && call !== "{}" ? " " + call.slice(0, 140) : null,
        out ? el("div", { class: "t-out" }, out.slice(0, 300)) : null));
      return;
    }
    if (t === "reasoning") {
      box.append(el("div", { class: "t-ev t-think" }, "… " + (part.text || "").slice(0, 160)));
      return;
    }
    box.append(el("div", { class: "t-ev" },
      el("span", { class: "t-badge dim" }, String(t)),
      " " + String(ev.text || "").slice(0, 160)));
  });
  return box.children.length ? box : null;
}

function toast(msg, kind = "ok") {
  const t = el("div", { class: `notice ${kind}`, style: "position:fixed;bottom:44px;right:20px;z-index:99;max-width:380px" }, msg);
  document.body.append(t);
  setTimeout(() => t.remove(), 4000);
}

// ---- styled tooltips: elements with data-tip get a floating tip on hover
const _tip = el("div", { id: "tip", class: "hidden" });
document.body.append(_tip);
let _tipFor = null;
document.addEventListener("mouseover", e => {
  const t = e.target.closest?.("[data-tip]");
  if (t === _tipFor) return;
  _tipFor = t;
  if (!t) { _tip.classList.add("hidden"); return; }
  _tip.textContent = t.dataset.tip;
  _tip.classList.remove("hidden");
  const r = t.getBoundingClientRect(), w = _tip.offsetWidth;
  _tip.style.left = Math.max(6, Math.min(r.left + r.width / 2 - w / 2, innerWidth - w - 6)) + "px";
  const above = r.top - _tip.offsetHeight - 7;
  _tip.style.top = (above > 4 ? above : r.bottom + 7) + "px";
});
document.addEventListener("scroll", () => { _tipFor = null; _tip.classList.add("hidden"); }, true);

// ---------------------------------------------------------------- modal
function showModal(...content) {
  const card = el("div", { class: "modal-card" }, ...content);
  const overlay = el("div", { class: "modal-overlay" }, card);
  const close = () => { overlay.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = e => { if (e.key === "Escape") close(); };
  overlay.addEventListener("mousedown", e => { if (e.target === overlay) close(); });
  document.addEventListener("keydown", onKey);
  document.body.append(overlay);
  card.querySelector("input,select,button")?.focus();
  return { card, close };
}

// leaderboard cell → test details + rerun
let _modelsCache = null;
async function ollamaModels() {
  if (!_modelsCache) _modelsCache = (await api.get("/api/models")).models.map(m => m.name);
  return _modelsCache;
}

async function cellModal(m, t, cell, lbModels) {
  const { card, close } = showModal(el("div", { class: "loading" }, "loading…"));
  const models = await ollamaModels().catch(() => []);
  let curModel = m.model;

  const modelSel = el("select", null,
    models.length ? models.map(name => el("option", { value: name, selected: name === m.model || null }, name))
                  : el("option", { value: m.model }, m.model));
  if (!models.includes(m.model) && models.length)
    modelSel.prepend(el("option", { value: m.model, selected: true }, m.model + " (not in ollama)"));

  const cellFor = name =>
    cell && name === m.model ? cell : (lbModels?.find(x => x.model === name)?.tests[t?.id] ?? null);

  const labChips = Object.entries(t?.labels || {}).flatMap(([k, vs]) =>
    vs.map(v => el("a", { class: "chip label-chip", href: "#/?labels=" + encodeURIComponent(k + ":" + v) }, `${k}:${v}`)));

  const scoreBox = el("div");
  const casesBox = el("div", { class: "modal-cases" });
  const runLinkBox = el("div");
  const body = el("div");
  const customLink = el("a", { class: "btn" }, "custom run →");
  card.innerHTML = "";
  appx(card,
    el("div", { class: "modal-head" },
      el("div", null,
        el("div", { style: "font-weight:600" }, t?.name || "(test)"),
        el("div", { class: "dim mono", style: "font-size:11px" },
           (t?.id || "") + (t ? ` · ${t.n_cases} case${t.n_cases === 1 ? "" : "s"}` : ""))),
      el("button", { class: "chip", type: "button", onclick: close }, "✕")),
    el("p", { class: "dim", style: "font-size:12px;margin:4px 0 10px" }, t?.description || ""),
    el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px" },
      t ? el("span", { class: "chip cat" }, t.category) : null,
      t ? el("span", { class: "chip runner-" + t.runner }, t.runner) : null,
      labChips),
    scoreBox,
    casesBox,
    runLinkBox,
    el("div", { class: "btn-row", style: "margin-top:14px;align-items:center" },
      el("span", { class: "dim", style: "font-size:12px" }, "rerun on"),
      modelSel,
      el("button", { class: "primary", type: "button", onclick: rerun }, "▶ rerun"),
      customLink),
    body);

  function setCustomLink(name) {
    customLink.href = `#/launch?tests=${encodeURIComponent(t?.id || "")}&models=${encodeURIComponent(name)}`;
  }

  async function rerun() {
    body.innerHTML = "";
    body.append(el("div", { class: "dim", style: "margin-top:10px" }, "launching…"));
    try {
      const r = await api.post("/api/launch", { tests: [t.id], models: [modelSel.value], options: {} });
      body.innerHTML = "";
      body.append(el("div", { class: "notice ok", style: "margin-top:10px" },
        `queued — this test × ${modelSel.value} will run after any run in progress. `,
        el("a", { href: "#/run/" + r.run_ids[0], style: "color:inherit;font-weight:600" }, "watch it →")));
    } catch (e) {
      body.innerHTML = "";
      body.append(el("div", { class: "notice err", style: "margin-top:10px" }, e.message));
    }
  }

  // spec cases — fetched once, reused across model switches
  const detP = t?.id ? api.get("/api/tests/" + encodeURIComponent(t.id)).catch(() => null) : Promise.resolve(null);

  function paintScore(c) {
    scoreBox.innerHTML = "";
    scoreBox.append(c
      ? el("div", { class: "modal-score" },
          el("span", { class: "score-num " + scoreClass(c.score), style: "font-size:26px" }, fmtScore(c.score)),
          c?.n_human ? ovMark("some case scores overridden by human review / judge") : null,
          el("span", { class: "dim" },
             ` · ${plural(c.n, "case")}` + (c.pending ? ` · ${c.pending}⧖ awaiting review` : "")))
      : el("div", { class: "blank" },
          el("span", { class: "blank-glyph" }, "∅"),
          el("div", null,
            el("div", { class: "blank-title" }, "no data"),
            el("div", { class: "dim" }, `${curModel} hasn't run this test — rerun below to fill this cell`))));
  }

  let keepOpen = null;   // case whose details stay open across repaints (override save)
  async function renderFor(name) {
    curModel = name;
    const c = cellFor(name);
    setCustomLink(name);
    paintScore(c);
    runLinkBox.innerHTML = "";
    if (c?.run_id) runLinkBox.append(el("div", { style: "margin:8px 0" },
      el("a", { class: "btn", href: "#/run/" + c.run_id + "?test=" + encodeURIComponent(t?.id || "") },
         `latest run ${c.run_at ? c.run_at.slice(0, 16).replace("T", " ") : ""} →`)));

    casesBox.innerHTML = "";
    casesBox.append(el("div", { class: "dim", style: "font-size:11px" }, "loading cases…"));
    const [det, run] = await Promise.all([
      detP,
      c?.run_id ? api.get("/api/runs/" + c.run_id).catch(() => null) : null,
    ]);
    if (curModel !== name) return; // switched models while loading — drop stale paint
    const results = {};
    (run?.cases || []).filter(x => x.test_id === t?.id).forEach(x => results[x.case_id] = x);
    // repaint the score box from the fresh run data — the leaderboard cell is
    // a snapshot and a human override just saved would otherwise look lost
    if (c && Object.keys(results).length) {
      const vals = Object.values(results);
      const scored = vals.filter(x => (x.score_human ?? x.score_auto) != null);
      paintScore({ ...c,
        score: scored.length ? scored.reduce((a, x) => a + (x.score_human ?? x.score_auto), 0) / scored.length : null,
        n: vals.length,
        pending: vals.filter(x => (x.score_human ?? x.score_auto) == null || x.status === "needs_review").length,
        n_human: vals.filter(x => x.score_human != null).length });
    }
    const specCases = det?.cases || [];
    const ids = [...specCases.map(c2 => c2.id),
                 ...Object.keys(results).filter(id => !specCases.some(s => s.id === id))];
    casesBox.innerHTML = "";
    if (!ids.length) {
      casesBox.append(el("div", { class: "blank" },
        el("span", { class: "blank-glyph" }, "∅"),
        el("div", null, el("div", { class: "blank-title" }, "no case data"))));
      return;
    }
    casesBox.append(el("div", { class: "dim", style: "font-size:11px;margin:10px 0 4px" },
      c ? `cases — expand to see prompt + ${run ? "response" : "grading info"}`
        : `cases — preview · ${name} hasn't run this test`));
    ids.forEach(cid => {
      const sc = specCases.find(x => x.id === cid), r = results[cid];
      const score = r ? (r.score_human ?? r.score_auto) : null;
      const det2 = el("details", { class: "modal-case" });
      if (keepOpen === cid) { det2.open = true; keepOpen = null; }
      det2.addEventListener("toggle", () => {
        if (det2.open) $$("details.modal-case[open]", casesBox)
          .forEach(d => { if (d !== det2) d.open = false; });
      });
      det2.append(el("summary", null,
        el("span", { class: "cid" }, cid),
        r ? el("span", { class: "status " + r.status }, r.status)
          : el("span", { class: "status dim" }, "not run"),
        el("span", { class: "tail" },
          score != null ? el("span", { class: "score-num " + scoreClass(score) }, fmtScore(score)) : null,
          r?.score_human != null ? ovMark(r.human_note) : null,
          r?.tps ? el("span", { class: "dim mono tps" }, `${r.tps} t/s`) : null,
          el("span", { class: "dim" }, "▾"))));
      const gd = r ? JSON.parse(r.grader_detail_json || "{}") : {};
      const prompt = r?.prompt_rendered || sc?.prompt || "";
      det2.append(...[
        prompt ? [el("label", null, "prompt"), el("pre", { class: "modal-pre" }, prompt)] : null,
        r ? [el("label", null, `response — ${name}`),
             el("pre", { class: "modal-pre" }, r.response || "(empty)")] : null,
        r?.error ? el("div", { class: "s-bad mono", style: "font-size:11px;overflow-wrap:anywhere" }, "error: " + r.error) : null,
        !r && sc ? el("div", { class: "dim mono", style: "font-size:11px" }, `grader: ${sc.grader.kind}`) : null,
        Object.keys(gd).length ? el("div", { class: "dim mono", style: "font-size:11px;overflow-wrap:anywhere" },
          Object.entries(gd).filter(([k]) => ["expected", "found", "pattern", "passed", "reason", "score_source", "exit_code"].includes(k))
            .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`).join(" · ")) : null,
        gd.stdout || gd.stderr
          ? [el("label", null, "verify output"),
             el("pre", { class: "modal-pre" }, [gd.stderr, gd.stdout].filter(Boolean).join("\n").trim())]
          : null,
        r?.transcript_json
          ? [el("label", null, "agent transcript — what it actually did"), transcriptEl(r.transcript_json)].filter(Boolean)
          : null,
      ].flat().filter(Boolean));
      if (r) {
        // same human-override row as the run detail view — saves via /api/review
        const scoreInp = el("input", { type: "number", min: 0, max: 100, value: r.score_human ?? "", placeholder: "0–100", style: "width:80px" });
        const noteInp = el("input", { placeholder: "note (optional)", value: r.human_note || "", style: "width:180px" });
        const saveBtn = el("button", null, "save human score");
        saveBtn.onclick = async () => {
          if (scoreInp.value === "") return;
          try {
            await api.post("/api/review", { result_id: r.id, score: +scoreInp.value, note: noteInp.value || null });
            r.score_human = +scoreInp.value; r.human_note = noteInp.value || null; r.status = "scored";
            toast("score saved");
            keepOpen = cid;
            renderFor(curModel);
            refreshReviewBadge();
          } catch (err) { toast(err.message, "err"); }
        };
        det2.append(el("div", { style: "display:flex;gap:8px;margin-top:10px;align-items:center;flex-wrap:wrap" },
          el("span", { class: "dim" }, "human override:"), scoreInp, noteInp, saveBtn));
      }
      casesBox.append(det2);
    });
  }

  modelSel.addEventListener("change", () => renderFor(modelSel.value));
  renderFor(m.model);
}

// ---------------------------------------------------------------- mini YAML emitter
function yamlStr(v, indent) {
  const s = String(v ?? "");
  if (s.includes("\n")) {
    const pad = " ".repeat(indent);
    return "|\n" + s.split("\n").map(l => pad + "  " + l).join("\n");
  }
  if (/[:#\[\]{}&*!|>'"%@`]|^[\s-]|\s$|^(true|false|null|~|\d)/i.test(s) || s === "")
    return JSON.stringify(s);
  return s;
}
function yamlMap(obj, indent = 0) {
  const pad = " ".repeat(indent);
  let out = "";
  for (const [k, v] of Object.entries(obj)) {
    if (v === undefined) continue;
    if (v === null) { out += `${pad}${k}: null\n`; continue; }
    if (Array.isArray(v)) {
      if (v.length === 0) { out += `${pad}${k}: []\n`; continue; }
      if (v.every(x => typeof x !== "object")) {
        out += `${pad}${k}: [${v.map(x => typeof x === "string" ? JSON.stringify(x) : x).join(", ")}]\n`;
      } else {
        out += `${pad}${k}:\n` + v.map(item => yamlList(item, indent + 2)).join("");
      }
      continue;
    }
    if (typeof v === "object") {
      out += `${pad}${k}:\n` + yamlMap(v, indent + 2);
      continue;
    }
    if (typeof v === "boolean" || typeof v === "number") { out += `${pad}${k}: ${v}\n`; continue; }
    const rendered = yamlStr(v, indent);
    out += rendered.startsWith("|") ? `${pad}${k}: ${rendered}\n` : `${pad}${k}: ${rendered}\n`;
  }
  return out;
}
function yamlList(item, indent) {
  const pad = " ".repeat(indent);
  if (typeof item !== "object") return `${pad}- ${item}\n`;
  const keys = Object.keys(item);
  if (!keys.length) return `${pad}- {}\n`;
  let out = "";
  let first = true;
  for (const k of keys) {
    const v = item[k];
    if (v === undefined) continue;
    const prefix = first ? `${pad}- ` : `${pad}  `;
    first = false;
    if (v === null) {
      out += `${prefix}${k}: null\n`;
    } else if (typeof v === "object") {
      if (Array.isArray(v)) {
        out += `${prefix}${k}:\n`;
        out += v.map(x => yamlList(x, indent + 4)).join("");
      } else {
        out += `${prefix}${k}:\n` + yamlMap(v, indent + 4);
      }
    } else {
      const rendered = typeof v === "string" ? yamlStr(v, indent + 2) : String(v);
      out += rendered.startsWith("|")
        ? `${prefix}${k}: |\n` + String(v).split("\n").map(l => " ".repeat(indent + 4) + l).join("\n") + "\n"
        : `${prefix}${k}: ${rendered}\n`;
    }
  }
  return out;
}
const toYAML = obj => yamlMap(obj, 0);

// ---------------------------------------------------------------- SSE bus
const bus = new EventSource("/api/events");
const busListeners = new Set();
bus.onmessage = e => {
  try { const ev = JSON.parse(e.data); busListeners.forEach(fn => fn(ev)); } catch {}
};

// ---------------------------------------------------------------- state
let routeCleanup = null;
const app = $("#app");

function setActiveNav(key) {
  $$("nav a[data-nav]").forEach(a => a.classList.toggle("active", a.dataset.nav === key));
}

async function refreshReviewBadge() {
  try {
    const { items } = await api.get("/api/review");
    const b = $("#review-badge");
    b.textContent = items.length;
    b.classList.toggle("hidden", items.length === 0);
  } catch {}
}

async function checkOllama() {
  const n = $("#ollama-status");
  try {
    const { models } = await api.get("/api/models");
    n.textContent = `ollama · ${plural(models.length, "model")}`;
    n.className = "nav-right ok";
  } catch {
    n.textContent = "ollama unreachable";
    n.className = "nav-right down";
  }
}

// ================================================================ VIEWS

// ---------------------------------------------------------- dashboard
let lbSort = { key: "overall", dir: -1 }; // persists across navigation
let lbFilter = { q: "", sel: {}, models: null, orient: "h" };
//   sel: {key: Set(values)} label facets · models: Set|null (null=all) · orient: h|v

function parseLabelParam(raw) {
  // "origin:ai,domain:linguistics" → {origin: Set{ai}, domain: {linguistics}}
  const sel = {};
  (raw || "").split(",").forEach(term => {
    term = term.trim().toLowerCase();
    if (!term) return;
    const i = term.indexOf(":");
    const k = (i < 0 ? term : term.slice(0, i)).trim();
    const v = (i < 0 ? "*" : term.slice(i + 1)).trim();
    if (k) (sel[k] = sel[k] || new Set()).add(v);
  });
  return sel;
}
function labelParamString(sel) {
  // inverse of parseLabelParam
  return Object.entries(sel).flatMap(([k, vs]) =>
    [...vs].map(v => v === "*" ? k : `${k}:${v}`)).join(",");
}
function testMatches(t, sel, q) {
  for (const [k, vals] of Object.entries(sel)) {
    const have = t.labels?.[k] || [];
    const ok = [...vals].some(v =>
      (v === "*" && have.length) || (v === "_none" && !have.length) || have.includes(v));
    if (!ok) return false;
  }
  const terms = (q || "").split(",").map(s => s.trim().toLowerCase()).filter(Boolean);
  if (terms.length) {
    const hay = `${t.id} ${t.name} ${t.category}`.toLowerCase();
    if (!terms.some(term => hay.includes(term))) return false;
  }
  return true;
}

// Reusable filter bar for test collections — name search + label facet chips.
// filter: {q, sel} owned by the caller; onChange("clear"?) after any mutation.
function testFilterBar({ tests, filter, onChange, rowKids = [] }) {
  const facets = {};
  tests.forEach(t => {
    for (const [k, vals] of Object.entries(t.labels || {}))
      vals.forEach(v => {
        const m = facets[k] = facets[k] || new Map();
        m.set(v, (m.get(v) || 0) + 1);
      });
  });

  const countEl = el("span", { class: "dim", style: "font-size:12px" });
  const searchInp = el("input", {
    placeholder: "filter tests by name — comma-separates several",
    value: filter.q, class: "lb-search",
  });
  const clearBtn = el("button", { class: "chip", type: "button" }, "✕ clear filters");
  const chipsBox = el("div", { class: "facet-row" });

  // ---- autocomplete: completes the last comma-token with a test id
  const sugBox = el("div", { class: "sug-box" });
  const inpWrap = el("span", { class: "search-wrap" }, searchInp, sugBox);
  let sugHits = [], sugIdx = -1;

  function pickSug(t) {
    const toks = searchInp.value.split(",");
    toks[toks.length - 1] = t.id;
    searchInp.value = toks.join(",") + ",";
    filter.q = searchInp.value; onChange();
    refreshSug(); searchInp.focus();
  }
  function refreshSug() {
    const toks = searchInp.value.split(",");
    const cur = toks[toks.length - 1].trim().toLowerCase();
    sugIdx = -1;
    if (!cur || document.activeElement !== searchInp) { sugBox.style.display = "none"; return; }
    const chosen = new Set(toks.slice(0, -1).map(s => s.trim()));
    sugHits = tests.filter(t => !chosen.has(t.id)
      && (t.id.toLowerCase().includes(cur) || (t.name || "").toLowerCase().includes(cur))).slice(0, 8);
    sugBox.innerHTML = "";
    if (!sugHits.length) { sugBox.style.display = "none"; return; }
    sugHits.forEach((t, i) => sugBox.append(
      el("div", { class: "sug-item" + (i === sugIdx ? " on" : ""),
        onmousedown: e => { e.preventDefault(); pickSug(t); } },
        el("span", { class: "sid" }, t.id),
        el("span", { class: "sname" }, t.name || ""),
        el("span", { class: "sn" }, plural(t.n_cases, "case")))));
    sugBox.style.display = "block";
  }
  searchInp.addEventListener("keydown", e => {
    if (sugBox.style.display === "none") return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      sugIdx = (sugIdx + (e.key === "ArrowDown" ? 1 : -1) + sugHits.length) % sugHits.length;
      sugBox.querySelectorAll(".sug-item").forEach((it, i) => it.classList.toggle("on", i === sugIdx));
    } else if (e.key === "Enter" && sugHits.length) {
      e.preventDefault();
      pickSug(sugHits[sugIdx >= 0 ? sugIdx : 0]);
    } else if (e.key === "Escape") {
      sugBox.style.display = "none";
    }
  });
  searchInp.addEventListener("input", refreshSug);
  searchInp.addEventListener("focus", refreshSug);
  searchInp.addEventListener("blur", () => setTimeout(() => { sugBox.style.display = "none"; }, 150));

  function paintChips() {
    chipsBox.innerHTML = "";
    Object.keys(facets).sort().forEach(k => {
      const group = el("span", { class: "facet" }, el("span", { class: "facet-key" }, k + ":"));
      [...facets[k].keys()].sort().forEach(v => {
        const on = filter.sel[k]?.has(v);
        const chip = el("button", { type: "button", class: "chip facet-chip" + (on ? " on" : ""),
          "data-tip": `${plural(facets[k].get(v), "test")} — click to filter` }, v);
        chip.onclick = () => toggle(k, v);
        group.append(chip);
      });
      const nNone = tests.filter(t => !(t.labels || {})[k]).length;
      if (nNone) {
        const on = filter.sel[k]?.has("_none");
        const chip = el("button", { type: "button", class: "chip facet-chip none" + (on ? " on" : ""),
          "data-tip": `${plural(nNone, "test")} with no ${k} — click to filter` }, "∅");
        chip.onclick = () => toggle(k, "_none");
        group.append(chip);
      }
      chipsBox.append(group);
    });
  }

  function toggle(k, v) {
    const s = filter.sel[k] = filter.sel[k] || new Set();
    s.has(v) ? s.delete(v) : s.add(v);
    if (!s.size) delete filter.sel[k];
    paintChips();
    onChange();
  }

  clearBtn.onclick = () => { searchInp.value = ""; onChange("clear"); paintChips(); };
  let timer = null;
  searchInp.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => { filter.q = searchInp.value; onChange(); }, 250);
  });

  const root = el("div", { class: "card filter-card" },
    el("div", { class: "facet-row" }, [inpWrap, clearBtn, countEl, ...rowKids]),
    chipsBox);
  paintChips();
  return { root, paintChips, countEl, clearBtn };
}

async function viewDashboard() {
  setActiveNav("dash");
  app.innerHTML = "";

  // adopt filters from URL hash (#/?labels=a:b&q=x&models=m1,m2&orient=v)
  const hq = new URLSearchParams(location.hash.split("?")[1] || "");
  if (hq.has("labels") || hq.has("q") || hq.has("models") || hq.has("orient")) {
    lbFilter = { q: hq.get("q") || "", sel: parseLabelParam(hq.get("labels")),
      models: hq.has("models") ? new Set(hq.get("models").split(",").filter(Boolean)) : null,
      orient: hq.get("orient") === "v" ? "v" : "h" };
  }

  const [lb, tdata, liveModels] = await Promise.all([
    api.get("/api/leaderboard"), api.get("/api/tests"),
    ollamaModels().catch(() => [])]);
  // names with results but absent from ollama — renamed or deleted upstream
  const gone = name => liveModels.length > 0 && !liveModels.includes(name);
  const goneMark = () => el("span", { class: "gone-mark",
    "data-tip": "not in ollama — renamed or deleted; relink or archive it on the Launch tab" }, "†");
  const tests = tdata.tests;
  const testsById = new Map(tests.map(t => [t.id, t]));
  const cats = {};
  tests.forEach(t => { (cats[t.category] = cats[t.category] || []).push(t.id); });

  app.append(el("div", { class: "page-head" }, el("h1", null, "Compare")));

  if (!lb.models.length) {
    app.append(el("div", { class: "card", style: "text-align:center;padding:50px" },
      el("p", { class: "dim" }, "No completed runs yet."),
      el("a", { class: "btn primary", href: "#/launch" }, "Run your first benchmark")));
    return;
  }

  function syncURL() {
    const p = new URLSearchParams();
    const lab = labelParamString(lbFilter.sel);
    if (lab) p.set("labels", lab);
    if (lbFilter.q.trim()) p.set("q", lbFilter.q.trim());
    if (lbFilter.models && lbFilter.models.size !== lb.models.length)
      p.set("models", [...lbFilter.models].join(","));
    if (lbFilter.orient === "v") p.set("orient", "v");
    const h = "#/" + (p.toString() ? "?" + p.toString() : "");
    if (location.hash !== h) history.replaceState(null, "", h);
  }

  // ---- orientation toggle + model picker
  const oH = el("button", { type: "button", class: "chip facet-chip", "data-tip": "models as rows, tests as columns" }, "▤ horizontal");
  const oV = el("button", { type: "button", class: "chip facet-chip", "data-tip": "tests as rows, models as columns — best for comparing a few models" }, "▥ vertical");
  const paintOrient = () => {
    oH.classList.toggle("on", lbFilter.orient === "h");
    oV.classList.toggle("on", lbFilter.orient === "v");
  };
  oH.onclick = () => { lbFilter.orient = "h"; paintOrient(); applyFilter(); };
  oV.onclick = () => { lbFilter.orient = "v"; paintOrient(); applyFilter(); };
  paintOrient();

  const modelBox = el("div", { class: "facet-row", style: "margin-top:6px" },
    el("span", { class: "facet-key" }, "models:"));
  function paintModelChips() {
    modelBox.innerHTML = "";
    modelBox.append(el("span", { class: "facet-key" }, "models:"));
    const sel = lbFilter.models || new Set(lb.models.map(m => m.model));
    lb.models.forEach(m => {
      const on = sel.has(m.model);
      const chip = el("button", { type: "button", class: "chip facet-chip" + (on ? " on" : ""),
        "data-tip": m.model + " — click to filter" }, m.model, gone(m.model) ? goneMark() : null);
      chip.onclick = () => {
        const s = new Set(lbFilter.models || lb.models.map(x => x.model));
        on ? s.delete(m.model) : s.add(m.model);
        lbFilter.models = s.size === lb.models.length ? null : s;
        paintModelChips(); applyFilter();
      };
      modelBox.append(chip);
    });
    modelBox.append(el("span", { class: "sel-links" },
      el("a", { href: "#", onclick: e => { e.preventDefault(); lbFilter.models = null; paintModelChips(); applyFilter(); } }, "all"),
      " · ",
      el("a", { href: "#", onclick: e => { e.preventDefault(); lbFilter.models = new Set(); paintModelChips(); applyFilter(); } }, "none")));
  }
  paintModelChips();

  const bar = testFilterBar({
    tests, filter: lbFilter,
    rowKids: [el("span", { class: "grow" }), oH, oV],
    onChange: action => {
      if (action === "clear") {
        lbFilter.q = ""; lbFilter.sel = {}; lbFilter.models = null;
        paintModelChips();
      }
      applyFilter();
    },
  });
  bar.root.append(modelBox);
  app.append(bar.root);

  // aggregate category + overall per model over *visible* tests only
  const visibleIds = new Set();
  const agg = m => {
    const byCat = {};
    let anyHuman = false;
    for (const [tid, cell] of Object.entries(m.tests)) {
      if (!visibleIds.has(tid)) continue;
      if (cell.n_human) anyHuman = true;
      (byCat[cell.category] = byCat[cell.category] || []).push(cell.score);
    }
    const catAvg = {};
    for (const [c, arr] of Object.entries(byCat)) {
      const vals = arr.filter(v => v != null);
      catAvg[c] = vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
    }
    const allCat = Object.values(catAvg).filter(v => v != null);
    const overall = allCat.length ? allCat.reduce((a, b) => a + b, 0) / allCat.length : null;
    return { catAvg, overall, anyHuman };
  };

  // sortable columns: key → value extractor for a model row
  const paramSize = m => {
    const ps = m.meta?.parameter_size || "";
    const n = parseFloat(ps);
    return isNaN(n) ? null : (/m$/i.test(ps) && !/b$/i.test(ps) ? n / 1000 : n);
  };
  const sortVal = (m, key) => {
    if (key === "model") return m.model.toLowerCase();
    if (key === "quant") return (m.meta?.quantization_level || "").toLowerCase();
    if (key === "params") return paramSize(m);
    if (key === "tps") return m.perf?.avg_tps ?? null;
    if (key === "ttft") return m.perf?.avg_ttft_s ?? null;
    if (key === "overall") return agg(m).overall;
    return m.tests[key]?.score ?? null; // test columns
  };

  const tblBox = el("div");
  app.append(tblBox);

  function applyFilter() {
    visibleIds.clear();
    const colTests = [];
    Object.keys(cats).sort().forEach(c => cats[c].forEach(tid => {
      const t = tests.find(x => x.id === tid);
      if (testMatches(t, lbFilter.sel, lbFilter.q)) { visibleIds.add(tid); colTests.push({ id: tid, cat: c }); }
    }));
    const nVis = colTests.length;
    const visModels = lbFilter.models === null
      ? lb.models : lb.models.filter(m => lbFilter.models.has(m.model));
    bar.countEl.textContent = `${nVis}/${tests.length} tests · ${visModels.length}/${lb.models.length} models`;
    bar.clearBtn.style.display = (nVis !== tests.length || lbFilter.q.trim() || Object.keys(lbFilter.sel).length || lbFilter.models !== null) ? "" : "none";
    syncURL();
    tblBox.innerHTML = "";
    if (!visModels.length) {
      tblBox.append(el("div", { class: "card", style: "text-align:center;padding:30px" },
        el("p", { class: "dim" }, "No models selected — toggle some in the model chips above.")));
      return;
    }
    if (lbFilter.orient === "v") return renderVertical(colTests, visModels);
    renderHorizontal(colTests, visModels);
  }

  // ================================================== horizontal: models as rows
  function renderHorizontal(colTests, visModels) {
    // a vertical-mode sort key (a model name or "test") is meaningless here — reset
    const sortable = new Set(["model", "quant", "params", "tps", "ttft", "overall", ...colTests.map(ct => ct.id)]);
    if (!sortable.has(lbSort.key)) lbSort = { key: "overall", dir: -1 };
    const cols = [
      { key: "model", label: "model" },
      { key: "quant", label: "quant", cls: "hide-sm" },
      { key: "params", label: "params", cls: "num hide-sm" },
      { key: "tps", label: "t/s", cls: "num hide-sm", title: "mean tokens/second (eval speed)" },
      { key: "ttft", label: "ttft s", cls: "num hide-sm", title: "mean time to first token, seconds" },
      { key: "overall", label: "overall", cls: "num", title: "mean of category means over visible tests" },
      ...colTests.map(ct => {
        const t = tests.find(x => x.id === ct.id);
        const lab = Object.entries(t?.labels || {}).map(([k, vs]) => vs.map(v => `${k}:${v}`).join("|")).join(" ");
        return { key: ct.id, cls: "num", title: ct.id + (lab ? " · " + lab : ""),
                 label: ct.id.replace(/^(en|pl|agentic)-/, "") };
      }),
    ];

    const tbl = el("table");
    const catRow = el("tr", { class: "cat-head" }, el("th"), el("th"), el("th"), el("th"), el("th"), el("th"));
    let lastCat = null, span = 0;
    colTests.forEach(ct => {
      if (ct.cat === lastCat) { span++; return; }
      if (lastCat !== null) catRow.append(el("th", { colspan: span }, lastCat));
      lastCat = ct.cat; span = 1;
    });
    if (lastCat !== null) catRow.append(el("th", { colspan: span }, lastCat));

    const headRow = el("tr");
    const arrows = {};
    cols.forEach(c => {
      const a = el("span", { class: "sort-arrow" });
      const th = el("th", { class: (c.cls || "") + " sortable",
        "data-tip": (c.title ? c.title + " · " : "") + "click to sort" },
        c.label, a);
      arrows[c.key] = { th, a };
      th.onclick = () => {
        if (lbSort.key === c.key) lbSort.dir *= -1;
        else lbSort = { key: c.key, dir: (c.key === "model" || c.key === "quant" || c.key === "ttft") ? 1 : -1 };
        paintArrows(); renderRows();
      };
      headRow.append(th);
    });
    tbl.append(el("thead", null, catRow, headRow));

    function paintArrows() {
      for (const [k, { th, a }] of Object.entries(arrows)) {
        const on = lbSort.key === k;
        th.classList.toggle("sorted", on);
        a.textContent = on ? (lbSort.dir < 0 ? " ▾" : " ▴") : "";
      }
    }

    const tbody = el("tbody");
    function renderRows() {
      tbody.innerHTML = "";
      visModels.slice().sort((a, b) => {
        const av = sortVal(a, lbSort.key), bv = sortVal(b, lbSort.key);
        if (av == null && bv == null) return a.model.localeCompare(b.model);
        if (av == null) return 1;   // empty cells always sink to the bottom
        if (bv == null) return -1;
        const d = typeof av === "string" ? av.localeCompare(bv) : av - bv;
        return lbSort.dir * d || a.model.localeCompare(b.model);
      }).forEach(m => {
        const { overall, anyHuman } = agg(m);
        const tr = el("tr", null,
          el("td", null, el("span", { class: "model-name" }, m.model),
            gone(m.model) ? goneMark() : null,
            m.perf?.timeouts ? el("span", { class: "chip", "data-tip": `${plural(m.perf.timeouts, "timed-out case")}` }, ` ${m.perf.timeouts}⏱`) : null),
          el("td", { class: "hide-sm" }, el("span", { class: "chip" }, m.meta?.quantization_level || "?")),
          el("td", { class: "num dim hide-sm" }, m.meta?.parameter_size || "?"),
          el("td", { class: "num dim hide-sm" }, m.perf?.avg_tps ?? "–"),
          el("td", { class: "num dim hide-sm" }, m.perf?.avg_ttft_s ?? "–"),
          el("td", { class: "num overall", "data-tip": "mean of category means over visible tests" },
            el("span", { class: "score-num " + scoreClass(overall) }, fmtScore(overall)),
            anyHuman ? ovMark("some case scores overridden by human review / judge") : null),
          colTests.map(ct => {
            const cell = m.tests[ct.id];
            const td = el("td", { class: "num lb-cell", "data-tip": "click for test details / rerun" });
            if (cell) td.append(scoreCell(cell.score, cell.pending, cell.n_human));
            else td.append(el("span", { class: "dim" }, "–"));
            td.onclick = e => { e.stopPropagation(); cellModal(m, testsById.get(ct.id), cell, lb.models); };
            return td;
          }));
        tr.style.cursor = "pointer";
        tr.dataset.tip = "click to spotlight this model in the vertical view";
        tr.onclick = () => {
          lbFilter.models = new Set([m.model]);
          lbFilter.orient = "v";
          paintOrient(); paintModelChips(); applyFilter();
        };
        tbody.append(tr);
      });
    }
    tbl.append(tbody);
    tblBox.append(el("div", { class: "card table-scroll" }, tbl));
    paintArrows();
    renderRows();
  }

  // ================================================== vertical: tests as rows
  function renderVertical(colTests, visModels) {
    // columns: selected models, best overall first
    const models = visModels.slice().sort((a, b) =>
      (agg(b).overall ?? -1) - (agg(a).overall ?? -1) || a.model.localeCompare(b.model));
    // a horizontal-mode sort key (overall, test-id, tps…) is meaningless here —
    // default rows to the best model's scores, and show its arrow
    if (lbSort.key !== "test" && !models.some(m => m.model === lbSort.key))
      lbSort = { key: models[0]?.model || "test", dir: -1 };
    const tbl = el("table");
    const arrows = {};
    const mkTh = (key, content, cls) => {
      const a = el("span", { class: "sort-arrow" });
      const th = el("th", { class: (cls || "") + " sortable", "data-tip": "click to sort test rows" },
        content, a);
      arrows[key] = { th, a };
      th.onclick = () => {
        if (lbSort.key === key) lbSort.dir *= -1;
        else lbSort = { key, dir: key === "test" ? 1 : -1 };
        paintArrows(); paintBody();
      };
      return th;
    };
    tbl.append(el("thead", null, el("tr", null,
      mkTh("test", "test"),
      models.map(m => mkTh(m.model, el("div", null,
        el("span", null, m.model, gone(m.model) ? goneMark() : null),
        el("div", { class: "dim", style: "font-size:9px;font-weight:400" },
          [m.meta?.quantization_level, m.meta?.parameter_size,
           m.perf?.avg_tps != null ? m.perf.avg_tps + " t/s" : null].filter(Boolean).join(" · "))), "num")))));

    const tbody = el("tbody");
    tbl.append(tbody);
    function paintArrows() {
      for (const [k, { th, a }] of Object.entries(arrows)) {
        const on = lbSort.key === k;
        th.classList.toggle("sorted", on);
        a.textContent = on ? (lbSort.dir < 0 ? " ▾" : " ▴") : "";
      }
    }
    const tVal = tid => {
      if (lbSort.key === "test") return tid.toLowerCase();
      return lb.models.find(x => x.model === lbSort.key)?.tests[tid]?.score ?? null;
    };
    const tSort = (a, b) => {
      const av = tVal(a), bv = tVal(b);
      if (av == null && bv == null) return a.localeCompare(b);
      if (av == null) return 1;
      if (bv == null) return -1;
      const d = typeof av === "string" ? av.localeCompare(bv) : av - bv;
      return lbSort.dir * d || a.localeCompare(b);
    };

    function paintBody() {
      tbody.innerHTML = "";
      // overall first — same priority as the horizontal layout's first score column
      tbody.append(el("tr", { class: "vcat-head" },
        el("th", null, "overall"),
        models.map(m => {
          const v = agg(m).overall;
          return el("td", { class: "num" },
            el("span", { class: "score-num " + scoreClass(v) }, fmtScore(v)),
            agg(m).anyHuman ? ovMark("some case scores overridden by human review / judge") : null);
        })));
      const groups = [];
      colTests.forEach(ct => {
        if (!groups.length || groups[groups.length - 1].cat !== ct.cat)
          groups.push({ cat: ct.cat, ids: [] });
        groups[groups.length - 1].ids.push(ct.id);
      });
      groups.forEach(g => {
        tbody.append(el("tr", { class: "vcat-head" },
          el("th", null, g.cat),
          models.map(m => {
            const v = agg(m).catAvg[g.cat];
            return el("td", { class: "num" }, v == null
              ? el("span", { class: "dim" }, "–")
              : el("span", { class: "score-num dim " + scoreClass(v) }, fmtScore(v)));
          })));
        g.ids.slice().sort(tSort).forEach(tid => {
          const t = testsById.get(tid);
          tbody.append(el("tr", null,
            el("td", { class: "mono", "data-tip": tid + (t ? ` · ${plural(t.n_cases, "case")}` : "") }, tid.replace(/^(en|pl|agentic)-/, ""),
               el("span", { class: "dim", style: "font-size:10px" }, t ? ` · ${t.n_cases}c` : "")),
            models.map(m => {
              const cell = m.tests[tid];
              const td = el("td", { class: "num lb-cell", "data-tip": "click for test details / rerun" });
              if (cell) td.append(scoreCell(cell.score, cell.pending, cell.n_human));
              else td.append(el("span", { class: "dim" }, "–"));
              td.onclick = e => { e.stopPropagation(); cellModal(m, t, cell, lb.models); };
              return td;
            })));
        });
      });
    }
    tblBox.append(el("div", { class: "card table-scroll" }, tbl));
    paintArrows();
    paintBody();
  }

  applyFilter();

  // live refresh: when a queued/running benchmark finishes, repaint scores
  const onDone = async ev => {
    if (ev.type !== "run_done") return;
    try { lb.models = (await api.get("/api/leaderboard")).models; applyFilter(); } catch {}
  };
  busListeners.add(onDone);
  routeCleanup = () => busListeners.delete(onDone);

}

// ---------------------------------------------------------- tests list
let testsFilter = { q: "", sel: {} };
let launchFilter = { q: "", sel: {} };

async function viewTests() {
  setActiveNav("tests");
  app.innerHTML = "";
  const { tests, errors } = await api.get("/api/tests");
  app.append(el("div", { class: "page-head" },
    el("h1", null, "Tests", el("span", { class: "sub" }, `${tests.length} defined`)),
    el("span", { class: "grow" }),
    el("a", { class: "btn primary", href: "#/tests/new" }, "+ New test")));

  errors?.forEach(e => app.append(el("div", { class: "notice warn mono" }, e)));

  const gridBox = el("div");
  const bar = testFilterBar({
    tests, filter: testsFilter,
    onChange: action => {
      if (action === "clear") { testsFilter.q = ""; testsFilter.sel = {}; }
      applyFilter();
    },
  });
  app.append(bar.root);
  app.append(gridBox);

  function applyFilter() {
    const vis = tests.filter(t => testMatches(t, testsFilter.sel, testsFilter.q));
    bar.countEl.textContent = `${vis.length}/${tests.length} tests`;
    bar.clearBtn.style.display = (vis.length !== tests.length || testsFilter.q.trim() || Object.keys(testsFilter.sel).length) ? "" : "none";
    gridBox.innerHTML = "";
    if (!vis.length) {
      gridBox.append(el("div", { class: "card", style: "text-align:center;padding:30px" },
        el("p", { class: "dim" }, "No tests match the filter.")));
      return;
    }
    const byCat = {};
    vis.forEach(t => (byCat[t.category] = byCat[t.category] || []).push(t));
    for (const cat of Object.keys(byCat).sort()) {
      gridBox.append(el("h2", null, cat));
      const grid = el("div", { class: "test-grid" });
      byCat[cat].forEach(t => {
        const card = el("div", { class: "test-card" },
          el("h3", null, t.name, el("span", { class: "tid" }, t.id)),
          el("div", { class: "desc" }, t.description || ""),
          el("div", { class: "meta" },
            el("span", { class: "chip runner-" + t.runner }, t.runner),
            el("span", { class: "chip" }, plural(t.n_cases, "case")),
            Object.entries(t.labels || {}).flatMap(([k, vs]) => vs.map(v =>
              el("span", { class: "chip label-chip", "data-tip": "click to filter by " + k + ":" + v,
                onclick: e => {
                  e.stopPropagation();
                  const s = testsFilter.sel[k] = testsFilter.sel[k] || new Set();
                  s.has(v) ? s.delete(v) : s.add(v);
                  if (!s.size) delete testsFilter.sel[k];
                  bar.paintChips(); applyFilter();
                } }, `${k}:${v}`))),
            t.tags.map(tag => el("span", { class: "chip" }, tag))));
        card.onclick = () => location.hash = "#/test/" + t.id;
        grid.append(card);
      });
      gridBox.append(grid);
    }
  }
  applyFilter();
}

// ---------------------------------------------------------- test detail
async function viewTestDetail(id) {
  setActiveNav("tests");
  app.innerHTML = "";
  const t = await api.get("/api/tests/" + encodeURIComponent(id));
  const s = t.summary;
  app.append(el("div", { class: "page-head" },
    el("h1", null, s.name, el("span", { class: "sub" }, s.id)),
    el("span", { class: "grow" }),
    s.user_test
      ? el("a", { class: "btn", href: "#/test/" + s.id + "/edit" }, "edit")
      : el("button", { class: "btn", disabled: true,
                       "data-tip": "builtin test — can't be edited via UI; copy its YAML into '+ New test' (new id) to fork it" }, "edit"),
    s.user_test
      ? el("button", { class: "danger", type: "button", onclick: async () => {
          if (!confirm(`Delete test '${s.id}'? The YAML file will be removed.`)) return;
          try { await api.del("/api/tests/" + encodeURIComponent(s.id)); toast("test deleted"); location.hash = "#/tests"; }
          catch (e) { toast(e.message, "err"); }
        } }, "delete")
      : el("button", { class: "danger", disabled: true, style: "opacity:.45",
                       "data-tip": "builtin test — shipped with the package, can't be deleted via UI" }, "delete"),
    el("a", { class: "btn", href: "#/launch?tests=" + s.id }, "Run this test →")));

  app.append(el("div", { class: "card" },
    el("p", { class: "dim", style: "margin-top:0" }, s.description),
    el("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
      el("span", { class: "chip cat" }, s.category),
      el("span", { class: "chip runner-" + s.runner }, s.runner),
      el("span", { class: "chip" }, `v${s.version}`),
      Object.entries(s.labels || {}).flatMap(([k, vs]) =>
        vs.map(v => el("a", { class: "chip label-chip", href: "#/?labels=" + encodeURIComponent(k + ":" + v),
                            "data-tip": "filter leaderboard by this label" }, `${k}:${v}`))),
      s.tags.map(x => el("span", { class: "chip" }, x)),
      el("span", { class: "chip", "data-tip": s.path }, s.path.split("/").slice(-2).join("/")))));

  app.append(el("h2", null, `cases (${t.cases.length})`));
  t.cases.forEach(c => {
    const card = el("div", { class: "card case-card" },
      el("div", { class: "case-head", onclick: e => card.classList.toggle("open") },
        el("span", { class: "cid" }, c.id),
        el("span", { class: "chip" }, `grader: ${c.grader.kind}`),
        c.params.length ? el("span", { class: "chip" }, "seeded") : null,
        el("span", { class: "tail dim" }, "▾")),
      el("div", { class: "case-body" },
        el("label", null, "prompt"), el("pre", null, c.prompt),
        c.system ? [el("label", null, "system"), el("pre", null, c.system)] : null,
        el("label", null, "grader"), el("pre", null, JSON.stringify(c.grader, null, 2))));
    app.append(card);
  });

  app.append(el("h2", null, "yaml source"));
  app.append(el("pre", { class: "mono" }, t.yaml));
}

// ---------------------------------------------------------- new test wizard
const GRADER_FIELDS = {
  exact: [["expected", "text"], ["ignore_case", "bool", true], ["normalize_ws", "bool", true]],
  last_line: [["expected", "text"], ["pattern", "text"], ["ignore_case", "bool", true]],
  contains: [["terms", "csv"], ["require_all", "bool", false], ["forbidden", "csv"]],
  regex: [["pattern", "text"], ["full", "bool", false], ["ignore_case", "bool", true]],
  json: [["type", "select", ["object", "array", ""]], ["required", "csv"], ["fields", "kvlines"]],
  numeric: [["expected", "text"], ["expr", "text"], ["rel_tolerance", "number", 0.01], ["abs_tolerance", "number"]],
  verify_script: [["command", "textarea"], ["script", "text"]],
  manual: [["rubric", "textarea"], ["reference", "textarea"]],
};

const KNOWN_TOP = new Set(["id", "name", "description", "category", "tags", "labels", "runner", "defaults", "cases"]);
const KNOWN_CASE = new Set(["id", "prompt", "prompt_file", "system", "params", "grader", "weight"]);
const KNOWN_DEFAULTS = new Set(["temperature", "seed", "num_ctx", "timeout_s"]);

function viewTestNew(editId) {
  setActiveNav("tests");
  app.innerHTML = "";
  app.append(el("div", { class: "page-head" },
    el("h1", null, editId ? "Edit test" : "New test",
       el("span", { class: "sub" }, editId || "saved to user tests directory")),
    el("span", { class: "grow" }),
    el("button", { class: "danger", type: "button", onclick: discard }, "discard")));

  const metaInputs = {};
  const grid = el("div", { class: "wizard" });
  const left = el("div", { class: "card" });
  const right = el("div", { class: "card" });
  let dirty = false;
  let extraTop = {};       // unknown top-level keys (version, scoring, …) kept on round-trip
  let extraDefaults = {};  // unknown defaults keys (keep_alive, …)

  // ---- agent card: copy the authoring spec, then import what the agent returns
  const agentCard = el("div", { class: "card agent-card" });
  const agentPre = el("pre", { class: "mono agent-prompt" }, "loading spec…");
  let agentText = "";
  api.get("/api/agent-instructions")
    .then(r => { agentText = r.text; agentPre.textContent = r.text; })
    .catch(() => { agentPre.textContent = "(could not load agent spec)"; });
  const fileInp = el("input", { type: "file", accept: ".yaml,.yml", style: "display:none" });
  fileInp.addEventListener("change", () => {
    const f = fileInp.files[0];
    if (!f) return;
    const rd = new FileReader();
    rd.onload = () => { yamlTA.value = String(rd.result); loadIntoForm(); };
    rd.readAsText(f);
    fileInp.value = "";
  });
  agentCard.append(
    el("h2", { style: "margin-top:0" }, "✦ let an agent write it"),
    el("p", { class: "dim", style: "margin-bottom:10px" },
      "Copy the authoring spec into your coding agent (Devin, aider, Copilot, …). It returns a complete test YAML — paste it into the editor or drop a file, then press “load into form”. It's validated on load; complex cases are kept as raw YAML."),
    el("div", { class: "btn-row", style: "margin:0 0 10px" },
      el("button", { type: "button", class: "primary", onclick: copyAgentSpec }, "⧉ copy agent spec"),
      el("button", { type: "button", onclick: () => fileInp.click() }, "open .yaml file…"),
      fileInp),
    el("details", null, el("summary", null, "view the spec sent to agents"), agentPre));

  async function copyAgentSpec() {
    try {
      if (!agentText) { const r = await api.get("/api/agent-instructions"); agentText = r.text; }
      await navigator.clipboard.writeText(agentText);
      toast("agent spec copied — paste it into your agent");
    } catch (e) { toast("clipboard failed — select the spec text manually", "err"); }
  }

  // meta form
  [["id", "kebab-case-id", "text"], ["name", "Human readable name", "text"],
   ["description", "What does this test measure?", "text"], ["category", "e.g. polish/grammar or logic", "text"]]
    .forEach(([k, ph]) => {
      const inp = el("input", { placeholder: ph });
      metaInputs[k] = inp;
      left.append(el("div", { class: "field" }, el("label", null, k), inp));
    });
  const tagsInp = el("input", { placeholder: "comma, separated, tags" });
  metaInputs.tags = tagsInp;
  const originSel = el("select", null,
    el("option", { value: "human" }, "human — authored by hand"),
    el("option", { value: "ai" }, "ai — agent-generated"),
    el("option", { value: "" }, "— none"));
  metaInputs.origin = originSel;
  const labelsInp = el("input", { placeholder: "domain: linguistics; lang: pl  (key: v1, v2; …)" });
  metaInputs.labels = labelsInp;
  const runnerSel = el("select", null,
    el("option", { value: "ollama" }, "ollama — prompt/response"),
    el("option", { value: "opencode" }, "opencode — agentic task"));
  metaInputs.runner = runnerSel;
  left.append(el("div", { class: "form-row" },
    el("div", { class: "field" }, el("label", null, "tags"), tagsInp),
    el("div", { class: "field" }, el("label", null, "origin"), originSel),
    el("div", { class: "field" }, el("label", null, "runner"), runnerSel)));
  left.append(el("div", { class: "field" },
    el("label", { "data-tip": "k8s-style key:value labels — leaderboard filters on these" }, "labels"),
    labelsInp));
  [...Object.values(metaInputs).filter(x => x !== originSel), labelsInp]
    .forEach(i => i.addEventListener("input", sync));
  originSel.addEventListener("change", sync);
  const defaultsRow = el("div", { class: "form-row" });
  const dTemp = el("input", { type: "number", step: "0.1", value: "0" });
  const dSeed = el("input", { type: "number", value: "42" });
  const dCtx = el("input", { type: "number", value: "8192" });
  const dTimeout = el("input", { type: "number", value: "900" });
  defaultsRow.append(
    el("div", { class: "field" }, el("label", null, "temperature"), dTemp),
    el("div", { class: "field" }, el("label", null, "seed"), dSeed),
    el("div", { class: "field" }, el("label", null, "num_ctx"), dCtx),
    el("div", { class: "field" }, el("label", null, "timeout s"), dTimeout));
  left.append(defaultsRow);

  left.append(el("h2", null, "cases"));
  const casesBox = el("div");
  left.append(casesBox);
  const addCaseBtn = el("button", { type: "button", onclick: () => addCaseEditor() }, "+ add case");
  left.append(addCaseBtn);

  // right: yaml preview + validate + load + save + discard
  const yamlTA = el("textarea", { class: "yaml-preview", spellcheck: "false" });
  const statusBox = el("div");
  right.append(
    el("h2", { style: "margin-top:0" }, "YAML — edit directly, paste agent output here, or edit via the form"),
    yamlTA,
    el("div", { class: "btn-row" },
      el("button", { type: "button", onclick: validateYAML }, "validate"),
      el("button", { type: "button", onclick: loadIntoForm }, "⟲ load into form"),
      el("button", { class: "primary", type: "button", onclick: saveYAML }, "save test"),
      el("button", { class: "danger", type: "button", onclick: discard }, "discard")),
    statusBox);

  grid.append(agentCard, left, right);
  app.append(grid);

  yamlTA.addEventListener("input", () => dirty = true);

  function discard() {
    if (confirm(editId ? "Discard changes? Nothing will be saved." : "Discard this test? Nothing will be saved."))
      location.hash = editId ? "#/test/" + editId : "#/tests";
  }

  // labels: "key: v1, v2; key2: v" + the origin select → {key: v | [vs]}
  function collectLabels() {
    const l = {};
    labelsInp.value.split(";").map(s => s.trim()).filter(Boolean).forEach(pair => {
      const i = pair.indexOf(":");
      if (i < 0) return;
      const k = pair.slice(0, i).trim().toLowerCase();
      const vals = pair.slice(i + 1).split(",").map(x => x.trim().toLowerCase()).filter(Boolean);
      if (k && vals.length) l[k] = vals.length === 1 ? vals[0] : vals;
    });
    if (originSel.value) l.origin = originSel.value;
    return l;
  }

  function setLabels(labels) {
    labels = labels || {};
    const rest = [];
    for (const [k, v] of Object.entries(labels)) {
      const vals = Array.isArray(v) ? v : [v];
      if (k === "origin") { originSel.value = String(vals[0]); continue; }
      rest.push(`${k}: ${vals.join(", ")}`);
    }
    labelsInp.value = rest.join("; ");
  }

  function collectMeta() {
    const labels = collectLabels();
    return {
      id: metaInputs.id.value.trim(),
      name: metaInputs.name.value.trim(),
      description: metaInputs.description.value.trim(),
      category: metaInputs.category.value.trim() || "general",
      tags: tagsInp.value.split(",").map(s => s.trim()).filter(Boolean),
      ...(Object.keys(labels).length ? { labels } : {}),
      runner: runnerSel.value,
      defaults: {
        ...extraDefaults,
        temperature: parseFloat(dTemp.value),
        seed: parseInt(dSeed.value),
        num_ctx: parseInt(dCtx.value),
        timeout_s: parseInt(dTimeout.value),
      },
    };
  }

  // case preserved verbatim (multi graders, unknown fields) — not form-editable
  function addRawCaseBox(raw, reason) {
    const box = el("div", { class: "case-editor" });
    const delBtn = el("button", { type: "button", class: "danger", onclick: () => { box.remove(); sync(); } }, "✕");
    box.append(el("div", { class: "ce-head" },
      el("input", { value: raw.id || "(case)", disabled: true }),
      el("span", { class: "dim", style: "flex:1" }, `${reason} — kept as raw YAML`),
      delBtn));
    box._collect = () => raw;
    casesBox.append(box);
    sync();
  }

  function addCaseEditor(preset) {
    const c = preset || {};
    const box = el("div", { class: "case-editor" });
    const cid = el("input", { placeholder: "case id", value: c.id || "" });
    const weight = el("input", { type: "number", value: c.weight ?? 1, style: "max-width:80px" });
    const gkind = el("select", null,
      Object.keys(GRADER_FIELDS).map(k => el("option", { value: k, selected: (c.grader?.kind === k) || null }, k)));
    const delBtn = el("button", { type: "button", class: "danger", onclick: () => { box.remove(); sync(); } }, "✕");
    box.append(el("div", { class: "ce-head" }, cid, el("span", { class: "dim" }, "w:"), weight, gkind, delBtn));

    const paramsInp = el("input", { placeholder: "params: a:int:1:9, op:choice:x|y (optional)" });
    if (c.params?.length) paramsInp.value = c.params.map(p =>
      p.type === "choice" ? `${p.name}:choice:${p.options.join("|")}` : `${p.name}:${p.type}:${p.min}:${p.max}`).join(", ");
    const promptTA = el("textarea", { rows: 5, placeholder: "prompt (may use {param} placeholders)" }, c.prompt || "");
    const systemInp = el("input", { placeholder: "system prompt (optional)", value: c.system || "" });
    box._extra = c._extra || {};           // timeout_s, workspace, custom keys — preserved verbatim
    box._graderExtra = c._graderExtra || {}; // grader options the form doesn't model
    const extraKeys = Object.keys(box._extra).filter(k => k !== "prompt_file");
    const gFields = el("div");
    const gInputs = {};
    function renderGraderFields() {
      gFields.innerHTML = "";
      (GRADER_FIELDS[gkind.value] || []).forEach(([name, type, def]) => {
        const cur = c.grader?.options?.[name];
        let inp;
        if (type === "bool") {
          inp = el("input", { type: "checkbox" });
          inp.checked = cur !== undefined ? !!cur : !!def;
        } else if (type === "textarea") {
          inp = el("textarea", { rows: 3 }, Array.isArray(cur) ? cur.join("\n") : (cur ?? ""));
        } else if (type === "select") {
          inp = el("select", null, def.map(o => el("option", { value: o }, o || "(any)")));
          if (cur !== undefined) inp.value = cur;
        } else if (type === "kvlines") {
          inp = el("textarea", { rows: 2, placeholder: "key = value (one per line)" },
            cur && typeof cur === "object" ? Object.entries(cur).map(([k, v]) => `${k} = ${v}`).join("\n") : "");
        } else {
          inp = el("input", { type: type === "number" ? "number" : "text", step: "any" });
          if (cur !== undefined && cur !== null) inp.value = Array.isArray(cur) ? cur.join(", ") : cur;
        }
        inp.addEventListener("input", sync);
        gInputs[name] = { inp, type };
        gFields.append(el("div", { class: "field" }, el("label", null, `grader.${name}`), inp));
      });
    }
    gkind.addEventListener("change", () => { renderGraderFields(); sync(); });
    [cid, weight, paramsInp, promptTA, systemInp].forEach(i => i.addEventListener("input", sync));

    appx(box,
      el("div", { class: "field" }, el("label", null, "params"), paramsInp),
      el("div", { class: "field" }, el("label", null, "prompt"), promptTA),
      el("div", { class: "field" }, el("label", null, "system"), systemInp),
      gFields,
      extraKeys.length ? el("div", { class: "preserved-note" },
        `kept as-is: ${extraKeys.join(", ")}`) : null);
    renderGraderFields();
    box._collect = () => {
      const cs = { ...box._extra };
      delete cs.prompt_file;
      cs.id = cid.value.trim() || undefined;
      cs.prompt = promptTA.value;
      cs.weight = parseFloat(weight.value) || 1;
      if (systemInp.value.trim()) cs.system = systemInp.value; else delete cs.system;
      const params = {};
      paramsInp.value.split(",").map(s => s.trim()).filter(Boolean).forEach(p => {
        const [nm, ty, ...rest] = p.split(":").map(x => x.trim());
        if (!nm || !ty) return;
        if (ty === "choice") params[nm] = { type: "choice", options: rest.join(":").split("|").map(x => x.trim()).filter(Boolean) };
        else params[nm] = { type: ty, min: parseFloat(rest[0]), max: parseFloat(rest[1]) };
      });
      if (Object.keys(params).length) cs.params = params;
      const g = { ...box._graderExtra, kind: gkind.value };
      for (const [name, { inp, type }] of Object.entries(gInputs)) {
        if (type === "bool") { g[name] = inp.checked; continue; }
        const v = inp.value.trim();
        if (v === "") continue;
        if (type === "csv") g[name] = v.split(",").map(s => s.trim()).filter(Boolean);
        else if (type === "kvlines") {
          g[name] = {};
          v.split("\n").forEach(line => {
            const i = line.indexOf("=");
            if (i > 0) g[name][line.slice(0, i).trim()] = line.slice(i + 1).trim();
          });
        }
        else if (type === "number") g[name] = parseFloat(v);
        else g[name] = v;
      }
      cs.grader = g;
      return cs;
    };
    casesBox.append(box);
    sync();
  }

  function sync() {
    if (dirty) return; // user hand-edited YAML — don't clobber
    const m = collectMeta();
    const cases = $$(".case-editor", casesBox).map(b => b._collect());
    yamlTA.value = toYAML({ ...extraTop, ...m, cases });
  }

  // paste agent YAML → validate → hydrate the form. Complex cases stay raw.
  async function loadIntoForm() {
    statusBox.innerHTML = "";
    let r;
    try {
      r = await api.post("/api/tests/parse", { yaml: yamlTA.value });
    } catch (e) {
      statusBox.append(el("div", { class: "err-list", style: "margin-top:10px" }, "✗ " + e.message));
      return;
    }
    if (!r.ok || !r.spec) {
      statusBox.append(el("div", { class: "err-list", style: "margin-top:10px" },
        (r.errors || ["invalid test"]).map(e => el("div", null, "✗ " + e))));
      return;
    }
    const s = r.spec, doc = r.doc || {};
    dirty = true; // freeze the textarea while we rebuild the form
    metaInputs.id.value = s.id || "";
    metaInputs.name.value = s.name || "";
    metaInputs.description.value = s.description || "";
    metaInputs.category.value = s.category || "general";
    tagsInp.value = (s.tags || []).join(", ");
    setLabels(s.labels);
    runnerSel.value = s.runner || "ollama";
    dTemp.value = s.defaults?.temperature ?? 0;
    dSeed.value = s.defaults?.seed ?? 42;
    dCtx.value = s.defaults?.num_ctx ?? 8192;
    dTimeout.value = s.defaults?.timeout_s ?? 900;
    extraTop = {};
    for (const k of Object.keys(doc)) if (!KNOWN_TOP.has(k)) extraTop[k] = doc[k];
    extraDefaults = {};
    for (const k of Object.keys(doc.defaults || {})) if (!KNOWN_DEFAULTS.has(k)) extraDefaults[k] = doc.defaults[k];

    casesBox.innerHTML = "";
    const rawCases = Array.isArray(doc.cases) ? doc.cases : [];
    let raw = 0;
    s.cases.forEach((c, i) => {
      const rc = (rawCases[i] && typeof rawCases[i] === "object") ? rawCases[i] : {};
      const g = rc.grader || {};
      const complex = !(c.grader.kind in GRADER_FIELDS) ||
        (c.grader.graders && c.grader.graders.length) || (g.graders && g.graders.length);
      if (complex) { addRawCaseBox(rc, `grader: ${c.grader.kind}`); raw++; return; }
      const extra = {};
      for (const k of Object.keys(rc)) if (!KNOWN_CASE.has(k)) extra[k] = rc[k];
      const gExtra = {};
      const fieldNames = new Set((GRADER_FIELDS[c.grader.kind] || []).map(f => f[0]));
      for (const k of Object.keys(g)) {
        if (k !== "kind" && k !== "graders" && !fieldNames.has(k)) gExtra[k] = g[k];
      }
      addCaseEditor({
        id: c.id, prompt: c.prompt, system: c.system, weight: c.weight,
        params: c.params, grader: { kind: c.grader.kind, options: c.grader.options },
        _extra: extra, _graderExtra: gExtra,
      });
    });
    dirty = false;
    sync();
    statusBox.append(el("div", { class: "ok-list", style: "margin-top:10px" },
      `✓ loaded '${s.id}' — ${plural(s.cases.length, "case")}` +
      (raw ? `, ${raw} kept as raw YAML` : "") +
      (r.errors?.length ? ` (warnings: ${r.errors.length})` : "")));
  }

  async function validateYAML() {
    try {
      const r = await api.post("/api/tests/validate", { yaml: yamlTA.value });
      statusBox.innerHTML = "";
      statusBox.append(r.ok
        ? el("div", { class: "ok-list", style: "margin-top:10px" }, "✓ valid test definition")
        : el("div", { class: "err-list", style: "margin-top:10px" }, r.errors.map(e => el("div", null, "✗ " + e))));
      return r.ok;
    } catch (e) { toast(e.message, "err"); return false; }
  }

  async function saveYAML() {
    if (!(await validateYAML())) return;
    try {
      const r = editId
        ? await api.put("/api/tests/" + encodeURIComponent(editId), { yaml: yamlTA.value })
        : await api.post("/api/tests", { yaml: yamlTA.value });
      toast("test saved → " + r.path);
      const m = /^id:\s*["']?([a-z0-9\-_.]+)/m.exec(yamlTA.value);
      location.hash = "#/test/" + (m ? m[1] : collectMeta().id);
    } catch (e) {
      statusBox.innerHTML = "";
      statusBox.append(el("div", { class: "err-list", style: "margin-top:10px" }, e.message));
    }
  }

  if (editId) {
    api.get("/api/tests/" + encodeURIComponent(editId)).then(r => {
      yamlTA.value = r.yaml;
      loadIntoForm();
    }).catch(e => toast(e.message, "err"));
  } else {
    addCaseEditor({ grader: { kind: "exact" } });
  }
}

// ---------------------------------------------------------- launch
async function viewLaunch() {
  setActiveNav("launch");
  app.innerHTML = "";
  const [{ tests }, { models, missing }] = await Promise.all([api.get("/api/tests"), api.get("/api/models")]);
  const hq = new URLSearchParams(location.hash.split("?")[1] || "");
  const preTests = hq.get("tests")?.split(",") || [];
  const preModels = hq.get("models")?.split(",") || [];

  app.append(el("div", { class: "page-head" }, el("h1", null, "Launch benchmark")));
  const grid = el("div", { class: "launch-grid" });
  const left = el("div"), right = el("div");

  let visIds = new Set(tests.map(t => t.id)); // test ids surviving the filter
  const selLinks = (cbs, extra, visOnly = false) => el("span", { class: "sel-links" },
    el("a", { href: "#", onclick: e => { e.preventDefault();
      Object.entries(cbs).forEach(([id, c]) => { if (!visOnly || visIds.has(id)) c.checked = true; });
      extra?.(); } }, "all"),
    " · ",
    el("a", { href: "#", onclick: e => { e.preventDefault();
      Object.values(cbs).forEach(c => c.checked = false); extra?.(); } }, "none"));

  // tests picker grouped by category — same shared filter bar as Compare/Tests
  const byCat = {};
  tests.forEach(t => (byCat[t.category] = byCat[t.category] || []).push(t));
  const testCbs = {};
  const groups = [];  // [{g, rows:[{id, el}]}] for filter repainting
  const testsById = new Map(tests.map(t => [t.id, t]));
  function onTestPick() {
    const nSel = Object.values(testCbs).filter(c => c.checked).length;
    bar.countEl.textContent = `${visIds.size}/${tests.length} shown · ${nSel} selected`;
  }
  function applyVis() {
    visIds = new Set(tests.filter(t => testMatches(t, launchFilter.sel, launchFilter.q)).map(t => t.id));
    groups.forEach(({ g, rows }) => {
      let n = 0;
      rows.forEach(r => { const on = visIds.has(r.id); r.el.style.display = on ? "" : "none"; if (on) n++; });
      g.style.display = n ? "" : "none";
    });
    bar.clearBtn.style.display = (visIds.size !== tests.length || launchFilter.q.trim() || Object.keys(launchFilter.sel).length) ? "" : "none";
    onTestPick();
  }
  const bar = testFilterBar({
    tests, filter: launchFilter,
    onChange: action => {
      if (action === "clear") { launchFilter.q = ""; launchFilter.sel = {}; }
      applyVis();
    },
  });
  left.append(bar.root);
  for (const cat of Object.keys(byCat).sort()) {
    const catCbs = {};
    const rows = [];
    const g = el("div", { class: "pick-group" },
      el("h4", null, cat, " ", selLinks(catCbs, onTestPick, true)));
    byCat[cat].forEach(t => {
      const cb = el("input", { type: "checkbox" });
      cb.checked = preTests.includes(t.id);
      cb.addEventListener("change", onTestPick);
      testCbs[t.id] = cb; catCbs[t.id] = cb;
      const row = el("label", { class: "checkline" }, cb,
        el("span", null, `${t.name} `, el("span", { class: "dim mono" }, `${t.id} · ${t.n_cases}c`),
           el("span", { class: "chip runner-" + t.runner, style: "margin-left:6px" }, t.runner)));
      rows.push({ id: t.id, el: row });
      g.append(row);
    });
    groups.push({ g, rows });
    left.append(g);
  }

  // models picker — paintable so it can refresh after a pull
  const modelCbs = {};
  const mGroup = el("div", { class: "pick-group" });
  function paintModels(list) {
    const was = Object.fromEntries(Object.entries(modelCbs).map(([k, c]) => [k, c.checked]));
    mGroup.innerHTML = "";
    mGroup.append(el("h4", null, "ollama models ", selLinks(modelCbs)));
    for (const k of Object.keys(modelCbs)) delete modelCbs[k];
    if (!list.length) mGroup.append(el("p", { class: "dim" }, "No models pulled yet — pull one below."));
    list.forEach(m => {
      const cb = el("input", { type: "checkbox" });
      cb.checked = preModels.includes(m.name) || was[m.name] || false;
      modelCbs[m.name] = cb;
      const del = el("button", { type: "button", class: "danger mrow-del",
        "data-tip": "remove from the ollama daemon — benchmark results are archived, not deleted" }, "Delete");
      const warn = el("div", { class: "model-warn", style: "display:none" });
      const wrap = el("div", null,
        el("div", { class: "model-row" },
          el("label", { class: "mrow-hit" }, cb,
            el("span", { class: "mrow-main" },
              el("span", { class: "mname", "data-tip": m.name }, m.name),
              el("span", { class: "mmeta" },
                el("span", { class: "chip" }, m.quant || "?"),
                el("span", { class: "chip" }, m.parameter_size || "?"),
                el("span", { class: "chip" }, m.size_gb + "GB")))),
          del),
        warn);
      del.onclick = e => {
        e.preventDefault(); e.stopPropagation();
        warn.style.display = "";
        warn.innerHTML = "";
        const yes = el("button", { class: "danger", style: "padding:4px 10px;font-size:11px" },
          "delete " + m.name);
        const no = el("button", { type: "button", style: "padding:4px 10px;font-size:11px" }, "cancel");
        no.onclick = ev => { ev.preventDefault(); warn.style.display = "none"; };
        yes.onclick = async () => {
          yes.disabled = true;
          try {
            const r = await api.del("/api/models/" + encodeURIComponent(m.name));
            if (r.archived_only) toast(m.name + " — not in ollama; results archived");
            else if (r.shared_with?.length) toast("entry removed — weights kept on disk (shared by " + r.shared_with.join(", ") + ")");
            else toast(m.name + " deleted — weights freed from disk");
            api.get("/api/models").then(d => { paintModels(d.models); paintMissing(d.missing || []); }).catch(() => {});
            paintArchived();
          } catch (err) { toast(err.message, "err"); yes.disabled = false; }
        };
        const sharers = m.shared_with || [];
        const warnText = sharers.length
          ? "⚠ this entry shares its weights with " + sharers.join(", ") +
            " — deleting removes the entry only; the weights stay on disk and the other versions keep working. Benchmark results are archived, not deleted."
          : "⚠ removes the model and its ~" + m.size_gb + "GB of weights from disk — every tool loses it (qsieve, opencode, other apps). Benchmark results are archived, not deleted — restorable below.";
        warn.append(
          el("span", null, warnText),
          el("span", { class: "btn-row", style: "margin-top:5px" }, yes, no));
      };
      mGroup.append(wrap);
    });
  }
  paintModels(models);
  right.append(mGroup);

  // orphaned results — model renamed/deleted in ollama; relink or archive
  const missBox = el("div");
  function paintMissing(list) {
    missBox.innerHTML = "";
    missBox.className = list.length ? "pick-group" : "";
    if (!list.length) return;
    missBox.append(el("h4", null, "results without a model ",
      el("span", { class: "dim", style: "font-weight:400;font-size:10px" },
        "renamed or deleted in ollama — relink the history or archive it")));
    list.forEach(x => {
      const sel = el("select", { class: "miss-sel" },
        models.map(m => el("option", { value: m.name }, m.name)));
      if (x.suggested) sel.value = x.suggested;
      const sugMark = x.suggested
        ? el("span", { class: "gone-mark",
            "data-tip": `suggested — ${x.suggest_reason}` }, "≈")
        : null;
      const relink = el("a", { href: "#", onclick: async e => {
        e.preventDefault();
        if (!sel.value) return;
        try {
          const r = await api.post("/api/models/relink", { old: x.name, new: sel.value });
          toast(`relinked ${plural(r.moved_runs, "run")} ${x.name} → ${sel.value}`);
          api.get("/api/models").then(d => { paintModels(d.models); paintMissing(d.missing || []); }).catch(() => {});
        } catch (err) { toast(err.message, "err"); }
      } }, "relink →");
      const arch = el("a", { href: "#", "data-tip": "hide this name's history everywhere (restorable)",
        onclick: async e => {
          e.preventDefault();
          try {
            await api.del("/api/models/" + encodeURIComponent(x.name));
            toast(x.name + " — results archived");
            paintMissing((await api.get("/api/models")).missing || []);
            paintArchived();
          } catch (err) { toast(err.message, "err"); }
        } }, "archive");
      missBox.append(el("div", { class: "miss-row" },
        el("span", { class: "mono", "data-tip": x.name }, x.name),
        el("span", { class: "dim miss-meta" },
          `${plural(x.n_runs, "run")} · last ${(x.last_run || "").slice(0, 10)}`),
        el("span", { class: "miss-ctl" }, sel, sugMark, relink, arch)));
    });
  }
  paintMissing(missing || []);
  right.append(missBox);

  // archived results — models deleted from ollama keep their data, hidden until restored
  const archBox = el("div");
  async function paintArchived() {
    try {
      const { models: archived } = await api.get("/api/models/archived");
      archBox.innerHTML = "";
      archBox.className = archived.length ? "pick-group" : "";
      if (!archived.length) return;
      archBox.append(el("h4", null, "archived results ",
        el("span", { class: "dim", style: "font-weight:400;font-size:10px" }, "hidden everywhere — restorable")));
      archived.forEach(a => {
        archBox.append(el("div", { class: "arch-row" },
          el("span", { class: "mono dim", "data-tip": a.model }, a.model),
          el("span", { class: "dim", style: "font-size:10px" }, (a.archived_at || "").slice(0, 10)),
          el("a", { href: "#", onclick: async e => {
            e.preventDefault();
            try { await api.post("/api/models/" + encodeURIComponent(a.model) + "/unarchive", {}); paintArchived(); }
            catch (err) { toast(err.message, "err"); }
          } }, "restore")));
      });
    } catch {}
  }
  paintArchived();
  right.append(archBox);

  // ---- pull a model from the ollama registry
  const pullRows = {};
  const pullsBox = el("div");
  const tagInp = el("input", { placeholder: "search models — gemma, qwen, bielik…" });
  const tagsBox = el("div");
  const pullMsg = el("div", { style: "margin-top:6px" });
  let lastHits = null;

  async function browseTags(name, meta) {
    tagsBox.innerHTML = "";
    tagsBox.append(el("div", { class: "dim", style: "font-size:11px" }, `loading tags for ${name}…`));
    try {
      const r = await api.get("/api/registry/tags?name=" + encodeURIComponent(name));
      tagsBox.innerHTML = "";
      tagsBox.append(el("div", { style: "margin:4px 0;font-size:12px" },
        el("a", { href: "#", onclick: e => { e.preventDefault(); paintHits(lastHits); } }, "← models"),
        "  ", el("b", { class: "mono" }, name),
        meta?.downloads ? el("span", { class: "dim" }, ` · ⬇ ${meta.downloads}`) : null));
      if (!r.tags.length) { tagsBox.append(el("div", { class: "dim" }, "no tags")); return; }
      const chipWrap = el("div", { class: "tag-results" });
      const fInp = el("input", { placeholder: "filter tags — e.g. q4_K_M" });
      const note = el("div", { class: "dim", style: "font-size:11px;margin:4px 0" });
      const dlBar = el("div", { style: "margin:6px 0" });
      const legend = r.tags.some(t => t.tag.includes("-it"))
        ? el("div", { class: "dim", style: "font-size:10.5px;margin:2px 0 6px" },
            "tag legend: it = instruction-tuned (chat) · bare = base model · q2_K…q8_0/fp16 = quantization (smaller = less VRAM, less quality)")
        : null;
      let selChip = null;
      const paint = () => {
        const f = fInp.value.trim().toLowerCase();
        const rows = r.tags.filter(t => !f || t.tag.toLowerCase().includes(f));
        chipWrap.innerHTML = "";
        note.textContent = `${rows.length}/${r.tags.length} tags — click to select`;
        rows.slice(0, 80).forEach(row => {
          const full = name + ":" + row.tag;
          const m = [row.size, (row.ctx || "").replace(" context window", "")].filter(Boolean).join(" · ");
          const b = el("button", { type: "button", class: "chip facet-chip", "data-tip": "select " + full },
            row.tag, m ? el("span", { class: "dim", style: "margin-left:5px" }, m) : null);
          b.onclick = () => {
            selChip?.classList.remove("on");
            selChip = b; b.classList.add("on");
            dlBar.innerHTML = "";
            const dl = el("button", { class: "primary", style: "padding:6px 14px" });
            dl.innerHTML = '<svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> ' +
              "pull " + full + (row.size ? " (" + row.size + ")" : "");
            dl.onclick = async () => {
              dl.disabled = true;
              try { await api.post("/api/models/pull", { name: full }); refreshPulls(); }
              catch (e) { toast(e.message, "err"); dl.disabled = false; }
            };
            dlBar.append(dl);
          };
          chipWrap.append(b);
        });
      };
      fInp.addEventListener("input", paint);
      tagsBox.append(...[el("div", { class: "btn-row", style: "margin:4px 0" }, fInp), note,
        legend, chipWrap, dlBar].flat().filter(Boolean));
      paint();
    } catch (e) {
      tagsBox.innerHTML = "";
      tagsBox.append(el("div", { class: "err-list" }, "✗ " + e.message));
    }
  }

  function paintHits(models) {
    lastHits = models;
    tagsBox.innerHTML = "";
    if (!models?.length) { tagsBox.append(el("div", { class: "dim" }, "no models matched")); return; }
    models.forEach(m => {
      const row = el("div", { class: "model-hit", "data-tip": "browse " + m.name + " tags" },
        el("div", null,
          el("span", { class: "mono", style: "font-size:12px" }, m.name),
          el("span", { class: "dim", style: "font-size:10.5px;margin-left:8px" },
            [m.downloads ? "⬇ " + m.downloads : "", m.n_tags ? m.n_tags + " tags" : "", m.ctx].filter(Boolean).join(" · ")),
          m.capabilities.map(c => el("span", { class: "chip", style: "margin-left:5px" }, c))),
        m.description ? el("div", { class: "dim", style: "font-size:11px;margin-top:2px" }, m.description) : null,
        m.sizes.length ? el("div", { style: "margin-top:3px" },
          m.sizes.map(s => el("span", { class: "chip facet-chip", style: "margin-right:4px" }, s))) : null);
      row.onclick = () => browseTags(m.name, m);
      tagsBox.append(row);
    });
  }

  async function findModels() {
    const q = tagInp.value.trim();
    if (!q) return;
    if (q.includes(":")) {          // direct name:tag — offer instant pull
      tagsBox.innerHTML = "";
      const b = el("button", { type: "button", class: "chip facet-chip" }, "pull " + q);
      b.onclick = async () => {
        try { await api.post("/api/models/pull", { name: q }); b.classList.add("on"); b.disabled = true; refreshPulls(); }
        catch (e) { toast(e.message, "err"); }
      };
      tagsBox.append(b);
      return browseTags(q.split(":")[0]);
    }
    tagsBox.innerHTML = "";
    tagsBox.append(el("div", { class: "dim", style: "font-size:11px" }, "searching ollama registry…"));
    try {
      const r = await api.get("/api/registry/search?q=" + encodeURIComponent(q));
      if (r.models.length) return paintHits(r.models);
      await browseTags(q);          // search missed — try it as an exact name
    } catch (e) {
      tagsBox.innerHTML = "";
      tagsBox.append(el("div", { class: "err-list" }, "✗ " + e.message));
    }
  }

  function refreshPulls() {
    api.get("/api/models/pulls").then(({ pulls }) => {
      pullsBox.innerHTML = "";
      for (const [name, st] of Object.entries(pulls)) {
        const row = pullRows[name] = pullRows[name] || el("div", { class: "pull-row" });
        row.innerHTML = "";
        const tail = st.status === "error"
          ? []
          : [el("span", { class: "dim", style: "font-size:10.5px" }, st.status + (st.pct != null ? ` ${st.pct}%` : "")),
             el("span", { class: "track", style: "width:60px" },
                el("span", { class: "fill", style: `width:${st.pct ?? 0}%` }))];
        if (st.status === "done" || st.status === "error") {
          const x = el("span", { class: "model-del", "data-tip": "dismiss" }, "✕");
          x.onclick = () => api.del("/api/models/pulls/" + encodeURIComponent(name))
            .then(refreshPulls).catch(() => {});
          tail.push(x);
        }
        row.append(
          el("span", { class: "mono", style: "font-size:11px" }, name),
          el("span", { class: "tail" }, tail));
        if (st.status === "error")
          row.append(el("div", { class: "pull-err" }, st.error || "pull failed"));
        pullsBox.append(row);
      }
    }).catch(() => {});
  }
  tagInp.addEventListener("keydown", e => { if (e.key === "Enter") findModels(); });
  const pullBox = el("details", { class: "pick-group pull-box" },
    el("summary", null),
    el("div", { style: "margin-top:8px" },
      el("div", { class: "btn-row" }, tagInp,
        el("button", { type: "button", onclick: findModels }, "search")),
      tagsBox, pullMsg, pullsBox));
  pullBox.querySelector("summary").innerHTML =
    '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin:0 4px 0 10px"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> pull a model from the ollama registry';
  right.append(pullBox);
  refreshPulls();

  // pull progress → live update + refresh model list on completion
  const onPull = ev => {
    if (ev.type === "pull_progress") refreshPulls();
    if (ev.type === "pull_done") {
      refreshPulls();
      tagsBox.querySelectorAll("button[disabled]").forEach(b => { b.disabled = false; });
      if (ev.ok) api.get("/api/models").then(d => { paintModels(d.models); paintMissing(d.missing || []); }).catch(() => {});
      else toast(`pull ${ev.model} failed`, "err");
    }
  };
  busListeners.add(onPull);
  routeCleanup = () => busListeners.delete(onPull);

  // per-test YAML defaults always apply — no global override in the UI
  // (the API still accepts options for agents: seed/temperature/num_ctx/timeout_s)

  const launchBtn = el("button", { class: "primary", style: "width:100%;padding:12px" });
  launchBtn.innerHTML = '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px"><path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09z"/><path d="M12 15l-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0"/><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/></svg> Launch';
  const msg = el("div", { style: "margin-top:10px" });
  launchBtn.onclick = async () => {
    const selT = Object.entries(testCbs).filter(([, c]) => c.checked).map(([k]) => k);
    const selM = Object.entries(modelCbs).filter(([, c]) => c.checked).map(([k]) => k);
    if (!selT.length || !selM.length) { msg.innerHTML = ""; msg.append(el("div", { class: "notice warn" }, "Select at least one test and one model.")); return; }
    launchBtn.disabled = true;
    try {
      const r = await api.post("/api/launch", { tests: selT, models: selM });
      location.hash = "#/run/" + r.run_ids[0];
    } catch (e) {
      msg.innerHTML = ""; msg.append(el("div", { class: "notice err" }, e.message));
      launchBtn.disabled = false;
    }
  };
  right.append(launchBtn, msg);
  grid.append(el("div", null,
              el("h2", { style: "margin-top:0" }, "tests ", selLinks(testCbs, onTestPick, true)), left),
            el("div", null, el("h2", { style: "margin-top:0" }, "models"), right));
  app.append(grid);
  applyVis();
}

// ---------------------------------------------------------- runs list
let runsSort = { key: "created", dir: -1 };
const _STATUS_RANK = { running: 0, queued: 1, needs_review: 2, error: 3, aborted: 4, completed: 5 };
const runsVal = (r, key) => {
  switch (key) {
    case "run": return r.created_at || "";
    case "model": return (r.model || "").toLowerCase();
    case "status": return _STATUS_RANK[r.status] ?? 9;
    case "progress": return r.n_cases ? r.n_done / r.n_cases : null;
    case "tests": return JSON.parse(r.test_ids_json || "[]").length;
    case "created": return r.created_at || "";
    default: return null;
  }
};

async function viewRuns() {
  setActiveNav("runs");
  app.innerHTML = "";
  const { runs } = await api.get("/api/runs");
  app.append(el("div", { class: "page-head" }, el("h1", null, "Runs")));
  const tbl = el("table");
  const arrows = {};
  const cols = [
    { key: "run", label: "run" }, { key: "model", label: "model" },
    { key: "status", label: "status" }, { key: "progress", label: "progress" },
    { key: "tests", label: "tests" }, { key: "created", label: "created" },
  ];
  const tb = el("tbody");
  function paintArrows() {
    for (const [k, { th, a }] of Object.entries(arrows)) {
      const on = runsSort.key === k;
      th.classList.toggle("sorted", on);
      a.textContent = on ? (runsSort.dir < 0 ? " ▾" : " ▴") : "";
    }
  }
  tbl.append(el("thead", null, el("tr", null, cols.map(c => {
    const a = el("span", { class: "sort-arrow" });
    const th = el("th", { class: "sortable", "data-tip": "click to sort" }, c.label, a);
    arrows[c.key] = { th, a };
    th.onclick = () => {
      if (runsSort.key === c.key) runsSort.dir *= -1;
      else runsSort = { key: c.key, dir: c.key === "model" || c.key === "status" ? 1 : -1 };
      paintArrows(); renderRows();
    };
    return th;
  }))));
  // live state per run — fed by SSE, painted into the progress cell
  const live = {};      // run_id -> {cur, tok, _t}
  const rowRefs = {};   // run_id -> {prog, stat}
  function paintLive(rid) {
    const rr = rowRefs[rid], s = live[rid];
    if (!rr) return;
    const r = runs.find(x => x.id === rid);
    rr.prog.innerHTML = "";
    appx(rr.prog,
      el("span", { class: "mono dim" }, `${r ? r.n_done : "?"}/${r ? r.n_cases : "?"}`),
      s ? el("span", { class: "live-cur" }, ` ▶ ${s.cur} +${s.tok}tok`) : null);
  }
  function refreshRuns() {
    api.get("/api/runs").then(d => { runs.length = 0; runs.push(...d.runs); renderRows(); }).catch(() => {});
  }
  function renderRows() {
    tb.innerHTML = "";
    for (const k of Object.keys(rowRefs)) delete rowRefs[k];
    runs.slice().sort((a, b) => {
      const av = runsVal(a, runsSort.key), bv = runsVal(b, runsSort.key);
      if (av == null && bv == null) return (b.created_at || "").localeCompare(a.created_at || "");
      if (av == null) return 1;
      if (bv == null) return -1;
      const d = typeof av === "string" ? av.localeCompare(bv) : av - bv;
      return runsSort.dir * d || (b.created_at || "").localeCompare(a.created_at || "");
    }).forEach(r => {
      const statTd = el("td", null, el("span", { class: "status " + r.status }, r.status));
      const progTd = el("td", { class: "mono dim" }, `${r.n_done}/${r.n_cases}`);
      rowRefs[r.id] = { prog: progTd, stat: statTd };
      const tr = el("tr", null,
        el("td", { class: "mono" }, r.id),
        el("td", { class: "model-name" }, r.model),
        statTd, progTd,
        el("td", { class: "dim" }, JSON.parse(r.test_ids_json || "[]").join(", ").slice(0, 60)),
        el("td", { class: "dim mono" }, (r.created_at || "").slice(0, 19).replace("T", " ")));
      tr.style.cursor = "pointer";
      tr.onclick = () => location.hash = "#/run/" + r.id;
      tb.append(tr);
      if (live[r.id]) paintLive(r.id);
    });
  }
  tbl.append(tb);
  app.append(el("div", { class: "card table-scroll" }, tbl));
  paintArrows();
  renderRows();

  // SSE — rows update in place: status flips, progress counts up, the
  // running case shows live (test/case · +N tok as deltas stream in)
  const listener = ev => {
    if (ev.type === "run_start" || ev.type === "run_done") { refreshRuns(); return; }
    if (!ev.run_id) return;
    if (ev.type === "case_start") {
      live[ev.run_id] = { cur: `${ev.test_id}/${ev.case_id}`, tok: 0, _t: 0 };
      const rr = rowRefs[ev.run_id];
      if (rr) { rr.stat.innerHTML = ""; rr.stat.append(el("span", { class: "status running" }, "running")); }
      paintLive(ev.run_id);
    } else if (ev.type === "delta") {
      // lazily populate — the page may have opened mid-case, missing case_start
      const s = live[ev.run_id] || (live[ev.run_id] =
        { cur: `${ev.test_id}/${ev.case_id}`, tok: 0, _t: 0 });
      s.tok++;
      if (Date.now() - s._t > 400) { s._t = Date.now(); paintLive(ev.run_id); }   // ~2fps, not per-token
    } else if (ev.type === "case_done") {
      const r = runs.find(x => x.id === ev.run_id);
      if (r && r.n_done < r.n_cases) r.n_done++;
      paintLive(ev.run_id);
    }
  };
  busListeners.add(listener);
  routeCleanup = () => busListeners.delete(listener);
}

// ---------------------------------------------------------- run detail (live)
async function viewRunDetail(id, query) {
  setActiveNav("runs");
  app.innerHTML = "";
  const focusTest = new URLSearchParams(query || "").get("test");
  const data = await api.get("/api/runs/" + id);
  const r = data.run;
  const meta = JSON.parse(r.model_meta_json || "{}");

  const progress = el("div", { class: "progress-fill", style: `width:${r.n_cases ? r.n_done / r.n_cases * 100 : 0}%` });
  const statusEl = el("span", { class: "status " + r.status }, r.status);
  const abortBtn = el("button", { class: "danger" }, "abort");
  const syncAbort = s => abortBtn.style.display = (s === "running" || s === "queued") ? "" : "none";
  syncAbort(r.status);

  // agent-style braille spinner — spins while the run is active, kicked by
  // each streamed token so it mirrors real generation activity
  const SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏";
  let spinI = 0, spinTimer = null;
  const spinEl = el("span", { class: "spin mono" }, "⠋");
  let liveCaseKey = null;
  const liveEl = el("a", { class: "live-cur", href: "#",
    "data-tip": "jump to the running case" });
  liveEl.onclick = e => {
    e.preventDefault();
    const card = liveCaseKey && caseCards[liveCaseKey];
    if (card) {
      for (const c of Object.values(caseCards)) c.classList.remove("open");
      card.classList.add("open");
      card.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };
  const progLabel = el("span", { class: "tps" }, `${r.n_done}/${plural(r.n_cases, "case")}`);
  const liveScore = el("span", { class: "mono tps", style: "margin-left:auto" });
  function paintLiveScore(cs) {
    // 'scored' = final verdicts only — needs_review cases carry a provisional
    // score_auto but no verdict yet, so they must not count
    const scored = cs.filter(c => c.status === "scored" &&
                                (c.score_human ?? c.score_auto) != null);
    if (!scored.length) { liveScore.textContent = ""; return; }
    const sum = scored.reduce((a, c) => a + (c.score_human ?? c.score_auto), 0);
    const avg = sum / scored.length;
    // the bracket is the computation itself: points earned / points possible = avg%
    const sumR = Math.round(sum * 10) / 10;
    liveScore.textContent = `${avg.toFixed(1)}% (${sumR}/${scored.length * 100} points)`;
    liveScore.className = "mono tps " + scoreClass(avg);
  }
  paintLiveScore(data.cases);
  const initRunning = data.cases.find(c => c.status === "running");
  if (initRunning) {
    liveCaseKey = `${initRunning.test_id}/${initRunning.case_id}`;
    liveEl.textContent = `▶ ${liveCaseKey}`;
  }
  function spinTick() { spinEl.textContent = SPIN[spinI++ % SPIN.length]; }
  function setSpin(on) {
    if (on && !spinTimer) spinTimer = setInterval(spinTick, 120);
    if (!on && spinTimer) { clearInterval(spinTimer); spinTimer = null; }
    spinEl.style.visibility = on ? "visible" : "hidden";
  }
  setSpin(r.status === "running" || r.status === "queued");
  if (r.status === "queued") liveEl.textContent = "queued — waiting for the GPU lock";
  abortBtn.onclick = () => api.post(`/api/runs/${id}/abort`).catch(e => toast(e.message, "err"));

  app.append(el("div", { class: "page-head" },
    el("h1", null, `run ${r.id}`, el("span", { class: "sub" }, r.model)),
    statusEl,
    el("span", { class: "grow" }), abortBtn));

  app.append(el("div", { class: "card run-prog" },
    el("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
      el("span", { class: "chip" }, "quant: " + (meta.quantization_level || "?")),
      el("span", { class: "chip" }, "params: " + (meta.parameter_size || "?")),
      el("span", { class: "chip" }, "family: " + (meta.family || "?")),
      el("span", { class: "chip", title: meta.digest }, "digest: " + String(meta.digest || "?").slice(0, 12)),
      el("span", { class: "chip" }, "ollama " + (meta.ollama_version || "?")),
      el("span", { class: "chip" }, r.hardware || "")),
    el("div", { class: "progress-wrap" }, progress),
    el("div", { class: "dim mono", style: "display:flex;gap:8px;align-items:baseline" },
      spinEl, progLabel, liveEl, liveScore)));

  const caseCards = {};
  const listBox = el("div");
  app.append(el("h2", null, "cases"), listBox);

  function renderCase(c) {
    let card = caseCards[c.test_id + "/" + c.case_id];
    const score = c.score_human ?? c.score_auto;
    if (!card) {
      const respPre = el("pre", { class: "response-box" }, c.response || "");
      const body = el("div", { class: "case-body" });
      card = el("div", { class: "card case-card" });
      const head = el("div", { class: "case-head", onclick: () => {
        const willOpen = !card.classList.contains("open");
        if (willOpen) for (const c of Object.values(caseCards)) c.classList.remove("open");
        card.classList.toggle("open", willOpen);
      } });
      card.append(head, body);
      card._head = head; card._body = body; card._resp = respPre;
      caseCards[c.test_id + "/" + c.case_id] = card;
      listBox.append(card);
    }
    const head = card._head;
    head.innerHTML = "";
    head.append(
      el("span", { class: "cid" }, `${c.test_id}/${c.case_id}`),
      el("span", { class: "status " + c.status }, c.status),
      el("span", { class: "tail" },
        score != null ? el("span", { class: "score-num " + scoreClass(score) }, fmtScore(score)) : null,
        c.score_human != null ? ovMark(c.human_note) : null,
        c.tps ? el("span", { class: "dim mono tps" }, `${c.tps} t/s`) : null,
        el("span", { class: "dim" }, "▾")));

    const body = card._body;
    body.innerHTML = "";
    const gd = JSON.parse(c.grader_detail_json || "{}");
    card._resp.textContent = c.response || "";
    card._resp.classList.toggle("stream-cursor", c.status === "running");
    const scoreInp = el("input", { type: "number", min: 0, max: 100, value: c.score_human ?? "", placeholder: "0–100", style: "width:90px" });
    const noteInp = el("input", { placeholder: "note (optional)", value: c.human_note || "" });
    const saveBtn = el("button", null, "save human score");
    saveBtn.onclick = async () => {
      if (scoreInp.value === "") return;
      await api.post("/api/review", { result_id: c.id, score: +scoreInp.value, note: noteInp.value || null });
      toast("score saved");
      refreshRun();
      refreshReviewBadge();
    };
    body.append(
      el("label", null, "prompt"), el("pre", null, c.prompt_rendered),
      el("label", null, "response"), card._resp,
      el("div", { class: "kv" },
        el("dt", null, "timing"), el("dd", { class: "mono" },
          `ttft ${c.ttft_ms ?? "–"}ms · ${c.duration_ms ?? "–"}ms total · ${c.tps ?? "–"} tok/s · ${c.eval_tokens ?? "–"} tok`),
        el("dt", null, "scores"), el("dd", { class: "mono" }, `auto ${fmtScore(c.score_auto)} · human ${fmtScore(c.score_human)}`),
        c.error ? [el("dt", null, "error"), el("dd", { class: "s-bad mono" }, c.error)] : null,
        el("dt", null, "grader"), el("dd", null, el("pre", { style: "margin:0;max-height:200px" }, JSON.stringify(gd, null, 2)))),
      el("div", { style: "display:flex;gap:8px;margin-top:10px;align-items:center" },
        el("span", { class: "dim" }, "human override:"), scoreInp, noteInp, saveBtn));
    return card;
  }

  let cases = data.cases;
  cases.forEach(renderCase);

  // deep link: #/run/<id>?test=<test_id> — scroll to that test's first case
  if (focusTest) {
    const card = caseCards[Object.keys(caseCards).find(k => k.startsWith(focusTest + "/")) || ""];
    if (card) {
      for (const c of Object.values(caseCards)) c.classList.remove("open");
      card.classList.add("open");
      card.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  function refreshRun() {
    api.get("/api/runs/" + id).then(d => {
      d.cases.forEach(renderCase);
      cases = d.cases;
      statusEl.className = "status " + d.run.status;
      statusEl.textContent = d.run.status;
      syncAbort(d.run.status);
      progress.style.width = (d.run.n_cases ? d.run.n_done / d.run.n_cases * 100 : 0) + "%";
      progLabel.textContent = `${d.run.n_done}/${plural(d.run.n_cases, "case")}`;
      paintLiveScore(d.cases);
      const active = d.run.status === "running" || d.run.status === "queued";
      setSpin(active);
      // derive the running case from the DB too — SSE missed case_start when
      // the page opened mid-prefill, and deltas alone leave gaps
      const running = d.cases.find(c => c.status === "running");
      if (running) {
        liveCaseKey = `${running.test_id}/${running.case_id}`;
        liveEl.textContent = `▶ ${liveCaseKey}`;
      }
      if (!active) liveEl.textContent = "";
      else if (d.run.status === "queued") liveEl.textContent = "queued — waiting for the GPU lock";
      refreshReviewBadge();
    }).catch(() => {});
  }

  // SSE live updates
  const listener = ev => {
    if (ev.run_id !== id) return;
    if (ev.type === "case_start") {
      liveCaseKey = `${ev.test_id}/${ev.case_id}`;
      liveEl.textContent = `▶ ${liveCaseKey}`;
      refreshRun();
    }
    else if (ev.type === "delta") {
      spinTick();   // frame per token chunk — the widget breathes with generation
      liveCaseKey = `${ev.test_id}/${ev.case_id}`;
      liveEl.textContent = `▶ ${liveCaseKey}`;
      const card = caseCards[ev.test_id + "/" + ev.case_id];
      if (card) { card._resp.textContent += ev.delta; card._resp.scrollTop = card._resp.scrollHeight; }
    }
    else if (ev.type === "case_done") refreshRun();
    else if (ev.type === "run_done") { setSpin(false); liveEl.textContent = ""; refreshRun(); busListeners.delete(listener); }
  };
  busListeners.add(listener);
  routeCleanup = () => { setSpin(false); busListeners.delete(listener); };
}

// ---------------------------------------------------------- review queue
async function viewReview() {
  setActiveNav("review");
  app.innerHTML = "";
  const { items } = await api.get("/api/review");
  app.append(el("div", { class: "page-head" },
    el("h1", null, "Human review", el("span", { class: "sub" }, `${plural(items.length, "case")} waiting`))));
  if (!items.length) {
    app.append(el("div", { class: "card empty-state" },
      el("img", { class: "empty-mark", src: "/logo.svg", alt: "" }),
      el("div", { class: "empty-title" }, "Queue clear"),
      el("p", { class: "dim" },
        "Every scored case carries a deterministic verdict — nothing needs human judgement.")));
    return;
  }
  app.append(el("p", { class: "dim", style: "font-size:12.5px" },
    "Score each response 0–100 against the rubric. Human score overrides the auto score. ",
    el("span", { class: "kbd" }, "←"), " ", el("span", { class: "kbd" }, "→"), " adjust · ",
    el("span", { class: "kbd" }, "Enter"), " save & next"));

  // LLM-as-judge — a strong model scores pending cases (whole queue or one model's)
  const judgeSel = el("select", { style: "width:auto;min-width:220px" });
  const scopeSel = el("select", { style: "width:auto;min-width:200px",
    "data-tip": "scope — judge/review only pending cases of one benchmarked model" });
  const byModel = {};
  items.forEach(c => { byModel[c.model] = (byModel[c.model] || 0) + 1; });
  scopeSel.append(el("option", { value: "" }, `all models (${items.length})`));
  Object.keys(byModel).sort().forEach(m =>
    scopeSel.append(el("option", { value: m }, `${m} (${byModel[m]})`)));
  const judgeProg = el("span", { class: "dim", style: "font-size:11px" });
  const judgeBtn = el("button", { type: "button", class: "primary",
    "data-tip": "the selected model scores the pending cases in scope — verdicts land as [judge] notes; you can still override" },
    "judge all pending");
  scopeSel.onchange = () => {
    judgeBtn.textContent = scopeSel.value ? `judge pending for ${scopeSel.value}` : "judge all pending";
    queue.length = 0; queue.push(...items.filter(c => !scopeSel.value || c.model === scopeSel.value));
    show(0);
  };
  api.get("/api/models").then(d => {
    (d.models || []).forEach(m => judgeSel.append(el("option", { value: m.name }, m.name)));
  }).catch(() => {});
  judgeBtn.onclick = async () => {
    if (!judgeSel.value) return toast("no model selected", "err");
    judgeBtn.disabled = true;
    try {
      const body = { model: judgeSel.value };
      if (scopeSel.value) body.for_model = scopeSel.value;
      await api.post("/api/review/judge", body);
      judgeProg.textContent = "queued — judging waits for the GPU lock";
      const poll = setInterval(async () => {
        try {
          const { job } = await api.get("/api/review/judge");
          if (job.running) {
            judgeProg.textContent = `judging ${job.done}/${job.total} with ${job.model}…`;
            return;
          }
          clearInterval(poll);
          if (job.judged != null) {
            toast(`judge scored ${job.judged}/${job.total} ${plural(job.total, "case")}` +
                  (job.errors?.length ? ` — ${job.errors.length} failed` : ""));
          }
          viewReview();
        } catch { clearInterval(poll); }
      }, 1500);
    } catch (err) { toast(err.message, "err"); judgeBtn.disabled = false; }
  };
  const agentBtn = el("button", { type: "button",
    "data-tip": "copy a ready-made instruction — paste it to Devin / any agent and it will drive the judge via the API" },
    "copy for agent");
  agentBtn.onclick = async () => {
    if (!judgeSel.value) return toast("no model selected", "err");
    const m = judgeSel.value;
    const scope = scopeSel.value;
    const body = scope ? `{"model":"${m}","for_model":"${scope}"}` : `{"model":"${m}"}`;
    const what = scope ? `pending review cases of model "${scope}"` : "all pending review cases";
    const text = [
      `QuantSieve (${location.origin}): judge ${what} with model "${m}".`,
      `Steps:`,
      `1. POST ${location.origin}/api/review/judge with body ${body}`,
      `2. Poll GET ${location.origin}/api/review/judge until job.running is false`,
      `3. Report job.judged/job.total and any job.errors to me.`,
      `Alternative CLI on this machine: qsieve judge -m '${m}'${scope ? ` --for-model '${scope}'` : ""}`,
      `Full API guide: GET ${location.origin}/api/agent`,
    ].join("\n");
    try {
      await navigator.clipboard.writeText(text);
      toast("agent instructions copied — paste them to your agent");
    } catch {
      toast("clipboard blocked — instructions:\n" + text, "err");
    }
  };
  app.append(el("div", { class: "card", style: "margin-bottom:14px;padding:10px 14px" },
    el("div", { style: "display:flex;gap:10px;align-items:center;flex-wrap:wrap" },
      el("span", { class: "dim", style: "font-size:12px" }, "judge with"),
      judgeSel,
      el("span", { class: "dim", style: "font-size:12px" }, "· pending for"),
      scopeSel, judgeBtn, agentBtn, judgeProg)));

  const queue = [...items];
  let idx = 0;

  const container = el("div");
  app.append(container);

  function show(i) {
    idx = Math.max(0, Math.min(queue.length - 1, i));
    const c = queue[idx];
    const gd = JSON.parse(c.grader_detail_json || "{}");
    container.innerHTML = "";

    const trEl = c.transcript_json ? transcriptEl(c.transcript_json) : null;
    const slider = el("input", { type: "range", min: 0, max: 100, value: c.score_human ?? 50 });
    const big = el("div", { class: "score-big" }, slider.value);
    const note = el("input", { placeholder: "note (optional)" });
    slider.oninput = () => { big.textContent = slider.value; big.className = "score-big " + scoreClass(+slider.value); };

    const submit = async (advance = true) => {
      await api.post("/api/review", { result_id: c.id, score: +slider.value, note: note.value || null });
      queue.splice(idx, 1);
      refreshReviewBadge();
      if (!queue.length) { viewReview(); return; }
      show(Math.min(idx, queue.length - 1));
    };

    const grid = el("div", { class: "review-grid" });
    grid.append(
      el("div", { class: "card" },
        el("h2", { style: "margin-top:0" }, "prompt"),
        el("pre", { class: "response-box" }, c.prompt_rendered)),
      el("div", { class: "card" },
        el("h2", { style: "margin-top:0" }, `response — ${c.model}`),
        el("pre", { class: "response-box" }, c.response || "(no response)")));
    appx(container,
      el("div", { class: "card", style: "margin-bottom:14px" },
        el("div", { style: "display:flex;gap:10px;align-items:center;flex-wrap:wrap" },
          el("span", { class: "chip cat" }, c.test_id),
          el("span", { class: "chip" }, c.case_id),
          el("span", { class: "chip runner-ollama" }, c.model),
          el("span", { class: "dim mono", style: "margin-left:auto" }, `${idx + 1} / ${queue.length}`))),
      grid,
      trEl
        ? el("div", { class: "card", style: "margin-top:14px" },
            el("h2", { style: "margin-top:0" }, "agent transcript — what it actually did"), trEl)
        : null,
      gd.stdout || gd.stderr
        ? el("div", { class: "card", style: "margin-top:14px" },
            el("h2", { style: "margin-top:0" }, "verify output"),
            el("pre", { class: "response-box" }, [gd.stderr, gd.stdout].filter(Boolean).join("\n").trim()))
        : null,
      gd.rubric || gd.reference
        ? el("div", { class: "card rubric", style: "margin-top:14px" },
            gd.rubric ? [el("h2", { style: "margin-top:0" }, "rubric"), el("pre", null, gd.rubric)] : null,
            gd.reference ? [el("h2", null, "reference answer"), el("pre", null, gd.reference)] : null)
        : null,
      el("div", { class: "card", style: "margin-top:14px" },
        el("div", { class: "slider-row" }, slider, big),
        el("div", { class: "review-btns" },
          note,
          el("button", { class: "primary", style: "white-space:nowrap", onclick: () => submit() }, "save & next"),
          el("button", { onclick: () => show(idx - 1) }, "← prev"),
          el("button", { onclick: () => show(idx + 1) }, "next →"))));

    const keyHandler = e => {
      if (e.target.tagName === "INPUT" && e.target.type !== "range" || e.target.tagName === "TEXTAREA") return;
      if (e.key === "ArrowLeft") { slider.value = +slider.value - 5; slider.oninput(); }
      else if (e.key === "ArrowRight") { slider.value = +slider.value + 5; slider.oninput(); }
      else if (e.key === "Enter") { submit(); }
    };
    document.addEventListener("keydown", keyHandler);
    routeCleanup = () => document.removeEventListener("keydown", keyHandler);
  }
  show(0);
}

// ---------------------------------------------------------------- router
const routes = [
  [/^#?\/?(\?.*)?$/, viewDashboard],
  [/^#\/tests\/?$/, viewTests],
  [/^#\/tests\/new$/, () => viewTestNew()],
  [/^#\/test\/([^/]+)\/edit$/, m => viewTestNew(decodeURIComponent(m[1]))],
  [/^#\/test\/([^/]+)$/, m => viewTestDetail(decodeURIComponent(m[1]))],
  [/^#\/launch/, viewLaunch],
  [/^#\/runs\/?$/, viewRuns],
  [/^#\/run\/([a-f0-9]+)(?:\?(.*))?$/, m => viewRunDetail(m[1], m[2])],
  [/^#\/review\/?$/, viewReview],
  [/^#\/compare/, () => {   // legacy link -> merged Compare page (vertical)
    const p = new URLSearchParams(location.hash.split("?")[1] || "");
    const ms = p.get("models");
    location.hash = "#/?orient=v" + (ms ? "&models=" + encodeURIComponent(ms) : "");
  }],
];

let routeGen = 0;
async function route() {
  const gen = ++routeGen;
  if (routeCleanup) { try { routeCleanup(); } catch {} routeCleanup = null; }
  const h = location.hash || "#/";
  for (const [re, fn] of routes) {
    const m = h.match(re);
    if (!m) continue;
    try { await fn(m); }
    catch (e) {
      if (gen !== routeGen) return;         // superseded — newer nav owns the page
      app.innerHTML = "";
      app.append(el("div", { class: "notice err" },
        `Couldn't load this view: ${e.message}`));
      refreshReviewBadge();
      return;
    }
    if (gen !== routeGen) return route();   // stale render — repaint for the current hash
    refreshReviewBadge();
    return;
  }
  viewDashboard();
}

// reflect the click instantly — the view may still be fetching
const NAV_OF = [["#/launch", "launch"], ["#/review", "review"],
                ["#/test", "tests"], ["#/run", "runs"]];
window.addEventListener("hashchange", () => {
  setActiveNav((NAV_OF.find(([p]) => location.hash.startsWith(p)) || [0, "dash"])[1]);
  route();
});
checkOllama();
route();
