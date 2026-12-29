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
const _fetch = (p, init) => fetch(p, { signal: AbortSignal.timeout(20000), ...init }).then(r => {
  if (r.status === 401) { location.href = "/login"; throw new Error("auth"); }
  return r;
});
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
// seconds until the first token: the smallest models answer faster than the rounding
const fmtTtft = s => s == null ? "–" : s < 0.1 ? "<0.1" : s;
const fmtDur = s => { s = Math.round(+s || 0);
  if (s < 60) return s + "s";
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (h) return m ? `${h}h${m}m` : `${h}h`;
  return sec ? `${m}m${sec}s` : `${m}m`; };

// stored times are UTC; people read their own clock
const fmtWhen = (iso, n = 16) => {
  const d = new Date(iso || "");
  if (isNaN(d)) return "";
  return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, n).replace("T", " ");
};
// field-median wall-clock of a whole test: every case counts, not just the first
const testMedian = (pacer, tid) =>
  Object.values(pacer[tid] || {}).reduce((a, b) => a + b, 0);

// minimal YAML highlighter — regexes, not a parser; good enough for test specs
function yamlHl(src) {
  const esc = s => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const hlVal = v => esc(v)
    .replace(/('[^']*'|"[^"]*")/g, '<span class="ys">$1</span>')
    .replace(/\b(true|false|null|~)\b/g, '<span class="yb">$1</span>')
    .replace(/(^|\s|\[|\{)(-?\d+\.?\d*)(?=\s|,|\]|$)/g, '$1<span class="yn">$2</span>');
  return src.split("\n").map(line => {
    const ci = line.search(/(^|\s)#/);
    const body = ci >= 0 ? line.slice(0, ci) : line;
    const comment = ci >= 0 ? line.slice(ci) : "";
    let out;
    const m = body.match(/^(\s*-?\s*)([A-Za-z0-9_.\-]+)(\s*):(.*)$/);
    if (m)
      out = `<span class="yp">${esc(m[1])}</span><span class="yk">${esc(m[2])}</span><span class="yp">${esc(m[3])}:</span>` + hlVal(m[4]);
    else {
      const lm = body.match(/^(\s*)(-)(\s+.*)?$/);
      out = lm ? `<span class="yp">${esc(lm[1])}-</span>` + hlVal(lm[3] || "") : hlVal(body);
    }
    return out + (comment ? `<span class="yc">${esc(comment)}</span>` : "");
  }).join("\n");
}
function yamlEl(src) {
  const p = el("pre", { class: "mono yaml" });
  p.innerHTML = yamlHl(src);
  return p;
}

// '✎' = score was set by human review or the LLM judge; a count follows
// when it marks more than one case.
// `note` carries provenance ('[judge <model>] …' or a human's note).
const ovMark = (tip, n) => el("sup", { class: "ov-mark",
  "data-tip": tip ? `override — ${tip}` : "score overridden by human review / judge" },
  "✎" + (n > 1 ? n : ""));
// per-case verdict tip — surfaces the masked auto score next to the human's
const humanTip = r => {
  const bits = [`human ${fmtScore(r.score_human)}`];
  if (r.score_auto != null && Math.round(r.score_auto) !== Math.round(r.score_human))
    bits.push(`auto ${fmtScore(r.score_auto)}`);
  if (r.human_note) bits.push(r.human_note);
  return bits.join(" · ");
};

function scoreCell(score, pending, nHuman, nFailed) {
  // one node per cell (the bar is ::before): a big matrix has 10,000 of these
  return el("span", { class: "scorebar " + scoreClass(score), style: `--s:${score ?? 0}%` },
    fmtScore(score),
    nHuman ? ovMark(`${plural(nHuman, "case")} scored by human review / judge`, nHuman) : null,
    pending ? el("span", { class: "chip", "data-tip": `${plural(pending, "case")} awaiting human review` }, `${pending}⧖`) : null,
    nFailed ? el("span", { class: "chip", "data-tip": `${plural(nFailed, "case")} errored or timed out — counted as 0` }, `${nFailed}⚠`) : null);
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

function toast(msg, kind = "ok", ms = kind === "err" ? 8000 : 4000) {
  let box = $("#toasts");
  if (!box) document.body.append(box = el("div", { id: "toasts", role: "status" }));
  const t = el("div", { class: `notice ${kind}` }, msg);
  box.append(t);
  setTimeout(() => t.remove(), ms);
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
// a tip that follows the pointer, for things drawn on a canvas; null hides it
function showTipAt(text, x, y) {
  _tip.classList.toggle("hidden", !text);
  if (!text) return;
  _tip.textContent = text;
  _tip.style.left = Math.max(6, Math.min(x - _tip.offsetWidth / 2, innerWidth - _tip.offsetWidth - 6)) + "px";
  _tip.style.top = (y - _tip.offsetHeight - 14) + "px";
}
document.addEventListener("scroll", () => { _tipFor = null; _tip.classList.add("hidden"); }, true);

// ---------------------------------------------------------------- modal
function showModal(...content) {
  const card = el("div", { class: "modal-card" }, ...content);
  const overlay = el("div", { class: "modal-overlay" }, card);
  const close = () => { overlay.remove(); document.removeEventListener("keydown", onKey); card.onclose?.(); };
  const onKey = e => { if (e.key === "Escape") close(); };
  overlay.addEventListener("mousedown", e => { if (e.target === overlay) close(); });
  document.addEventListener("keydown", onKey);
  document.body.append(overlay);
  card.querySelector("input,select,button")?.focus();
  return { card, close };
}

// themed replacement for window.confirm — resolves false on every dismiss path
function confirmBox(msg, { danger = false, ok = "confirm", title = "are you sure?" } = {}) {
  return new Promise(resolve => {
    const done = v => { close(); resolve(v); };
    const { card, close } = showModal(
      el("div", { class: "modal-head" },
        el("div", { style: "font-weight:600" }, title),
        el("button", { class: "chip", type: "button", onclick: () => done(false) }, "✕")),
      el("p", { style: "margin:4px 0 14px" }, msg),
      el("div", { class: "btn-row", style: "justify-content:flex-end" },
        el("button", { type: "button", onclick: () => done(false) }, "cancel"),
        el("button", { class: danger ? "danger" : "primary", type: "button",
          onclick: () => done(true) }, ok)));
    card.onclose = () => resolve(false);
  });
}

// Deletes a model for good. Shows first what would go and what stays, and asks
// whether to export the results. Resolves true once it is gone.
async function deleteModel(name) {
  let p;
  try { p = await api.get(`/api/models/${encodeURIComponent(name)}/removal`); }
  catch (err) { toast(err.message, "err"); return false; }
  return new Promise(resolve => {
    let gone = false;
    const n = p.results, some = n.runs + n.notes > 0;
    const doomed = p.files.filter(f => !f.used_by.length), shared = p.files.filter(f => f.used_by.length);
    const item = (what, ...info) => el("li", null, el("b", null, what), " ", info);
    const filesToo = el("input", { type: "checkbox" });
    filesToo.checked = true;
    const go = async (withExport, btn) => {
      const all = [...foot.querySelectorAll("button")];
      all.forEach(b => b.disabled = true);
      const label = btn.textContent;
      btn.textContent = "deleting…";
      try {
        const r = await api.del(`/api/models/${encodeURIComponent(p.name)}?export=${withExport}&files=${filesToo.checked}`);
        gone = true;
        forgetModel(p);
        close();
        toast(`${p.name} deleted` + (r.export ? `\nresults saved in ${r.export}` : ""), "ok", r.export ? 15000 : 4000);
        if (r.not_deleted.length) toast("could not delete\n" + r.not_deleted.join("\n"), "err");
      } catch (err) {
        toast(err.message, "err");
        all.forEach(b => b.disabled = false);
        btn.textContent = label;
      }
    };
    const cancel = el("button", { type: "button", onclick: () => close() }, "cancel");
    const foot = el("div", { class: "btn-row", style: "justify-content:flex-end" }, cancel);
    if (!p.busy) foot.append(...(some
      ? [el("button", { type: "button", class: "danger", onclick: e => go(false, e.target) }, "delete without export"),
         el("button", { type: "button", class: "danger solid", onclick: e => go(true, e.target) }, "export, then delete")]
      : [el("button", { type: "button", class: "danger solid", onclick: e => go(false, e.target) }, "delete")]));
    const { card, close } = showModal(
      el("div", { class: "modal-head" }, el("div", { style: "font-weight:600;overflow-wrap:anywhere" }, `Delete ${p.name}?`)),
      p.busy ? el("p", { class: "notice error" }, `Not possible now: ${p.busy}.`) : null,
      el("p", null, "This goes for good:"),
      el("ul", { class: "gone-list" },
        p.tags.length ? item("the model in ollama", p.tags.join(", "),
          p.weights_kept_for.length ? ` (its weights stay: ${p.weights_kept_for.join(", ")} uses them)` : `, ${p.size_gb} GB`) : null,
        p.config_entry ? item("its entry in config.toml") : null,
        doomed.length ? el("li", null, el("label", { class: "gone-files" }, filesToo, el("span", null,
          el("b", null, plural(doomed.length, "model file")), ` ${gb(doomed)}`,
          doomed.map(f => el("div", { class: "mono dim" }, f.path))))) : null,
        some ? item("all its results", [plural(n.runs, "run"), plural(n.cases, "answer"),
          n.notes ? plural(n.notes, "note") : null].filter(Boolean).join(", ")) : null),
      shared.length ? el("p", { class: "dim small" }, "Stays, because ", [...new Set(shared.flatMap(f => f.used_by))].join(", "),
        " uses it: ", shared.map(f => el("div", { class: "mono" }, f.path))) : null,
      p.config_entry && !p.files.length ? el("p", { class: "dim small" },
        "QuantSieve does not know where its model file is, so that stays on the disk. ",
        el("code", null, "files = [\"…\"]"), " in its config.toml entry would tell.") : null,
      some && !p.busy ? el("p", null, "Export the results first? You get a zip with a one-page report, all answers, a table and the raw data.") : null,
      foot);
    cancel.focus();
    card.onclose = () => resolve(gone);
  });
}
const gb = files => { const v = files.reduce((a, f) => a + f.size_gb, 0); return v >= 0.1 ? `${+v.toFixed(1)} GB` : "under 0.1 GB"; };

// what this page itself remembers about a deleted model
function forgetModel(p) {
  _models = null;
  for (const n of [p.name, ...p.tags]) {
    lbFilter.models?.delete(n);
    try { if (localStorage.getItem("qs-judge") === n) localStorage.removeItem("qs-judge"); } catch { /* private mode */ }
  }
  if (lbFilter.models && !lbFilter.models.size) lbFilter.models = null;
}

// model notes — free remarks + the gathered human/judge case-note feed
async function notesModal(model) {
  const { card, close } = showModal(el("div", { class: "loading" }, "loading…"));
  const [nd, rd] = await Promise.all([
    api.get(`/api/models/${encodeURIComponent(model)}/notes`).catch(() => null),
    api.get("/api/runs?limit=200").catch(() => null),
  ]);
  const notes = nd?.notes || [];
  const myRuns = (rd?.runs || []).filter(r => r.model === model);

  const runSel = el("select", null,
    el("option", { value: "" }, "general note"),
    myRuns.map(r => el("option", { value: r.id },
      `run ${r.id.slice(0, 8)} · ${fmtWhen(r.created_at, 10)}`)));
  const ta = el("textarea", { class: "note-ta", rows: 3,
    placeholder: "remark about this model — quirks, strengths, where it fails…" });
  const list = el("div", { class: "notes-list" });
  const paint = () => {
    list.innerHTML = "";
    if (!notes.length)
      list.append(el("div", { class: "dim", style: "padding:10px 0" },
        "no remarks yet — review notes land here too"));
    for (const n of notes) {
      const meta = el("div", { class: "note-meta dim" },
        fmtWhen(n.created_at),
        " · ", n.run_id
          ? el("a", { href: "#/run/" + n.run_id, onclick: () => close() },
              `run ${n.run_id.slice(0, 8)}`)
          : "general",
        n.kind === "case" ? ` · ${n.test_id}/${n.case_id}` : "");
      list.append(el("div", { class: "note-entry" },
        el("div", { class: "note-top" },
          n.kind === "case"
            ? el("span", { class: "chip score-chip " + scoreClass(n.score_human) },
                n.score_human != null ? Math.round(n.score_human) : "—")
            : el("span", { class: "chip" }, "note"),
          meta),
        el("div", { class: "note-txt" }, n.note)));
    }
  };
  paint();
  card.innerHTML = "";
  appx(card,
    el("div", { class: "modal-head" },
      el("div", { style: "font-weight:600" }, `🗒 ${model}`),
      el("button", { class: "chip", type: "button", onclick: () => close() }, "✕")),
    el("div", { class: "note-add" }, ta,
      el("div", { class: "btn-row", style: "justify-content:space-between" },
        runSel,
        el("button", { class: "primary", type: "button", onclick: async () => {
          const v = ta.value.trim();
          if (!v) return;
          try {
            await api.post(`/api/models/${encodeURIComponent(model)}/notes`,
              { note: v, run_id: runSel.value || null });
          } catch (err) { return toast(err.message, "err"); }
          notes.unshift({ kind: "note", note: v, run_id: runSel.value || null,
                          created_at: new Date().toISOString() });
          ta.value = "";
          paint();
          toast("note saved");
        } }, "add note"))),
    list);
}

// leaderboard cell → test details + rerun
let _models = null, _modelsAt = 0;
// what every engine offers: {models, missing, ollama}. Kept for a few seconds,
// so that opening one cell after the other does not ask each time.
async function modelList() {
  if (!_models || Date.now() - _modelsAt > 15000) {
    _models = await api.get("/api/models"); _modelsAt = Date.now();
  }
  return _models;
}
const canRun = m => m.engine === "ollama" || m.runnable;
const SERVER_STATE = {
  ready: ["running", "up and answering"],
  loading: ["loading", "reading its weights"],
  down: ["starts on demand", "not running; a run starts it and stops it again"],
  other: ["starts on demand", "its address serves another model now; a run swaps them"],
};
const serverState = m => canRun(m) ? SERVER_STATE[m.state]
  : ["not running", "start it yourself, or give its entry in config.toml a 'start' command"];
const modelHref = name => "#/model/" + encodeURIComponent(name);

async function cellModal(m, t, cell, lbModels) {
  const { card, close: _close } = showModal(el("div", { class: "loading" }, "loading…"));
  const close = () => { clearInterval(poll); _close(); };
  const models = await modelList().then(d => d.models.filter(canRun).map(x => x.name)).catch(() => []);
  let curModel = m.model;

  const modelSel = el("select", { style: "width:auto;flex:1 1 200px;min-width:0" },
    models.length ? models.map(name => el("option", { value: name, selected: name === m.model || null }, name))
                  : el("option", { value: m.model }, m.model));
  if (!models.includes(m.model) && models.length)
    modelSel.prepend(el("option", { value: m.model, selected: true }, m.model + " (not available)"));

  const cellFor = name =>
    cell && name === m.model ? cell : (lbModels?.find(x => x.model === name)?.tests[t?.id] ?? null);

  const labChips = Object.entries(t?.labels || {}).flatMap(([k, vs]) =>
    vs.map(v => el("a", { class: "chip label-chip", href: "#/?labels=" + encodeURIComponent(k + ":" + v) }, `${k}:${v}`)));

  const scoreBox = el("div");
  const casesBox = el("div", { class: "modal-cases" });
  const runLinkBox = el("div");
  const body = el("div");
  let chipsRow, rerunBtn;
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
    chipsRow = el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px" },
      t ? el("span", { class: "chip cat" }, t.category) : null,
      t ? el("span", { class: "chip runner-" + t.runner }, t.runner) : null,
      labChips),
    scoreBox,
    casesBox,
    runLinkBox,
    el("div", { class: "btn-row", style: "margin-top:14px;align-items:center" },
      el("span", { class: "dim", style: "font-size:12px" }, "rerun on"),
      modelSel,
      el("a", { class: "notes-chip", "data-tip": "model notes — remarks + review feed",
        onclick: () => notesModal(curModel) }, "🗒"),
      rerunBtn = el("button", { class: "primary", type: "button", onclick: () => rerun() }, "▶ rerun"),
      customLink),
    body);

  function setCustomLink(name) {
    customLink.href = `#/launch?tests=${encodeURIComponent(t?.id || "")}&models=${encodeURIComponent(name)}`;
  }

  async function rerun(caseId) {
    body.innerHTML = "";
    body.append(el("div", { class: "dim", style: "margin-top:10px" }, "launching…"));
    const options = caseId ? { cases: { [t.id]: [caseId] } } : {};
    const what = caseId ? `case '${caseId}'` : "this test";
    try {
      const r = await api.post("/api/launch", { tests: [t.id], models: [modelSel.value], options });
      body.innerHTML = "";
      body.append(el("div", { class: "notice ok", style: "margin-top:10px" },
        `queued — ${what} × ${modelSel.value} will run after any run in progress. `,
        el("a", { href: "#/run/" + r.run_ids[0], style: "color:inherit;font-weight:600" }, "watch it →")));
      refreshRunState();
    } catch (e) {
      body.innerHTML = "";
      body.append(el("div", { class: "notice err", style: "margin-top:10px" }, e.message));
    }
  }
  const rerunCase = cid => rerun(cid);

  // live rerun indicators — a queued/running run covering this cell turns the
  // ↻ into a status dot (● pulsing = executing, ● steady = scheduled) and
  // disables the rerun button; polled so it tracks other clients too.
  const caseInd = {};            // case_id -> indicator span, rebuilt per renderFor
  let activeRuns = [], prevActive = false;
  const cellRuns = () => activeRuns.filter(r => r.model === curModel && r.tests.includes(t?.id));
  const covers = (r, cid) => !r.cases || !(t.id in r.cases) || r.cases[t.id].includes(cid);
  const caseState = cid => cellRuns().some(r => r.status === "running" && covers(r, cid)) ? "running"
                         : cellRuns().some(r => r.status === "queued" && covers(r, cid)) ? "queued" : null;
  const testState = () => cellRuns().find(r => r.status === "running") ? "running"
                        : cellRuns().find(r => r.status === "queued") ? "queued" : null;

  function paintRunState() {
    for (const [cid, s] of Object.entries(caseInd)) {
      const st = caseState(cid);
      s.className = "rerun-one " + (st ? "run-dot " + st : "dim");
      s.textContent = st ? "●" : "↻";
      s.setAttribute("data-tip",
        st === "running" ? `rerun of '${cid}' executing now`
      : st === "queued"  ? `'${cid}' queued for rerun`
                         : `rerun only '${cid}' on ${curModel}`);
      s.onclick = st ? null : (ev => { ev.preventDefault(); ev.stopPropagation(); rerunCase(cid); });
    }
    const st = testState();
    rerunBtn.disabled = !!st;
    rerunBtn.replaceChildren(...[
      st ? el("span", { class: "run-dot " + st }, "● ") : null,
      st === "running" ? "rerunning…" : st === "queued" ? "queued" : "▶ rerun",
    ].filter(Boolean));
  }

  async function refreshRunState() {
    const d = await api.get("/api/runs?limit=100").catch(() => null);
    if (d) activeRuns = (d.runs || [])
      .filter(r => r.status === "queued" || r.status === "running")
      .map(r => ({ model: r.model, status: r.status,
                   tests: JSON.parse(r.test_ids_json || "[]"),
                   cases: JSON.parse(r.options_json || "{}").cases || null }));
    paintRunState();
    const now = !!testState() || Object.keys(caseInd).some(cid => caseState(cid));
    if (prevActive && !now) renderFor(curModel);  // a rerun just finished — pull fresh scores
    prevActive = now;
  }
  const poll = setInterval(refreshRunState, 4000);

  // spec cases — fetched once, reused across model switches
  const detP = t?.id ? api.get("/api/tests/" + encodeURIComponent(t.id)).catch(() => null) : Promise.resolve(null);

  function paintScore(c) {
    scoreBox.innerHTML = "";
    scoreBox.append(c
      ? el("div", { class: "modal-score" },
          el("span", { class: "score-num " + scoreClass(c.score), style: "font-size:26px" }, fmtScore(c.score)),
          c?.n_human ? ovMark(`${plural(c.n_human, "case")} scored by human review / judge`, c.n_human) : null,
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
         `latest run ${fmtWhen(c.run_at)} →`)));

    casesBox.innerHTML = "";
    casesBox.append(el("div", { class: "dim", style: "font-size:11px" }, "loading cases…"));
    const [det, cellData] = await Promise.all([
      detP,
      api.get(`/api/cell?model=${encodeURIComponent(name)}&test=${encodeURIComponent(t?.id || "")}`).catch(() => null),
    ]);
    if (curModel !== name) return; // switched models while loading — drop stale paint
    if (!chipsRow.querySelector(".ctx-chip")) {
      const d = det?.defaults || {};
      const effCtx = t?.runner === "opencode" ? Math.max(d.num_ctx || 0, 262144) : d.num_ctx;
      chipsRow.append(
        effCtx ? el("span", { class: "chip ctx-chip",
          "data-tip": `context cap — spec default ${d.num_ctx ?? "?"}` +
            (t?.runner === "opencode" && effCtx !== d.num_ctx ? `, floored to ${effCtx} for the opencode agent loop` : "") +
            " (overridable per launch)" }, `ctx ${effCtx}`) : null,
        d.timeout_s ? el("span", { class: "chip ctx-chip", "data-tip": `default case timeout = ${d.timeout_s}s` }, `⏱ ${fmtDur(d.timeout_s)}`) : null);
    }
    const results = {};
    (cellData?.cases || []).forEach(x => results[x.case_id] = x);
    // repaint the score box from the fresh run data — the leaderboard cell is
    // a snapshot and a human override just saved would otherwise look lost
    if (c && Object.keys(results).length) {
      const vals = Object.values(results);
      const scored = vals.filter(x => ["error", "timeout"].includes(x.status)
                                      || (x.score_human ?? x.score_auto) != null);
      paintScore({ ...c,
        score: scored.length
          ? scored.reduce((a, x) => a + (["error", "timeout"].includes(x.status) ? 0 : (x.score_human ?? x.score_auto)), 0) / scored.length
          : null,
        n: vals.length,
        pending: vals.filter(x => x.status === "needs_review").length,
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
      c ? `cases — expand to see prompt + ${cellData?.cases?.length ? "response" : "grading info"}`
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
        r?.duration_ms ? el("span", { class: "dim", style: "font-size:10.5px" }, fmtDur(r.duration_ms / 1000)) : null,
        el("span", { class: "tail" },
          score != null ? el("span", { class: "score-num " + scoreClass(score) }, fmtScore(score)) : null,
          r?.score_human != null ? ovMark(humanTip(r)) : null,
          sc?.timeout_s ? el("span", { class: "case-to", "data-tip": `case timeout = ${sc.timeout_s}s` }, `⏱ ${fmtDur(sc.timeout_s)}`) : null,
          r?.tps ? el("span", { class: "dim mono tps" }, `${r.tps} t/s`) : null,
          caseInd[cid] = el("span", { class: "dim rerun-one" }, "↻"),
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
    refreshRunState();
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
const busListeners = new Set();
let bus = null;
// A reload leaves the old stream open for a while. Six of those are all the
// connections a browser allows per host, and then every request hangs.
addEventListener("pagehide", () => bus?.close());
addEventListener("pageshow", e => { if (e.persisted) location.reload(); });
function connectBus() {
  bus = new EventSource("/api/events");
  let lost = false;
  bus.onerror = () => {
    lost = true;
    const n = $("#engine-status");
    n.textContent = "daemon unreachable — retrying"; n.className = "nav-right down";
  };
  bus.onopen = () => {
    if (!lost) return;
    lost = false;
    checkEngines();
    // whatever happened meanwhile, this page did not hear about it
    busListeners.forEach(fn => fn({ type: "resync" }));
  };
  bus.onmessage = e => {
    try {
      const ev = JSON.parse(e.data);
      if (ev.run_id) _heard.add(ev.run_id);
      busListeners.forEach(fn => fn(ev));
    } catch {}
  };
}

// ---------------------------------------------------------------- state
let routeCleanup = null;
const app = $("#app");

function setActiveNav(key) {
  $$("nav a[data-nav]").forEach(a => a.classList.toggle("active", a.dataset.nav === key));
}

async function refreshReviewBadge() {
  try {
    const { n } = await api.get("/api/review/count");
    const b = $("#review-badge");
    b.textContent = n;
    b.classList.toggle("hidden", n === 0);
  } catch {}
}

// A run from the CLI lives in another process and sends no events here. What
// changed since the last look at the list is told in its place, so that every
// page follows such a run as well.
const _heard = new Set();         // runs that do send events
let _known = null;                // run id -> the run as last seen
function tellChanges(runs) {
  const was = _known;
  _known = new Map(runs.map(r => [r.id, r]));
  if (!was) return;
  for (const r of runs) {
    const old = was.get(r.id);
    if (_heard.has(r.id) || (old?.status === r.status && old.n_done === r.n_done)) continue;
    const type = old?.status === r.status ? "case_done"
      : ["running", "queued"].includes(r.status) ? "run_start" : "run_done";
    busListeners.forEach(fn => fn({ type, run_id: r.id, n_done: r.n_done, polled: true }));
  }
}

// Runs and Speedtest carry a dot while something runs (pulsing) or only waits
// (steady). Runs from the CLI live in another process and send no events here,
// so this is polled too.
let _liveGen = 0;
async function refreshLiveNav() {
  const gen = ++_liveGen;
  let running = null, queued = 0, runs = null;
  try {
    ({ runs } = await api.get("/api/runs?limit=100"));
    running = runs.find(r => r.status === "running");
    queued = runs.filter(r => r.status === "queued").length;
  } catch {}                                // no answer: claim nothing
  if (gen !== _liveGen) return;             // a newer answer is on its way
  const state = running ? "running" : queued ? "queued" : null;
  const text = [running && `running: ${running.model}, ${running.n_done} of ${running.n_cases} done`,
    queued && `${plural(queued, "run")} waiting`].filter(Boolean).join(" · ");
  $$("nav .nav-live").forEach(n => {
    const count = running && n.parentElement.dataset.nav === "runs";
    n.className = "nav-live " + (state || "hidden");
    n.title = text;
    n.setAttribute("aria-label", text);
    if (!n.firstChild) n.append(el("span", {}, "●"), el("span", {}));
    n.firstChild.className = "run-dot " + (state || "");
    n.lastChild.textContent = count ? ` ${running.n_done}/${running.n_cases}` : "";
  });
  if (runs) tellChanges(runs);
}
busListeners.add(ev => {
  if (!ev.polled && ["run_start", "case_done", "run_done", "resync"].includes(ev.type)) refreshLiveNav();
});

// The label in the corner, and the panel behind it: what runs, on what, and
// what the numbers in the label stand for.
let _engines = null;
async function checkEngines() {
  const n = $("#engine-status");
  try {
    const { models, ollama } = await api.get("/api/models");
    const servers = models.filter(m => m.engine !== "ollama");
    const up = servers.filter(m => m.state === "ready" || m.state === "loading");
    const parts = [ollama.up ? `ollama ${models.length - servers.length}` : "ollama unreachable"];
    if (servers.length) parts.push(`servers ${servers.length}`);
    n.textContent = parts.join(" · ");
    n.className = "nav-right " + (ollama.up || up.length ? "ok" : "down");
    _engines = { servers, ollama, own: models.filter(m => m.engine === "ollama") };
  } catch {
    _engines = null;
    n.textContent = "daemon unreachable";
    n.className = "nav-right down";
  }
}

const enginePanel = (() => {
  const btn = $("#engine-status");
  const box = el("div", { id: "engine-panel", class: "hidden", role: "dialog", "aria-label": "Engines and models" });
  document.body.append(box);
  let pinned = false, timer = null, tick = null, now = null, nowAt = 0;
  const open = () => !box.classList.contains("hidden");
  const gb = x => x ? `${x >= 100 ? Math.round(x) : x} GB` : "";
  const ctx = n => n ? `${Math.round(n / 1024)}k context` : "";
  const facts = (...xs) => xs.filter(Boolean).join(" · ");
  const row = (state, name, sub, right) => el("div", { class: "ep-row " + state },
    el("span", { class: "ep-dot" }, "●"),
    el("div", { class: "ep-main" }, el("div", { class: "ep-name" }, name), el("div", { class: "ep-sub" }, sub)),
    el("span", { class: "ep-state" }, right));
  const head = (title, note) => el("div", { class: "ep-head" }, el("b", null, title), el("span", null, note));

  function runCard() {
    const r = now?.run;
    if (!r) return el("div", { class: "ep-idle" }, "No test is running. A test starts the model it needs by itself.");
    const s = r.case_started_at ? (Date.now() - new Date(r.case_started_at)) / 1000
      : r.started_at ? (Date.now() - new Date(r.started_at)) / 1000 - r.done_s : null;
    return el("a", { class: "ep-run", href: "#/run/" + r.id, onclick: () => close() },
      el("div", { class: "ep-name" }, el("span", { class: "live-dot" }, "● "), r.model),
      el("div", { class: "ep-sub" }, r.case_id ? `${r.test_id} / ${r.case_id}` : "loading the model"),
      r.case_id && s != null ? el("div", { class: "ep-bar" }, el("i", {
        style: `width:${r.limit_s ? Math.min(100, s / r.limit_s * 100) : 0}%` })) : null,
      el("div", { class: "ep-sub ep-split" },
        el("span", null, s == null || !r.case_id ? "" : fmtDur(s) + (r.limit_s ? ` of at most ${fmtDur(r.limit_s)}` : "")),
        el("span", null, `${r.n_done} of ${r.n_cases} done`)));
  }
  function paint() {
    if (!_engines) { box.replaceChildren(el("div", { class: "ep-idle" }, "The QuantSieve server does not answer.")); return; }
    const { servers, ollama, own } = _engines, scroll = box.scrollTop;
    const held = Object.fromEntries((now?.loaded || []).map(m => [m.name, m]));
    const isUp = m => m.state === "ready" || m.state === "loading";
    const hosts = new Set(servers.map(m => m.url));
    const mine = own.slice().sort((a, b) => !!held[b.name] - !!held[a.name] || b.size_gb - a.size_gb);
    const kids = now ? [head("Running test"), runCard()] : [];
    if (now?.gpus?.length) kids.push(head("Graphics cards"), ...now.gpus.map(g => el("div", { class: "ep-gpu" },
      el("div", { class: "ep-sub ep-split" }, el("span", null, `${g.index} · ${g.name}`),
        el("span", null, `${g.used_gb} of ${g.total_gb} GB · ${g.busy_pct}% busy · ${g.temp_c} °C · ${g.watts} W`)),
      el("div", { class: "ep-bar" }, el("i", { style: `width:${g.used_gb / g.total_gb * 100}%` })))));
    if (now?.cpu_watts != null) kids.push(el("div", { class: "ep-gpu" }, el("div", { class: "ep-sub ep-split" },
      el("span", null, "Processor"), el("span", null, `${now.cpu_watts} W`))));
    kids.push(head(`Ollama${now?.ollama_version ? " " + now.ollama_version : ""}`,
      ollama.up ? plural(own.length, "model") : "does not answer"));
    kids.push(...mine.map(m => { const l = held[m.name];
      return row(l ? "ready" : "", m.name, facts(m.parameter_size, m.quant, gb(m.size_gb),
        l && ctx(l.context_length)), l ? `running, ${gb(l.vram_gb)} on GPU` : "on disk"); }));
    if (servers.length) {
      kids.push(head("Servers", `${plural(servers.length, "model")} from config.toml`),
        el("div", { class: "ep-note" }, "Models outside Ollama, one entry each, run by engines like Basalt or llama.cpp. "
          + (servers.length > 1 && hosts.size === 1
            ? `All use ${servers[0].url.replace(/^https?:\/\//, "")}, so only one can run at a time.` : "")),
        ...servers.slice().sort((a, b) => isUp(b) - isUp(a)).map(m => row(isUp(m) ? m.state : "", m.name,
          facts(m.engine, m.quant, gb(m.size_gb), ctx(m.context_length), hosts.size > 1 && m.url.replace(/^https?:\/\//, "")),
          serverState(m)[0])));
    }
    kids.push(el("a", { class: "ep-foot", href: "#/launch", onclick: () => close() }, "Start a test or manage models →"));
    box.replaceChildren(...kids);
    box.scrollTop = scroll;
  }
  async function load() {
    // an older server has no /api/now: the panel then shows the rest
    const [, n] = await Promise.all([checkEngines(), api.get("/api/now").catch(() => null)]);
    now = n; nowAt = Date.now();
    if (open()) paint();
  }
  function show() {
    clearTimeout(timer);
    if (open()) return;
    box.classList.remove("hidden");
    btn.setAttribute("aria-expanded", "true");
    paint(); load();
    tick = setInterval(() => Date.now() - nowAt > 3000 ? load() : paint(), 1000);
  }
  function close() {
    pinned = false;
    clearTimeout(timer); clearInterval(tick);
    box.classList.add("hidden");
    btn.setAttribute("aria-expanded", "false");
  }
  // the mouse opens it, and may cross the gap to the panel; a click keeps it open
  for (const n of [btn, box]) {
    n.addEventListener("pointerenter", e => { if (e.pointerType === "mouse") { clearTimeout(timer); timer = setTimeout(show, open() ? 0 : 120); } });
    n.addEventListener("pointerleave", () => { clearTimeout(timer); if (!pinned) timer = setTimeout(close, 250); });
  }
  btn.addEventListener("click", () => { if (pinned) close(); else { show(); pinned = true; } });
  document.addEventListener("pointerdown", e => { if (open() && !box.contains(e.target) && !btn.contains(e.target)) close(); });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && open()) close(); });
  return { close };
})();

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
  const clearBtn = el("button", { class: "chip clear-filters", type: "button" },
    el("span", { class: "clear-x" }, "✕"), " clear filters");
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

  const [lb, tdata, missing, pacerD] = await Promise.all([
    api.get("/api/leaderboard"), api.get("/api/tests"),
    modelList().then(d => new Set(d.missing.map(m => m.name))).catch(() => new Set()),
    api.get("/api/pacer").catch(() => ({ pacer: {} }))]);
  const pacer = pacerD.pacer || {};
  // names with results that no engine offers any more — renamed or deleted
  const gone = name => missing.has(name);
  const goneMark = () => el("span", { class: "gone-mark",
    "data-tip": "no engine has this model any more — relink or delete its results on the Launch tab" }, "†");
  const tests = tdata.tests;
  const testsById = new Map(tests.map(t => [t.id, t]));
  const cats = {};
  tests.forEach(t => { (cats[t.category] = cats[t.category] || []).push(t.id); });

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

  const modelBox = el("div", { class: "facet-row model-chips", style: "margin-top:6px" },
    el("span", { class: "facet-key" }, "models:"));
  function paintModelChips() {
    const at = modelBox.scrollTop;
    requestAnimationFrame(() => { modelBox.scrollTop = at; });
    modelBox.innerHTML = "";
    modelBox.append(el("span", { class: "facet-key" }, "models:"));
    modelBox.append(el("span", { class: "sel-links" },
      el("a", { href: "#", onclick: e => { e.preventDefault(); lbFilter.models = null; paintModelChips(); applyFilter(); } }, "all"),
      " · ",
      el("a", { href: "#", onclick: e => { e.preventDefault(); lbFilter.models = new Set(); paintModelChips(); applyFilter(); } }, "none")));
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
  let nTests = 0;          // visible tests that any model has run
  const agg = m => {
    const s = scoresOf(m, visibleIds);
    return { ...s, partial: s.ran < ENOUGH * nTests };
  };
  const byOverall = (a, b) => agg(a).partial - agg(b).partial
    || (agg(b).overall ?? -1) - (agg(a).overall ?? -1) || a.model.localeCompare(b.model);
  const partialMark = m => { const s = agg(m);
    return s.partial ? el("span", { class: "chip partial", "data-tip":
      `ran ${s.ran} of ${nTests} tests, so its overall score does not compare with the others` }, `${s.ran}/${nTests}`) : null; };

  // Speedtest column — projected lap over the visible tests: the model's real
  // wall-clock where it ran a test, the field median where it didn't (~ marks
  // rows containing estimates — keeps laps comparable across coverage gaps)
  let curCols = [];
  const projMed = tid => testMedian(pacer, tid);
  const modelLap = m => {
    let s = 0, est = 0;
    for (const ct of curCols) {
      const v = m.tests[ct.id]?.time_ms;
      if (v != null) s += v;
      else { est++; s += projMed(ct.id); }
    }
    return s ? { ms: s, est } : null;
  };
  const lapTip = l => l.est
    ? `projected lap — ${plural(l.est, "test")} estimated from the field median so laps stay comparable across models with different coverage · click for the Speedtest tab`
    : "Speedtest — total case wall-clock over visible tests · click for the speed tab";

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
    if (key === "time") return modelLap(m)?.ms ?? null;
    return m.tests[key]?.score ?? null; // test columns
  };

  const tblBox = el("div");
  const sieve = Sieve.create({
    onPick: (name, tid) => {
      const m = lb.models.find(x => x.model === name);
      if (tid) return cellModal(m, testsById.get(tid), m.tests[tid], lb.models);
      lbFilter.models = new Set([name]); lbFilter.orient = "v";
      paintOrient(); paintModelChips(); applyFilter();
    },
    tip: showTipAt,
  });
  app.prepend(sieve.el);
  const tradeBox = el("div");
  app.append(tblBox, tradeBox);

  function paintTradeoff(visModels) {
    tradeBox.innerHTML = "";
    const pts = visModels.map(m => {
      const own = Object.entries(m.tests).filter(([tid, c]) => visibleIds.has(tid) && c.time_ms != null);
      const n = own.reduce((a, [, c]) => a + c.n, 0);
      return { name: m.model, y: agg(m).overall, partial: agg(m).partial, engine: engineOf(m.meta || {}),
               s: n ? own.reduce((a, [, c]) => a + c.time_ms, 0) / n / 1000 : null,
               tps: m.perf?.avg_tps ?? null, n: own.length };
    });
    const c = tradeoffChart(pts);
    if (c) tradeBox.append(c);
  }

  function applyFilter() {
    visibleIds.clear();
    const colTests = [];
    Object.keys(cats).sort().forEach(c => cats[c].forEach(tid => {
      const t = tests.find(x => x.id === tid);
      if (testMatches(t, lbFilter.sel, lbFilter.q)) { visibleIds.add(tid); colTests.push({ id: tid, cat: c }); }
    }));
    curCols = colTests;
    const nVis = colTests.length;
    nTests = new Set(lb.models.flatMap(m => Object.keys(m.tests).filter(t => visibleIds.has(t)))).size;
    const visModels = lbFilter.models === null
      ? lb.models : lb.models.filter(m => lbFilter.models.has(m.model));
    bar.countEl.textContent = `${nVis}/${tests.length} tests · ${visModels.length}/${lb.models.length} models`;
    bar.clearBtn.style.display = (nVis !== tests.length || lbFilter.q.trim() || Object.keys(lbFilter.sel).length || lbFilter.models !== null) ? "" : "none";
    syncURL();
    tblBox.innerHTML = "";
    sieve.set(visModels.slice().sort(byOverall).map(m => ({ model: m.model, overall: agg(m).overall, partial: agg(m).partial,
        cells: Object.entries(m.tests).filter(([tid]) => visibleIds.has(tid))
          .map(([test, c]) => ({ test, group: c.category.split("/")[0], n: c.n, score: c.score })) }))
      .filter(m => m.cells.length));
    if (!visModels.length) {
      tblBox.append(el("div", { class: "card", style: "text-align:center;padding:30px" },
        el("p", { class: "dim" }, "No models selected — toggle some in the model chips above.")));
      return;
    }
    if (lbFilter.orient === "v") renderVertical(colTests, visModels);
    else renderHorizontal(colTests, visModels);
    paintTradeoff(visModels);
  }

  // ================================================== horizontal: models as rows
  function renderHorizontal(colTests, visModels) {
    // a vertical-mode sort key (a model name or "test") is meaningless here — reset
    const sortable = new Set(["model", "quant", "params", "tps", "ttft", "overall", "time", ...colTests.map(ct => ct.id)]);
    if (!sortable.has(lbSort.key)) lbSort = { key: "overall", dir: -1 };
    const cols = [
      { key: "model", label: "model" },
      { key: "quant", label: "quant", cls: "hide-sm" },
      { key: "params", label: "params", cls: "num hide-sm", title: "total parameters as the engine reports them — can differ from the size in the name" },
      { key: "tps", label: "t/s", cls: "num hide-sm", title: "mean tokens/second (eval speed)" },
      { key: "ttft", label: "ttft s", cls: "num hide-sm", title: "mean time to first token, seconds" },
      { key: "overall", label: "overall", cls: "num", title: "mean of category means over visible tests" },
      ...colTests.map(ct => {
        const t = tests.find(x => x.id === ct.id);
        const lab = Object.entries(t?.labels || {}).map(([k, vs]) => vs.map(v => `${k}:${v}`).join("|")).join(" ");
        return { key: ct.id, cls: "num" + (ct.first ? " cat-first" : ""), title: ct.id + (lab ? " · " + lab : ""),
                 label: ct.id.replace(/^(en|pl|agentic)-/, "") };
      }),
      { key: "time", label: "⏱", cls: "num", title: "Speedtest — total case wall-clock over visible tests · click a cell for the speed tab" },
    ];

    const tbl = el("table");
    const catRow = el("tr", { class: "cat-head" }, el("th"),
      ["hide-sm", "hide-sm", "hide-sm", "hide-sm"].map(c => el("th", { class: c })), el("th"));
    let lastCat = null, span = 0;
    colTests.forEach((ct, i) => {
      ct.first = i === 0 || colTests[i - 1].cat !== ct.cat;
      if (ct.cat === lastCat) { span++; return; }
      if (lastCat !== null) catRow.append(el("th", { colspan: span }, lastCat));
      lastCat = ct.cat; span = 1;
    });
    if (lastCat !== null) catRow.append(el("th", { colspan: span }, lastCat));
    catRow.append(el("th"));   // the ⏱ column has no category — keep cell for alignment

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
        if (lbSort.key === "overall" && agg(a).partial !== agg(b).partial) return agg(a).partial - agg(b).partial;
        if (av == null) return 1;   // empty cells always sink to the bottom
        if (bv == null) return -1;
        const d = typeof av === "string" ? av.localeCompare(bv) : av - bv;
        return lbSort.dir * d || a.model.localeCompare(b.model);
      }).forEach(m => {
        const { overall } = agg(m);
        const tr = el("tr", null,
          el("td", { class: "pick mcell", "data-tip": m.model + " — click for everything about this model" }, el("span", { class: "model-name" }, m.model),
            gone(m.model) ? goneMark() : null),
          el("td", { class: "hide-sm pick" }, el("span", { class: "chip", "data-tip": "ran on " + engineOf(m.meta || {}) }, m.meta?.quantization_level || "?")),
          el("td", { class: "num dim hide-sm pick" }, m.meta?.parameter_size || "?"),
          el("td", { class: "num dim hide-sm pick" }, m.perf?.avg_tps ?? "–"),
          el("td", { class: "num dim hide-sm pick" }, fmtTtft(m.perf?.avg_ttft_s)),
          el("td", { class: "num overall pick", "data-tip": "mean of category means over visible tests" },
            el("span", { class: "part-row" }, partialMark(m),
              el("span", { class: "score-num " + (agg(m).partial ? "dim" : scoreClass(overall)) }, fmtScore(overall)))),
          colTests.map(ct => {
            const cell = m.tests[ct.id];
            const td = el("td", { class: "num lb-cell" + (ct.first ? " cat-first" : ""),
              "data-tip": `${ct.id} · ${m.model} — click for details / rerun` });
            if (cell) td.append(scoreCell(cell.score, cell.pending, cell.n_human, cell.n_failed));
            else td.append("–"), td.classList.add("dim");
            td.onclick = e => { e.stopPropagation(); cellModal(m, testsById.get(ct.id), cell, lb.models); };
            return td;
          }),
          (() => {
            const l = modelLap(m);
            const td = el("td", { class: "num dim mono lb-cell",
              "data-tip": l ? lapTip(l) : "no timing data" },
              l ? (l.est ? "~" : "") + fmtDur(l.ms / 1000) : "–");
            td.onclick = e => { e.stopPropagation(); location.hash = "#/speedtest"; };
            return td;
          })());
        tr.dataset.tip = "click for everything about this model";
        tr.onclick = () => { location.hash = modelHref(m.model); };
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
    const models = visModels.slice().sort(byOverall);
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
          return el("td", { class: "num" }, el("span", { class: "part-row" }, partialMark(m),
            el("span", { class: "score-num " + (agg(m).partial ? "dim" : scoreClass(v)) }, fmtScore(v))));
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
              if (cell) td.append(scoreCell(cell.score, cell.pending, cell.n_human, cell.n_failed));
              else td.append("–"), td.classList.add("dim");
              td.onclick = e => { e.stopPropagation(); cellModal(m, t, cell, lb.models); };
              return td;
            })));
        });
      });
      // Speedtest row — projected lap over visible tests (~ = median estimates)
      tbody.append(el("tr", { class: "vcat-head" },
        el("th", null, "⏱ time"),
        models.map(m => {
          const l = modelLap(m);
          return el("td", { class: "num dim mono",
            "data-tip": l ? lapTip(l) : "no timing data" },
            l ? (l.est ? "~" : "") + fmtDur(l.ms / 1000) : "–");
        })));
    }
    tblBox.append(el("div", { class: "card table-scroll" }, tbl));
    paintArrows();
    paintBody();
  }

  applyFilter();

  // live refresh: when a queued/running benchmark finishes, repaint scores
  const onDone = async ev => {
    if (ev.type !== "run_done" && ev.type !== "resync") return;
    try { lb.models = (await api.get("/api/leaderboard")).models; applyFilter(); } catch {}
  };
  busListeners.add(onDone);
  routeCleanup = () => busListeners.delete(onDone);

}

// ---------------------------------------------------------- scoring
// Test scores (weighted) make a category, categories make the overall score.
// `ran` is how many of the tests in sight the model has a score for.
function scoresOf(m, visible) {
  const by = {};
  let ran = 0;
  for (const [tid, c] of Object.entries(m?.tests || {})) {
    if (visible && !visible.has(tid)) continue;
    ran++;
    const k = by[c.category] = by[c.category] || { sum: 0, w: 0 };
    if (c.score != null) { k.sum += c.score * (c.weight ?? 1); k.w += c.weight ?? 1; }
  }
  const catAvg = {};
  for (const [c, k] of Object.entries(by)) catAvg[c] = k.w ? k.sum / k.w : null;
  const all = Object.values(catAvg).filter(v => v != null);
  return { catAvg, ran, overall: all.length ? all.reduce((a, b) => a + b, 0) / all.length : null };
}
// Three easy tests must not beat a full set, so a model that ran less than
// this share of the tests is listed after those that ran them.
const ENOUGH = 0.8;

// ---------------------------------------------------------- quality vs speed
const engineOf = meta => meta.engine ? `${meta.engine} ${meta.engine_version || ""}`.trim()
  : meta.ollama_version ? "ollama " + meta.ollama_version : "ollama";

const svg = (tag, attrs, ...kids) => {
  const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v != null) n.setAttribute(k, v);
  kids.flat().forEach(k => k != null && n.append(k));
  return n;
};

// One dot per model. The line joins the models that no other one beats on
// both counts, so everything below it has a better choice.
let tradeAxis = "s";
function tradeoffChart(all) {
  const AX = {
    s: { get: p => p.s, better: -1, label: "average time per case", tick: v => v < 60 ? `${v}s` : `${v / 60}m`,
         ticks: [0.5, 1, 2, 5, 10, 20, 60, 120, 300, 600, 1200], tip: p => `${fmtDur(p.s)} per case` },
    tps: { get: p => p.tps, better: 1, label: "writing speed, tokens per second", tick: v => String(v),
           ticks: [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000], tip: p => `${p.tps} tok/s` },
  };
  if (all.filter(p => p.y != null && p.s).length < 2) return null;
  const holder = el("div", { class: "trade" });
  const btns = Object.entries({ s: "time per case", tps: "tokens per second" }).map(([k, lab]) => {
    const b = el("button", { type: "button", class: "chip facet-chip" + (tradeAxis === k ? " on" : "") }, lab);
    b.onclick = () => { tradeAxis = k; btns.forEach(x => x.classList.toggle("on", x === b)); paint(); };
    return b;
  });
  const card = el("div", { class: "card", style: "margin-top:14px" },
    el("div", { class: "trade-head" },
      el("h2", { style: "margin:0" }, "quality against speed"), el("span", { class: "grow" }), btns),
    el("p", { class: "dim small" },
      "The line joins the best choices: no other model is both better and faster. A hollow dot ran only part of the tests. Models that think write a lot before they answer, so time per case says more than tokens per second."),
    holder);

  function paint() {
    const ax = AX[tradeAxis];
    const pts = all.filter(p => p.y != null && ax.get(p) > 0);
    const W = Math.max(320, Math.min(1420, holder.clientWidth || 900)), H = W < 600 ? 320 : 380;
    const M = { l: 40, r: 24, t: 14, b: 42 };
    holder.innerHTML = "";
    if (!pts.length) { holder.append(el("p", { class: "dim" }, "No timing data yet.")); return; }
    const lx = pts.map(p => Math.log10(ax.get(p)));
    let lo = Math.min(...lx), hi = Math.max(...lx);
    const pad = Math.max(0.08, (hi - lo) * 0.08); lo -= pad; hi += pad;
    const X = v => {                       // the better end is always on the right
      const f = (Math.log10(v) - lo) / (hi - lo);
      return M.l + (ax.better > 0 ? f : 1 - f) * (W - M.l - M.r);
    };
    const Y = v => M.t + (1 - v / 100) * (H - M.t - M.b);
    const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, role: "img",
      "aria-label": `Overall score against ${ax.label}` });
    [0, 25, 50, 75, 100].forEach(v => s.append(
      svg("line", { x1: M.l, x2: W - M.r, y1: Y(v), y2: Y(v), class: "ax-grid" }),
      svg("text", { x: M.l - 8, y: Y(v) + 4, "text-anchor": "end", class: "ax-txt" }, v)));
    ax.ticks.filter(v => Math.log10(v) > lo && Math.log10(v) < hi).forEach(v => s.append(
      svg("text", { x: X(v), y: H - M.b + 18, "text-anchor": "middle", class: "ax-txt" }, ax.tick(v))));
    s.append(svg("text", { x: W - M.r, y: H - 6, "text-anchor": "end", class: "ax-txt" }, ax.label + " — faster to the right"));

    const best = pts.slice().sort((a, b) => X(ax.get(b)) - X(ax.get(a)) || b.y - a.y);
    let top = -1; const front = [];
    best.forEach(p => { if (p.y > top && !p.partial) { top = p.y; front.push(p); } });
    if (front.length > 1) s.append(svg("polyline", { class: "trade-front",
      points: front.map(p => `${X(ax.get(p))},${Y(p.y)}`).join(" ") }));

    // labels: right of the dot, or wherever nothing is in the way
    const boxes = pts.map(p => ({ x: X(ax.get(p)) - 8, y: Y(p.y) - 8, w: 16, h: 16 }));
    const hit = b => boxes.some(o => b.x < o.x + o.w && b.x + b.w > o.x && b.y < o.y + o.h && b.y + b.h > o.y);
    front.concat(pts.filter(p => !front.includes(p))).forEach(p => {
      const x = X(ax.get(p)), y = Y(p.y), name = p.name.replace(/^.*\//, "").replace(/-instruct|-it|-q\d_K_M|:latest/g, "");
      const w = name.length * 6.7 + 4;
      const spot = [[12, 4, "start"], [-12, 4, "end"], [0, -13, "middle"], [0, 21, "middle"],
                    [12, -11, "start"], [-12, -11, "end"], [12, 19, "start"], [-12, 19, "end"]]
        .map(([dx, dy, a]) => ({ dx, dy, a, b: {
          x: x + dx - (a === "end" ? w : a === "middle" ? w / 2 : 0), y: y + dy - 11, w, h: 14 } }))
        .find(c => c.b.x > M.l && c.b.x + w < W - 4 && c.b.y > 0 && c.b.y + 14 < H - M.b && !hit(c.b));
      const g = svg("g", { class: "trade-pt" + (front.includes(p) ? " front" : p.partial ? " part" : ""), tabindex: 0 },
        svg("circle", { cx: x, cy: y, r: 16, fill: "transparent" }),
        svg("circle", { cx: x, cy: y, r: 6, class: "dot" }),
        spot ? svg("text", { x: x + spot.dx, y: y + spot.dy, "text-anchor": spot.a }, name) : null);
      if (spot) boxes.push(spot.b);
      const tip = () => showTipAt(`${p.name} · overall ${fmtScore(p.y)} · ${ax.tip(p)} · ${plural(p.n, "test")}${p.partial ? " only" : ""} · ${p.engine}`,
        s.getBoundingClientRect().left + x, s.getBoundingClientRect().top + y);
      g.addEventListener("mouseenter", tip); g.addEventListener("focus", tip);
      g.addEventListener("mouseleave", () => showTipAt(null)); g.addEventListener("blur", () => showTipAt(null));
      g.addEventListener("click", () => { showTipAt(null); location.hash = modelHref(p.name); });
      g.addEventListener("keydown", e => { if (e.key === "Enter") location.hash = modelHref(p.name); });
      s.append(g);
    });
    holder.append(s);
  }
  requestAnimationFrame(paint);
  return card;
}

// graphics cards and processor together; older runs know only the cards
const whOf = t => (t.gpu_wh || 0) + (t.cpu_wh || 0);
const fmtWh = wh => wh >= 1000 ? `${(wh / 1000).toFixed(1)} kWh` : `${Math.round(wh * 10) / 10} Wh`;

// what a run took from the machine, in words
function costLine(t) {
  if (!t.gpu_watt_avg && !t.vram_gb) return null;
  const bits = [
    t.vram_gb ? ["video memory", `${t.vram_gb} GB`, "the most it held at once, without what the desktop uses"] : null,
    t.ram_gb >= 1 ? ["RAM", `${t.ram_gb} GB`, "how much free memory went down"] : null,
    t.gpu_watt_avg ? ["GPU power", `${t.gpu_watt_avg} W`, `average over the run, peak ${t.gpu_watt_max} W, all GPUs together`] : null,
    t.cpu_watt_avg ? ["CPU power", `${t.cpu_watt_avg} W`, "average over the run, by the processor's own counter"] : null,
    t.gpu_wh ? [t.cpu_wh == null ? "GPU energy" : "energy", fmtWh(whOf(t)), "for the whole run: " + (t.cpu_wh == null
      ? "the graphics cards" : `graphics cards ${fmtWh(t.gpu_wh)}, processor ${fmtWh(t.cpu_wh)}`)
      + ". The rest of the PC can't be measured."] : null,
    t.gpu_mhz_max ? ["GPU clock", `${t.gpu_mhz_max} MHz`, `the highest seen; it tells whether a clock limit was on. Hottest: ${t.gpu_temp_max}°C`] : null,
  ].filter(Boolean);
  return el("div", { class: "cost" }, bits.map(([k, v, tip]) =>
    el("span", { "data-tip": tip }, el("span", { class: "dim" }, k + " "), v)));
}

// ---------------------------------------------------------- one model
async function viewModel(name) {
  setActiveNav("dash");
  app.innerHTML = "";
  const [p, lb] = await Promise.all([
    api.get(`/api/models/${encodeURIComponent(name)}/profile`), api.get("/api/leaderboard")]);
  const median = a => { a = a.slice().sort((x, y) => x - y); const m = a.length >> 1;
    return !a.length ? null : a.length % 2 ? a[m] : (a[m - 1] + a[m]) / 2; };

  const catsOf = m => scoresOf(m).catAvg, overall = m => scoresOf(m).overall;
  const nTests = new Set(lb.models.flatMap(m => Object.keys(m.tests))).size;
  const whole = m => scoresOf(m).ran >= ENOUGH * nTests;
  const me = lb.models.find(m => m.model === name);
  const rank = lb.models.map(m => ({ m, o: overall(m) })).filter(x => x.o != null && whole(x.m)).sort((a, b) => b.o - a.o);
  const place = rank.findIndex(x => x.m === me) + 1;
  const meta = me?.meta || JSON.parse(p.runs[0]?.model_meta_json || "{}");

  app.append(el("div", { class: "page-head" },
    el("h1", null, name), el("span", { class: "grow" }),
    el("a", { class: "btn", href: "#/?orient=v&models=" + encodeURIComponent(name) }, "all tests"),
    el("button", { type: "button", onclick: () => notesModal(name) }, "notes"),
    el("a", { class: "btn", href: `/api/models/${encodeURIComponent(name)}/export`, download: "",
      "data-tip": "all results of this model as a zip: a one-page report, all answers, a table, the raw data" }, "export"),
    el("button", { type: "button", class: "danger",
      onclick: async () => { if (await deleteModel(name)) location.hash = "#/"; } }, "delete"),
    el("a", { class: "btn primary", href: "#/launch?models=" + encodeURIComponent(name) }, "run tests")));
  app.append(el("div", { class: "facet-row", style: "margin-bottom:14px" },
    [["engine", engineOf(meta)], ["", meta.quantization_level], ["", meta.parameter_size && meta.parameter_size + " parameters"],
     ["", meta.size_gb && meta.size_gb + " GB"], ["", meta.context_length && Math.round(meta.context_length / 1024) + "k context"]]
      .filter(([, v]) => v).map(([c, v]) => el("span", { class: "chip " + c }, v))));

  const cs = p.cases;
  if (!cs.length) {
    app.append(el("div", { class: "card empty-state" }, el("div", { class: "empty-title" }, "No finished run yet")));
  }
  const done = cs.filter(c => c.duration_ms != null);
  const chars = cs.reduce((a, c) => a + c.thinking_chars + c.answer_chars, 0);
  const think = chars ? cs.reduce((a, c) => a + c.thinking_chars, 0) / chars * 100 : 0;
  const late = cs.filter(c => c.status === "timeout").length;
  const cut = cs.filter(c => c.done_reason === "length").length;
  const loops = cs.filter(c => c.done_reason === "loop").length;
  // the largest run says most about what the model needs
  const costly = p.runs.filter(r => r.status === "completed").map(r => ({ r, t: JSON.parse(r.telemetry_json || "{}") }))
    .filter(x => x.t.gpu_wh && x.r.n_done).sort((a, b) => b.r.n_cases - a.r.n_cases)[0];
  const tile = (label, value, sub, cls) => value == null ? null : el("div", { class: "tile" },
    el("div", { class: "tile-l" }, label), el("div", { class: "tile-v " + (cls || "") }, value), el("div", { class: "tile-s" }, sub || ""));
  const r1 = v => v == null ? null : v >= 100 ? Math.round(v) : Math.round(v * 10) / 10;
  if (cs.length) app.append(el("div", { class: "tiles" },
    tile("overall", fmtScore(overall(me)), place ? `place ${place} of ${rank.length}` : `ran ${scoresOf(me).ran} of ${nTests} tests, no place yet`, scoreClass(overall(me))),
    tile("cases fully solved", `${cs.filter(c => c.score >= 99.5).length}/${cs.length}`, [late ? plural(late, "timeout") : null, cut ? `${cut} cut off` : null, loops ? `${loops} stuck in a loop` : null].filter(Boolean).join(" · ") || "every case got an answer"),
    tile("writing speed", r1(median(cs.map(c => c.tps).filter(Boolean))), "tokens per second, median"),
    tile("reading speed", r1(median(cs.map(c => c.prompt_tps).filter(Boolean))), "tokens per second, median"),
    tile("time per case", done.length ? fmtDur(median(done.map(c => c.duration_ms)) / 1000) : null, done.length ? `median · longest ${fmtDur(Math.max(...done.map(c => c.duration_ms)) / 1000)}` : ""),
    tile("thinking", Math.round(think) + "%", "of all text it wrote in chat tests"),
    costly ? tile("video memory", costly.t.vram_gb + " GB", costly.t.ram_gb >= 1 ? `and ${costly.t.ram_gb} GB of RAM` : "most at once") : null,
    costly ? tile(costly.t.cpu_wh == null ? "GPU energy" : "energy", r1(whOf(costly.t) / costly.r.n_done) + " Wh",
      `per case · GPU ${costly.t.gpu_watt_avg} W${costly.t.cpu_watt_avg ? `, CPU ${costly.t.cpu_watt_avg} W` : ""} on average`) : null));

  // ---- category bars, with the other models' median as a mark
  const mine = catsOf(me), others = lb.models.filter(m => m !== me).map(catsOf);
  const cats = Object.keys(mine).filter(c => mine[c] != null).sort((a, b) => mine[b] - mine[a]);
  if (cats.length) app.append(el("div", { class: "card" },
    el("h2", { style: "margin-top:0" }, "strengths"),
    el("p", { class: "dim small" }, "Score per category. The mark shows the median of the other models."),
    el("div", { class: "cbars" }, cats.map(c => {
      const f = median(others.map(o => o[c]).filter(v => v != null));
      return el("a", { class: "cbar", href: `#/?orient=v&models=${encodeURIComponent(name)}`,
        "data-tip": `${c}: ${fmtScore(mine[c])}` + (f != null ? ` · other models, median ${fmtScore(f)}` : "") },
        el("span", { class: "cbar-n" }, c),
        el("span", { class: "cbar-t" }, el("span", { class: "cbar-f", style: `width:${mine[c]}%` }),
          f != null ? el("span", { class: "cbar-m", style: `left:${f}%` }) : null),
        el("span", { class: "cbar-v" }, fmtScore(mine[c])));
    }))));

  // ---- where it differs from the others
  const known = cs.filter(c => c.field_n >= 3 && c.score != null && c.field_mean != null)
    .map(c => ({ ...c, d: c.score - c.field_mean }));
  const row = c => el("a", { class: "sur-row", href: `#/run/${c.run_id}?test=${encodeURIComponent(c.test_id)}` },
    el("span", { class: "mono" }, `${c.test_id}/${c.case_id}`),
    el("span", { class: "num" }, el("b", { class: scoreClass(c.score) }, fmtScore(c.score)),
      el("span", { class: "dim" }, ` others ${fmtScore(c.field_mean)}`)));
  const list = (title, sub, items, none) => el("div", { class: "card" },
    el("h2", { style: "margin-top:0" }, title), el("p", { class: "dim small" }, sub),
    items.length ? items.map(row) : el("p", { class: "dim" }, none));
  if (known.length) app.append(el("div", { class: "two" },
    list("better than the rest", "Cases where it beats the other models' average the most.",
      known.filter(c => c.d >= 25).sort((a, b) => b.d - a.d).slice(0, 8), "None: it solves what the others solve."),
    list("weaker than the rest", "Cases where it falls behind the most. Worth a look before you rely on it.",
      known.filter(c => c.d <= -25).sort((a, b) => a.d - b.d).slice(0, 8), "None.")));

  app.append(el("h2", null, "runs"), el("div", { class: "card table-scroll" }, el("table", null,
    el("thead", null, el("tr", null, ["started", "status", "cases", "took", "engine", "cost"].map(h => el("th", null, h)))),
    el("tbody", null, p.runs.slice(0, 40).map(r => {
      const took = r.started_at && r.finished_at ? fmtDur((Date.parse(r.finished_at) - Date.parse(r.started_at)) / 1000) : "–";
      const t = JSON.parse(r.telemetry_json || "{}");
      const tr = el("tr", { style: "cursor:pointer" },
        el("td", { class: "mono" }, fmtWhen(r.created_at)), el("td", null, el("span", { class: "status " + r.status }, r.status)),
        el("td", { class: "mono dim" }, `${r.n_done}/${r.n_cases}`), el("td", { class: "mono dim" }, took),
        el("td", { class: "dim" }, engineOf(JSON.parse(r.model_meta_json || "{}"))),
        el("td", { class: "dim" }, r.error || (t.gpu_wh ? `${fmtWh(whOf(t))}${t.cpu_wh == null ? " (GPU)" : ""} · ${t.vram_gb} GB` : "–")));
      tr.onclick = () => { location.hash = "#/run/" + r.id; };
      return tr;
    })))));
}

// ---------------------------------------------------------- tests list
let testsFilter = { q: "", sel: {} };
let launchFilter = { q: "", sel: {} };

async function viewTests() {
  setActiveNav("tests");
  app.innerHTML = "";
  const { tests, errors } = await api.get("/api/tests");
  errors?.forEach(e => app.append(el("div", { class: "notice warn mono" }, e)));

  const gridBox = el("div");
  const bar = testFilterBar({
    tests, filter: testsFilter,
    onChange: action => {
      if (action === "clear") { testsFilter.q = ""; testsFilter.sel = {}; }
      applyFilter();
    },
    rowKids: [el("span", { class: "grow" }),
      el("a", { class: "btn primary", href: "#/tests/new" }, "+ New test")],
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
          if (!await confirmBox(`Delete test '${s.id}'? It moves to the trash folder in the data directory.`, { danger: true, ok: "delete" })) return;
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
  app.append(yamlEl(t.yaml || ""));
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
    rd.onload = () => { yamlTA.value = String(rd.result); loadIntoForm(); syncYaml(); };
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
   ["description", "What does this test measure?", "text"], ["category", "e.g. polish/gramatyka or logic", "text"]]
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
    el("option", { value: "chat" }, "chat — prompt/response"),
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
  const yamlUnder = el("pre", { class: "yaml-under", "aria-hidden": "true" });
  const yamlWrap = el("div", { class: "yaml-edit" }, yamlUnder, yamlTA);
  const syncYaml = () => {
    yamlUnder.innerHTML = yamlHl(yamlTA.value) + "\n";
    yamlUnder.scrollTop = yamlTA.scrollTop;
    yamlUnder.scrollLeft = yamlTA.scrollLeft;
  };
  const statusBox = el("div");
  right.append(
    el("h2", { style: "margin-top:0" }, "YAML — edit directly, paste agent output here, or edit via the form"),
    yamlWrap,
    el("div", { class: "btn-row" },
      el("button", { type: "button", onclick: validateYAML }, "validate"),
      el("button", { type: "button", onclick: loadIntoForm }, "⟲ load into form"),
      el("button", { class: "primary", type: "button", onclick: saveYAML }, "save test"),
      el("button", { class: "danger", type: "button", onclick: discard }, "discard")),
    statusBox);

  grid.append(agentCard, left, right);
  app.append(grid);

  yamlTA.addEventListener("input", () => { dirty = true; syncYaml(); });
  yamlTA.addEventListener("scroll", () => {
    yamlUnder.scrollTop = yamlTA.scrollTop;
    yamlUnder.scrollLeft = yamlTA.scrollLeft;
  });

  async function discard() {
    if (await confirmBox(editId ? "Discard changes? Nothing will be saved." : "Discard this test? Nothing will be saved.", { danger: true, ok: "discard" }))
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
    syncYaml();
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
    runnerSel.value = s.runner || "chat";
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
      syncYaml();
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
  let [{ tests }, { models, missing, ollama }] = await Promise.all([api.get("/api/tests"), api.get("/api/models")]);
  const hq = new URLSearchParams(location.hash.split("?")[1] || "");
  const preTests = hq.get("tests")?.split(",") || [];
  const preModels = hq.get("models")?.split(",") || [];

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
  const plan = el("div", { class: "launch-plan" });
  let past = null;       // how long things took before: {pacer, models}
  Promise.all([api.get("/api/pacer"), api.get("/api/leaderboard")])
    .then(([p, l]) => { past = { pacer: p.pacer, models: l.models }; paintPlan(); }).catch(() => {});
  function paintPlan() {
    const ts = tests.filter(t => testCbs[t.id]?.checked);
    const ms = Object.entries(modelCbs).filter(([, c]) => c.checked).map(([k]) => k);
    const n = ts.reduce((a, t) => a + t.n_cases, 0) * ms.length;
    plan.textContent = "";
    if (!n) { plan.textContent = !ts.length && !ms.length ? "Pick tests on the left and models above." : ts.length ? "Pick at least one model." : "Pick at least one test."; return; }
    let s = 0, guess = false;
    if (past) for (const m of ms) for (const t of ts) {
      const own = past.models.find(x => x.model === m)?.tests[t.id]?.time_ms;
      if (own == null) guess = true;
      s += (own ?? testMedian(past.pacer, t.id)) / 1000;
    }
    plan.append(el("b", null, `${plural(ts.length, "test")} × ${plural(ms.length, "model")} = ${plural(n, "case")}`),
      s ? `, about ${fmtDur(s < 600 ? s : Math.round(s / 60) * 60)}` : "",
      el("span", { class: "dim" }, (s && guess ? " (partly a guess: some models never ran these tests)" : "") + ". They run one after the other."));
  }
  function onTestPick() {
    paintPlan();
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
  const sGroup = el("div", { class: "pick-group" });
  let ollamaUp = ollama?.up !== false;
  const refresh = () => api.get("/api/models").then(d => {
    ollamaUp = d.ollama.up; models = d.models; paintModels(d.models); paintMissing(d.missing || []); }).catch(() => {});
  const delButton = name => el("button", { type: "button", class: "danger mrow-del",
    "data-tip": "delete the model and its results; asks first",
    onclick: async e => { e.preventDefault(); e.stopPropagation(); if (await deleteModel(name)) refresh(); } }, "Delete");
  function paintServers(list, was) {
    sGroup.innerHTML = "";
    const cbs = {};
    sGroup.append(el("h4", null, "servers ", list.length > 1 ? selLinks(cbs) : null));
    if (!list.length) {
      sGroup.append(el("p", { class: "dim small" }, "Run models from llama.cpp, Basalt, vLLM or any OpenAI-compatible server: start it, then ",
        el("code", null, "qsieve servers 127.0.0.1:8080"), " writes the entry for your config.toml."));
      return;
    }
    list.forEach(m => {
      const ok = canRun(m);
      const cb = el("input", { type: "checkbox", disabled: ok ? null : "" });
      cb.checked = ok && (preModels.includes(m.name) || was[m.name] || false);
      if (ok) modelCbs[m.name] = cbs[m.name] = cb;
      const [label, tip] = serverState(m);
      sGroup.append(el("div", { class: "model-row" + (ok ? "" : " off") },
        el("label", { class: "mrow-hit" }, cb,
          el("span", { class: "mrow-main" },
            el("span", { class: "mname" }, m.name),
            el("span", { class: "mmeta" },
              el("span", { class: "chip engine" }, m.engine),
              m.quant ? el("span", { class: "chip" }, m.quant) : null,
              m.parameter_size ? el("span", { class: "chip" }, m.parameter_size) : null,
              m.size_gb ? el("span", { class: "chip" }, m.size_gb + "GB") : null,
              m.context_length ? el("span", { class: "chip", "data-tip": "context window, fixed by the server" },
                Math.round(m.context_length / 1024) + "k ctx") : null,
              el("span", { class: "chip state-" + m.state, "data-tip": tip }, label)))),
        delButton(m.name)));
    });
  }
  function paintModels(list) {
    const was = Object.fromEntries(Object.entries(modelCbs).map(([k, c]) => [k, c.checked]));
    mGroup.innerHTML = "";
    for (const k of Object.keys(modelCbs)) delete modelCbs[k];
    const local = list.filter(m => m.engine === "ollama");
    mGroup.append(el("h4", null, "ollama ", selLinks(modelCbs)));
    if (!ollamaUp) mGroup.append(el("p", { class: "dim" }, "Ollama does not answer. Its models show up once it runs."));
    else if (!local.length) mGroup.append(el("p", { class: "dim" }, "No models pulled yet — pull one below."));
    const servers = list.filter(m => m.engine !== "ollama");
    paintServers(servers, was);
    local.forEach(m => {
      const cb = el("input", { type: "checkbox" });
      cb.checked = preModels.includes(m.name) || was[m.name] || false;
      modelCbs[m.name] = cb;
      const tags = m.aliases?.length ? m.aliases : [m.name];   // the name shown can stand for several
      mGroup.append(el("div", { class: "model-row" },
          el("label", { class: "mrow-hit" }, cb,
            el("span", { class: "mrow-main" },
              el("span", { class: "mname" }, m.name),
              el("span", { class: "mmeta" },
                el("span", { class: "chip" }, m.quant || "?"),
                el("span", { class: "chip", "data-tip": "total parameters reported by ollama — can differ from the size in the tag name" }, m.parameter_size || "?"),
                el("span", { class: "chip", "data-tip": "on-disk size of the quantized weights — VRAM use grows with context length" }, m.size_gb + "GB"),
                tags.length > 1 ? el("span", { class: "chip dim",
                  "data-tip": "same weights — results group under this name: " + m.aliases.join(", ") },
                  "⧉ " + tags.length + " tags") : null))),
          delButton(m.name)));
    });
  }
  paintModels(models);
  right.append(sGroup, mGroup);

  // orphaned results — model renamed/deleted in ollama; relink or delete
  const missBox = el("div");
  function paintMissing(list) {
    missBox.innerHTML = "";
    missBox.className = list.length ? "pick-group" : "";
    if (!list.length) return;
    missBox.append(el("h4", null, "results without a model"),
      el("div", { class: "dim", style: "font-size:10.5px;margin:0 0 8px" },
        "no engine offers these names any more — relink the history to a model or delete it"));
    list.forEach(x => {
      const sel = el("select", { class: "miss-sel" },
        models.map(m => el("option", { value: m.name }, m.name)));
      if (x.suggested) sel.value = x.suggested;
      const sugMark = x.suggested
        ? el("span", { class: "gone-mark",
            "data-tip": `suggested — ${x.suggest_reason}` }, "≈")
        : null;
      const relink = el("a", { href: "#", class: "btn", "data-tip": "move this name's run history onto the selected tag",
        style: "padding:4px 10px;min-height:0;font-size:11px", onclick: async e => {
        e.preventDefault();
        if (!sel.value) return;
        try {
          const r = await api.post("/api/models/relink", { old: x.name, new: sel.value });
          toast(`relinked ${plural(r.moved_runs, "run")} ${x.name} → ${sel.value}`);
          refresh();
        } catch (err) { toast(err.message, "err"); }
      } }, "relink →");
      missBox.append(el("div", { class: "miss-row" },
        el("span", { class: "mono", "data-tip": x.name }, x.name),
        el("span", { class: "dim miss-meta" },
          `${plural(x.n_runs, "run")} · last ${fmtWhen(x.last_run, 10)}`),
        el("span", { class: "miss-ctl" }, relink, sugMark, sel, delButton(x.name))));
    });
  }
  paintMissing(missing || []);
  right.append(missBox);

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
      if (ev.ok) refresh();
      else toast(`pull ${ev.model} failed`, "err");
    }
  };
  busListeners.add(onPull);
  routeCleanup = () => busListeners.delete(onPull);

  // per-test YAML defaults always apply — no global override in the UI
  // (the API still accepts options for agents: seed/temperature/num_ctx/timeout_s)

  const launchBtn = el("button", { class: "primary", style: "width:100%;padding:12px" });
  launchBtn.innerHTML = '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px"><path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09z"/><path d="M12 15l-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0"/><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/></svg> Launch';
  const msg = el("div");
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
  right.addEventListener("change", paintPlan);
  right.addEventListener("click", e => { if (e.target.closest(".sel-links")) setTimeout(paintPlan); });
  right.append(el("div", { class: "launch-bar" }, msg, plan, launchBtn));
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
  const { runs } = await api.get("/api/runs?limit=5000");
  const tbl = el("table");
  const arrows = {};
  const cols = [
    { key: "run", label: "run" }, { key: "model", label: "model" },
    { key: "status", label: "status" }, { key: "progress", label: "progress" },
    { key: "tests", label: "tests" }, { key: "created", label: "created" },
  ];
  const tb = el("tbody");
  const card = el("div", { class: "card table-scroll" }, tbl);
  // big run histories: the whole list is fetched and sorted client-side over
  // the FULL set, but only `shown` rows get DOM nodes — a sentinel row grows
  // the window as it scrolls into view (newest first, so truncation bites last)
  let shown = 150;
  const BATCH = 150;
  const grow = new IntersectionObserver(es => {
    if (es.some(e => e.isIntersecting)) { shown += BATCH; renderRows(); }
  });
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
      shown = 150;               // new sort = new reading — start at the top
      paintArrows(); renderRows();
      card.scrollTop = 0;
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
    api.get("/api/runs?limit=5000").then(d => { runs.length = 0; runs.push(...d.runs); renderRows(); }).catch(() => {});
  }
  function renderRows() {
    tb.innerHTML = "";
    for (const k of Object.keys(rowRefs)) delete rowRefs[k];
    const sorted = runs.slice().sort((a, b) => {
      const av = runsVal(a, runsSort.key), bv = runsVal(b, runsSort.key);
      if (av == null && bv == null) return (b.created_at || "").localeCompare(a.created_at || "");
      if (av == null) return 1;
      if (bv == null) return -1;
      const d = typeof av === "string" ? av.localeCompare(bv) : av - bv;
      return runsSort.dir * d || (b.created_at || "").localeCompare(a.created_at || "");
    });
    grow.disconnect();
    sorted.slice(0, shown).forEach(r => {
      const statTd = el("td", null, el("span", { class: "status " + r.status }, r.status));
      const progTd = el("td", { class: "mono dim" }, `${r.n_done}/${r.n_cases}`);
      rowRefs[r.id] = { prog: progTd, stat: statTd };
      const tr = el("tr", null,
        el("td", { class: "mono" }, r.id),
        el("td", { class: "model-name" }, r.model),
        statTd, progTd,
        el("td", { class: "dim" }, JSON.parse(r.test_ids_json || "[]").join(", ").slice(0, 60)),
        el("td", { class: "dim mono" }, fmtWhen(r.created_at, 19)));
      tr.style.cursor = "pointer";
      tr.onclick = () => location.hash = "#/run/" + r.id;
      tb.append(tr);
      if (live[r.id]) paintLive(r.id);
    });
    if (sorted.length > shown) {
      const sent = el("tr", { class: "more-sent" },
        el("td", { colspan: cols.length }, `${sorted.length - shown} more runs — scroll to load`));
      tb.append(sent);
      grow.observe(sent);
    }
  }
  tbl.append(tb);
  app.append(card);
  paintArrows();
  renderRows();

  // SSE — rows update in place: status flips, progress counts up, the
  // running case shows live (test/case · +N tok as deltas stream in)
  const listener = ev => {
    if (["run_start", "run_done", "resync"].includes(ev.type)) { refreshRuns(); return; }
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
      s.tok += ev.n || 1;
      if (Date.now() - s._t > 400) { s._t = Date.now(); paintLive(ev.run_id); }   // ~2fps, not per-token
    } else if (ev.type === "case_done") {
      const r = runs.find(x => x.id === ev.run_id);
      if (r) r.n_done = ev.n_done ?? Math.min(r.n_done + 1, r.n_cases);
      paintLive(ev.run_id);
    }
  };
  busListeners.add(listener);
  routeCleanup = () => { busListeners.delete(listener); grow.disconnect(); };
}

// ---------------------------------------------------------- run detail (live)
const noAnswer = c => (c.status === "timeout" || c.status === "error") && c.error !== "aborted";

async function viewRunDetail(id, query) {
  setActiveNav("runs");
  app.innerHTML = "";
  const focusTest = new URLSearchParams(query || "").get("test");
  const [data, pace] = await Promise.all([api.get("/api/runs/" + id),
    api.get("/api/pacer").then(d => d.pacer).catch(() => ({}))]);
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

  // --- supervisor timing: run elapsed, ETA, per-case live timer -----------
  const fmtDur = s => s == null ? "–"
    : s < 60 ? `${s | 0}s`
    : s < 3600 ? `${s / 60 | 0}m${String(s % 60 | 0).padStart(2, "0")}s`
    : `${(s / 3600).toFixed(1)}h`;
  const t0run = r.started_at ? Date.parse(r.started_at) : null;
  let endAt = r.finished_at ? Date.parse(r.finished_at) : null;
  const elapsedEl = el("span", { class: "dim mono" });
  let caseStartAt = null, caseStartKey = null, curStatus = r.status;
  const doneDurSum = cs =>
    cs.reduce((a, c) => a + (c.status !== "running" && c.status !== "pending"
      ? c.duration_ms || 0 : 0), 0);
  function estCaseElapsed(cs) {
    const rc = cs.find(c => c.status === "running");
    if (!rc) return null;
    const key = `${rc.test_id}/${rc.case_id}`;
    if (key === caseStartKey && caseStartAt) return (Date.now() - caseStartAt) / 1000;
    caseStartKey = key;
    // without its own start time (older runs): run start + completed durations
    caseStartAt = rc.started_at ? Date.parse(rc.started_at)
      : t0run != null ? t0run + doneDurSum(cs) : Date.now();
    return (Date.now() - caseStartAt) / 1000;
  }
  function tickTimes() {
    if (t0run != null) {
      const el_ = ((endAt ?? Date.now()) - t0run) / 1000;
      const done = cases.filter(c => c.duration_ms != null);
      let s = `⏱ ${fmtDur(el_)}`;
      if ((curStatus === "running" || curStatus === "queued") && done.length) {
        // what each case usually takes: the agent tasks come last and are
        // a hundred times longer than the questions before them
        const mean = done.reduce((a, c) => a + c.duration_ms, 0) / done.length;
        const left = cases.reduce((a, c) => a + (c.duration_ms != null ? 0 : Math.max(0,
          (pace[c.test_id]?.[c.case_id] ?? mean) - (c.status === "running" ? estCaseElapsed(cases) * 1000 : 0))), 0);
        s += ` · ETA ~${fmtDur(left / 1000)}`;
      }
      elapsedEl.textContent = s;
    }
    if (liveCaseKey && caseCards[liveCaseKey]?._timerEl)
      caseCards[liveCaseKey]._timerEl.textContent =
        `⏱ ${fmtDur(estCaseElapsed(cases))}`;
  }
  const uiTimer = setInterval(tickTimes, 1000);
  function paintLiveScore(cs) {
    // 'scored' = final verdicts only — needs_review cases carry a provisional
    // score_auto but no verdict yet, so they must not count
    // No answer in time is zero points, as on the Compare page.
    const scored = cs.filter(c => noAnswer(c) || c.status === "scored" &&
                                (c.score_human ?? c.score_auto) != null);
    if (!scored.length) { liveScore.textContent = ""; return; }
    const sum = scored.reduce((a, c) => a + (noAnswer(c) ? 0 : c.score_human ?? c.score_auto), 0);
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

  const costBox = el("div");
  app.append(el("div", { class: "page-head" },
    el("h1", null, `run ${r.id}`, el("a", { class: "sub", href: modelHref(r.model), "data-tip": "everything about this model" }, r.model)),
    statusEl,
    el("span", { class: "grow" }), abortBtn));

  app.append(el("div", { class: "card run-prog" },
    el("div", { style: "display:flex;gap:6px;flex-wrap:wrap" },
      el("span", { class: "chip" }, "quant: " + (meta.quantization_level || "?")),
      el("span", { class: "chip", "data-tip": "total parameters as the engine reports them — can differ from the size in the name" }, "params: " + (meta.parameter_size || "?")),
      meta.family ? el("span", { class: "chip" }, "family: " + meta.family) : null,
      meta.context_length ? el("span", { class: "chip", "data-tip": "the largest context window of the model or server" }, "ctx: " + Math.round(meta.context_length / 1024) + "k") : null,
      meta.digest ? el("span", { class: "chip", title: meta.digest }, "digest: " + String(meta.digest).slice(0, 12)) : null,
      el("span", { class: "chip engine" }, engineOf(meta)),
      el("span", { class: "chip" }, r.hardware || ""),
      r.started_at ? el("span", { class: "chip", "data-tip": "when the run started" }, new Date(r.started_at).toLocaleString("sv").slice(0, 16)) : null),
    el("div", { class: "progress-wrap" }, progress),
    el("div", { class: "dim mono", style: "display:flex;gap:8px;align-items:baseline" },
      spinEl, progLabel, liveEl, elapsedEl, liveScore),
    costBox));
  const paintCost = run => {
    costBox.innerHTML = "";
    const line = costLine(JSON.parse(run.telemetry_json || "{}"));
    if (line) costBox.append(line);
    (JSON.parse(run.model_meta_json || "{}").notes || []).forEach(n =>
      costBox.append(el("div", { class: "notice warn slim" }, `Timings are less reliable: ${n}.`)));
    if (run.error) costBox.append(el("div", { class: "notice err slim" }, run.error));
  };
  paintCost(r);

  const caseCards = {};
  const listBox = el("div", { class: "case-list" });
  // 100 rows are mostly full marks: one click leaves those worth reading
  const SHOW = {
    all: () => true,
    "lost points": c => noAnswer(c) || (c.score_human ?? c.score_auto ?? 100) < 99.5 && c.status === "scored",
    "no answer": noAnswer,
    "to review": c => c.status === "needs_review",
  };
  let show = "all";
  const showBox = el("div", { class: "facet-row" });
  function paintFilter() {
    showBox.innerHTML = "";
    for (const [k, f] of Object.entries(SHOW)) {
      const n = cases.filter(f).length;
      if (k !== "all" && k !== show && !n) continue;
      showBox.append(el("button", { type: "button", class: "chip facet-chip" + (show === k ? " on" : ""),
        onclick: () => { show = k; paintFilter(); } }, `${k} ${n}`));
    }
    cases.forEach(c => { caseCards[`${c.test_id}/${c.case_id}`].style.display = SHOW[show](c) ? "" : "none"; });
  }
  app.append(el("div", { class: "case-bar" }, el("h2", null, "cases"), showBox), listBox);

  const painted = {};      // case -> what its card shows
  function renderCase(c) {
    const sig = JSON.stringify(c);
    if (painted[c.test_id + "/" + c.case_id] === sig) return;
    painted[c.test_id + "/" + c.case_id] = sig;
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
    const late = JSON.parse(c.grader_detail_json || "{}");
    const head = card._head;
    head.innerHTML = "";
    head.append(
      el("span", { class: "cid" }, `${c.test_id}/${c.case_id}`),
      el("span", { class: "status " + c.status }, c.status),
      el("span", { class: "tail" },
        score != null ? el("span", { class: "score-num " + scoreClass(score) }, fmtScore(score)) : null,
        c.score_human != null ? ovMark(humanTip(c)) : null,
        late.timeout_diagnostic && late.progress_pct != null
          ? el("span", { class: "chip", "data-tip": "The files it left behind when the time ran out pass this share of the checks. It scores 0 all the same: it did not finish in time." },
              `work ${Math.round(late.progress_pct)}% right`)
          : null,
        c.tps ? el("span", { class: "dim mono tps" }, `${c.tps} t/s`) : null,
        c.done_reason && c.done_reason !== "stop"
          ? el("span", { class: "dim mono tps s-bad", title: c.done_reason === "loop"
              ? "the model repeated the same text over and over, so it was stopped"
              : "generation stopped early — answer may be truncated/empty" },
              c.done_reason === "loop" ? "stuck in a loop" : `ctx:${c.done_reason}`)
          : null,
        c.status === "running"
          ? (card._timerEl = el("span", { class: "dim mono tps" },
              `⏱ ${fmtDur(estCaseElapsed(cases))}`))
          : (card._timerEl = null,
             c.duration_ms != null
               ? el("span", { class: "dim mono tps" }, fmtDur(c.duration_ms / 1000))
               : null),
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
      try {
        await api.post("/api/review", { result_id: c.id, score: +scoreInp.value, note: noteInp.value || null });
      } catch (err) { return toast(err.message, "err"); }
      toast("score saved");
      refreshRun();
      refreshReviewBadge();
    };
    body.append(
      el("label", null, "prompt"), el("pre", null, c.prompt_rendered),
      c.thinking ? el("details", null,
        el("summary", { class: "dim" }, `thinking (${c.thinking.length} chars)`),
        el("pre", { class: "response-box" }, c.thinking)) : null,
      el("label", null, "response"), card._resp,
      el("div", { class: "kv" },
        el("dt", null, "timing"), el("dd", { class: "mono" },
          [c.duration_ms != null ? `${fmtDur(c.duration_ms / 1000)} total` : null,
           c.ttft_ms != null ? `first token after ${(c.ttft_ms / 1000).toFixed(1)}s` : null,
           c.load_ms > 500 ? `model load ${(c.load_ms / 1000).toFixed(1)}s (not counted)` : null,
           c.eval_tokens != null ? `wrote ${c.eval_tokens} tok` + (c.tps ? ` at ${c.tps} tok/s` : "") : null,
           c.prompt_tokens != null ? `read ${c.prompt_tokens} tok` + (c.prompt_tps ? ` at ${Math.round(c.prompt_tps)} tok/s` : "") : null,
           c.done_reason ? `done: ${c.done_reason}` : null].filter(Boolean).join(" · ") || "–"),
        el("dt", null, "scores"), el("dd", { class: "mono" }, `auto ${fmtScore(c.score_auto)} · human ${fmtScore(c.score_human)}`),
        c.error ? [el("dt", null, "error"), el("dd", { class: "s-bad mono" }, c.error)] : null,
        el("dt", null, "grader"), el("dd", null, el("pre", { style: "margin:0;max-height:200px" }, JSON.stringify(gd, null, 2)))),
      el("div", { style: "display:flex;gap:8px;margin-top:10px;align-items:center" },
        el("span", { class: "dim" }, "human override:"), scoreInp, noteInp, saveBtn));
    return card;
  }

  let cases = data.cases;
  cases.forEach(renderCase);
  paintFilter();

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
      paintFilter();
      curStatus = d.run.status;
      endAt = d.run.finished_at ? Date.parse(d.run.finished_at) : null;
      statusEl.className = "status " + d.run.status;
      statusEl.textContent = d.run.status;
      paintCost(d.run);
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
    if (ev.type === "resync") return refreshRun();
    if (ev.run_id !== id) return;
    if (ev.type === "case_start") {
      liveCaseKey = `${ev.test_id}/${ev.case_id}`;
      caseStartAt = Date.now(); caseStartKey = liveCaseKey;
      liveEl.textContent = `▶ ${liveCaseKey}`;
      refreshRun();
    }
    else if (ev.type === "delta") {
      spinTick();   // frame per token chunk — the widget breathes with generation
      liveCaseKey = `${ev.test_id}/${ev.case_id}`;
      liveEl.textContent = `▶ ${liveCaseKey}`;
      const card = caseCards[ev.test_id + "/" + ev.case_id];
      if (card) { card._resp.append(ev.delta); card._resp.scrollTop = card._resp.scrollHeight; }
    }
    else if (ev.type === "case_done") refreshRun();
    else if (ev.type === "run_done") { setSpin(false); liveEl.textContent = ""; refreshRun(); busListeners.delete(listener); }
  };
  busListeners.add(listener);
  routeCleanup = () => { setSpin(false); clearInterval(uiTimer); busListeners.delete(listener); };
}

// ---------------------------------------------------------- review queue
async function viewReview() {
  setActiveNav("review");
  app.innerHTML = "";
  const { items } = await api.get("/api/review");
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
    el("span", { class: "kbd" }, "1"), "…", el("span", { class: "kbd" }, "9"), " 10–90 · ",
    el("span", { class: "kbd" }, "0"), " 100 · ",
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
  const judgeAbort = el("button", { type: "button", class: "danger", style: "display:none",
    "data-tip": "stop the running judge job — scores already written stay written" }, "abort");
  const judgeBtn = el("button", { type: "button", class: "primary",
    "data-tip": "the selected model scores the pending cases in scope — verdicts land as [judge] notes; you can still override" },
    "judge all pending");
  scopeSel.onchange = () => {
    judgeBtn.textContent = scopeSel.value ? `judge pending for ${scopeSel.value}` : "judge all pending";
    queue.length = 0; queue.push(...items.filter(c => !scopeSel.value || c.model === scopeSel.value));
    show(0);
  };
  Promise.all([api.get("/api/models"), api.get("/api/leaderboard").catch(() => ({ models: [] }))]).then(([d, lb]) => {
    const models = (d.models || []).filter(canRun);
    models.forEach(m => judgeSel.append(el("option", { value: m.name }, m.name)));
    // the judge used last time, or else the best model of those that ran most
    // tests, or else the biggest one in ollama: a tiny one judges at random
    const most = Math.max(0, ...lb.models.map(m => scoresOf(m).ran));
    const top = lb.models.filter(m => scoresOf(m).ran >= ENOUGH * most && models.some(x => x.name === m.model))
      .sort((a, b) => scoresOf(b).overall - scoresOf(a).overall)[0];
    let last = null;
    try { last = localStorage.getItem("qs-judge"); } catch { /* private mode */ }
    const best = models.find(m => m.name === last)
      || models.find(m => m.name === top?.model)
      || models.filter(m => m.engine === "ollama").reduce((a, b) => ((b.size_gb || 0) > (a?.size_gb || 0) ? b : a), null);
    if (best) judgeSel.value = best.name;
  }).catch(() => {});
  let judgePoll = null;
  const watchJudge = () => {
    judgeAbort.style.display = "";
    if (judgePoll) return;
    judgePoll = setInterval(async () => {
      try {
        const { job } = await api.get("/api/review/judge");
        if (job.running) {
          judgeProg.textContent = `judging ${job.done}/${job.total} with ${job.model}…`;
          return;
        }
        clearInterval(judgePoll); judgePoll = null;
        judgeAbort.style.display = "none";
        judgeProg.textContent = "";
        if (job.judged != null && (job.done || job.judged)) {
          toast(`judge scored ${job.judged}/${job.total} ${plural(job.total, "case")}` +
                (job.aborted ? " (aborted)" : "") +
                (job.errors?.length ? ` — ${job.errors.length} failed` : ""));
          if ($("#review-badge") && location.hash.startsWith("#/review")) route();
        } else if (job.errors?.length) toast("judge failed: " + job.errors[0].error, "err");
        judgeBtn.disabled = false;
      } catch { clearInterval(judgePoll); judgePoll = null; judgeBtn.disabled = false; }
    }, 1500);
  };
  judgeAbort.onclick = async () => {
    try { await api.post("/api/review/judge/abort", {}); judgeProg.textContent = "aborting…"; }
    catch (err) { toast(err.message, "err"); }
  };
  // a job launched elsewhere (earlier visit, agent, CLI) may still be running
  api.get("/api/review/judge").then(({ job }) => {
    if (job?.running) { judgeProg.textContent = `judging ${job.done}/${job.total} with ${job.model}…`; watchJudge(); }
  }).catch(() => {});
  judgeBtn.onclick = async () => {
    if (!judgeSel.value) return toast("no model selected", "err");
    judgeBtn.disabled = true;
    try {
      const body = { model: judgeSel.value };
      try { localStorage.setItem("qs-judge", judgeSel.value); } catch { /* private mode */ }
      if (scopeSel.value) body.for_model = scopeSel.value;
      await api.post("/api/review/judge", body);
      judgeProg.textContent = "queued — judging waits for the GPU lock";
      watchJudge();
    } catch (err) { toast(err.message, "err"); judgeBtn.disabled = false; }
  };
  const agentBtn = el("button", { type: "button",
    "data-tip": "copy a ready-made instruction — paste it to any coding agent and it will drive the judge via the API" },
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
      scopeSel, judgeBtn, agentBtn, judgeAbort, judgeProg)));

  const queue = [...items];
  let idx = 0;
  let submit = () => {}, nudge = () => {}, currentScore = () => 0;

  const container = el("div");
  app.append(container);

  function show(i) {
    idx = Math.max(0, Math.min(queue.length - 1, i));
    const c = queue[idx];
    const gd = JSON.parse(c.grader_detail_json || "{}");
    container.innerHTML = "";
    if (!c) return;

    const trEl = c.transcript_json ? transcriptEl(c.transcript_json) : null;
    const slider = el("input", { type: "range", min: 0, max: 100, value: c.score_human ?? 50 });
    const big = el("div", { class: "score-big" }, slider.value);
    const note = el("input", { placeholder: "note (optional)" });
    currentScore = () => +slider.value;
    slider.oninput = () => { big.textContent = slider.value; big.className = "score-big " + scoreClass(+slider.value); };

    let saving = false;
    submit = async () => {
      if (saving) return;
      saving = true;
      try {
        await api.post("/api/review", { result_id: c.id, score: +slider.value, note: note.value || null });
      } catch (err) { saving = false; return toast(err.message, "err"); }
      queue.splice(queue.indexOf(c), 1);
      items.splice(items.indexOf(c), 1);
      refreshReviewBadge();
      if (!queue.length) { route(); return; }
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
          el("span", { class: "chip runner-chat" }, c.model),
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

    nudge = by => { slider.value = +slider.value + by; slider.oninput(); };
    slider.oninput();
  }
  // One handler for the page. It always acts on the case on screen: `submit`
  // and `nudge` are replaced each time show() brings up another one.
  const keyHandler = e => {
    const t = e.target;
    if (e.ctrlKey || e.metaKey || e.altKey || $(".modal-overlay")) return;
    if (["TEXTAREA", "SELECT", "BUTTON", "A"].includes(t.tagName)) return;
    if (t.tagName === "INPUT" && t.type !== "range") {
      if (e.key === "Enter") submit();       // from the note field
      return;
    }
    if (e.key === "ArrowLeft") nudge(-5);
    else if (e.key === "ArrowRight") nudge(5);
    else if (e.key === "Enter") submit();
    else if (/^[0-9]$/.test(e.key)) nudge((e.key === "0" ? 100 : +e.key * 10) - currentScore());
    else return;
    e.preventDefault();
  };
  document.addEventListener("keydown", keyHandler);
  routeCleanup = () => { document.removeEventListener("keydown", keyHandler); clearInterval(judgePoll); };
  show(0);
}

// ---------------------------------------------------------- Speedtest
// wall-clock racing: track segments are tests sized ∝ time; the bot's position
// is real lap progress (done ms + current-case elapsed over expected total),
// so it parks inside the test it's actually solving. Fuel = unspent cases,
// burning away from the right end like a draining tank.
let stSort = { key: "lap", dir: 1 };

async function viewSpeedtest() {
  setActiveNav("speedtest");
  app.innerHTML = "";
  const [lb0, testsD, pacerD, runsD] = await Promise.all([
    api.get("/api/leaderboard"), api.get("/api/tests"),
    api.get("/api/pacer").catch(() => ({ pacer: {} })),
    api.get("/api/runs?limit=100").catch(() => ({ runs: [] }))]);
  let lb = lb0, pacer = pacerD.pacer || {};   // refetched when a run ends
  const tests = testsD.tests || [];
  const tName = id => id.replace(/^(en|pl|agentic)-/, "");
  const hue = s => { let h = 0; for (const c of s) h = (h * 31 + c.charCodeAt(0)) % 360; return h; };

  // fair race: a lap is the PROJECTED Σ wall-clock — the model's real time
  // where it ran a test, the field median where it didn't — so every model
  // laps the same test set and can't win on thin coverage.
  // makeKit scopes everything to a test set: live run → the tests on track,
  // idle → all tests ever run.
  function makeKit(scope /* Set<tid>|null */) {
    const timed = m => new Set(Object.entries(m.tests)
      .filter(([tid, c]) => c.time_ms != null && (!scope || scope.has(tid)))
      .map(([tid]) => tid));
    // projected lap: the model's real wall-clock where it ran a test in the
    // scope, the field median where it didn't — every model laps the SAME
    // test set, so laps stay comparable across coverage gaps (est counts
    // the estimated tests → rendered with ~)
    const base = scope || new Set(lb.models.flatMap(m => [...timed(m)]));
    const med = t => testMedian(pacer, t);
    const lap = m => {
      if (!base.size) return null;
      let lap = 0, est = 0;
      for (const t of base) {
        const v = m.tests[t]?.time_ms;
        if (v != null) lap += v;
        else { est++; lap += med(t); }
      }
      return lap ? { lap, est, n: timed(m).size } : null;
    };
    // qualified = ran at least half the tests in scope — a model that covered
    // less can still race, but its lap is mostly projection so it can't take
    // the cup (leader/rival are qualified-first)
    const qualified = m => timed(m).size * 2 >= base.size;
    const ranked = lb.models.map(m => ({ m, l: lap(m) })).filter(x => x.l)
      .sort((a, b) => a.l.lap - b.l.lap);
    const qualRanked = ranked.filter(x => qualified(x.m));
    // a model's projected lap over a test set — its real wall-clock where it
    // ran that test, the field median elsewhere
    const proj = (m, tids) => tids.reduce((a, t) =>
      a + (m.tests[t]?.time_ms ?? testMedian(pacer, t)), 0);
    return {
      timed, lap, ranked, proj, qualified,
      nBase: base.size,
      leader: qualRanked[0] || null,
      // rival = fastest model OTHER than the racer — the leader chased by
      // default; when the leader itself races, the runner-up is the pace car;
      // partials may pace but never lead
      rivalFor: model => qualRanked.find(x => x.m.model !== model)
        || ranked.find(x => x.m.model !== model) || null,
    };
  }
  let allKit = makeKit(null);   // rebuilt when fresh results land
  let kit = allKit;

  // ---- track: stadium ring ---------------------------------------------------
  const statusLine = el("div", { class: "tk-status mono" });
  // robot head from quant_flow — antenna + ears + 3 brain dots that pulse
  // while the racer is thinking
  const botSvg = `<svg viewBox="-4 0 27 21" class="tk-bot">
    <path d="M9.5 8V3.6" class="bot-ant"/><circle cx="9.5" cy="2" r="1.4" class="bot-tip"/>
    <rect class="bot-ear" x="-2.4" y="10.4" width="2.4" height="3.4" rx="0.8"/>
    <rect class="bot-ear" x="19" y="10.4" width="2.4" height="3.4" rx="0.8"/>
    <rect x="0" y="8" width="19" height="11.6" rx="4.2" class="bot-head"/>
    <circle class="bd b1" cx="4.9" cy="13.9" r="1.75"/><circle class="bd b2" cx="9.5" cy="13.9" r="1.75"/><circle class="bd b3" cx="14.1" cy="13.9" r="1.75"/>
  </svg>`;

  // squashed donut: two straights + semicircle caps, one start/finish line.
  // Segments are dashes along a single closed path — arc ∝ test wall-clock.
  // The viewBox hugs the path — bot/segment labels that spill past the edge
  // just paint into the surrounding dark space (overflow: visible).
  const CX = 500, CY = 120, TM = 46, TR = (240 - 2 * TM) / 2;
  const VBX = -64, VBY = 20, VBW = 1128, VBH = 202;
  const trackD = `M ${TM} ${TM} H ${1000 - TM} A ${TR} ${TR} 0 0 1 ${1000 - TM} ${240 - TM} H ${TM} A ${TR} ${TR} 0 0 1 ${TM} ${TM} Z`;
  const sEl = (tag, attrs, ...kids) => {
    const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, v);
    kids.flat(9).forEach(k => n.append(k));
    return n;
  };
  const segG = sEl("g"), finG = sEl("g"), labG = sEl("g");
  const measure = sEl("path", { d: trackD, fill: "none", stroke: "none" });
  const ring = sEl("svg", { viewBox: `${VBX} ${VBY} ${VBW} ${VBH}`, preserveAspectRatio: "none", class: "tk-svg" },
    sEl("path", { d: trackD, class: "tk-ring-base" }), segG, finG, labG, measure);
  const racerBox = el("div", { class: "tk-racers" });
  // infield clock: real elapsed wall time under a live run, the virtual lap
  // clock under a replay — frozen at the flag, hidden on an idle track
  const clockT = el("div", { class: "tk-clock-t" });
  const clockS = el("div", { class: "tk-clock-s" });
  const clockBox = el("div", { class: "tk-clock" }, clockT, clockS);
  const trackBox = el("div", { class: "tk-track" }, ring, clockBox, racerBox);
  const fmtClock = s => {
    s = Math.max(0, Math.round(+s || 0));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`
             : `${m}:${String(sec).padStart(2, "0")}`;
  };
  function paintClock(sec, sub) {
    if (sec == null) { clockBox.style.display = "none"; return; }
    clockBox.style.display = "block";   // class defaults to hidden
    clockT.textContent = fmtClock(sec);
    clockS.innerHTML = "";
    if (sub) appx(clockS, sub);
  }

  // fuel — one gauge row per racer, each with its ⛽ icon, name, count and
  // the test currently burning; the first row doubles as the live gauge
  const rowsBox = el("div", { class: "tk-fuel-rows" });
  function fuelRow(label, color) {
    const g = el("div", { class: "gauge" });
    const n = el("span", { class: "tk-fuel-n mono" });
    const bw = el("span", { class: "tk-fuel-bw",
      style: color ? `color:${color}` : "" });
    const bx = el("span");
    const ico = el("span", { class: "tk-fuel-ico",
      style: color ? `color:${color}` : "",
      html: `<svg viewBox="0 0 16 16" width="10" height="10" fill="currentColor"><path fill-rule="evenodd" d="M2 1h7v13H2V1zm2 2.5v3.5h3V3.5H4z"/><path d="M9 7h3v1.5H9V7zm3.8-1.8h1.4v6.3a1 1 0 0 1-2 0V8.2h.6z"/></svg>` });
    const bl = el("span", { class: "tk-fuel-burn mono" }, ico, " ", bw, bx);
    const t = el("span", { class: "tk-fuel-t mono" });
    const nm = el("span", { class: "tk-fuel-nm" }, label);
    const rowEl = el("div", { class: "tk-fuel-row" },
      el("div", { class: "tk-fuel-top" },
        bl,
        el("span", { class: "tk-fuel-name", "data-tip": "fuel = remaining cases (width ∝ time) · gray = answered, not judged yet",
          style: color ? `color:${color}` : "" }, nm, t, n)),
      // the gauge alone, so that every racer's strip has the same length
      el("div", { class: "tk-fuel-line" }, g));
    return { el: rowEl, g, n, bl, bw, bx, ico, nm, t };
  }
  // (re)color a strip — live rows take the live bot's color, replay rows
  // their racer color; "" resets to the amber default
  function fuelColor(f, color) {
    f.el.querySelector(".tk-fuel-name").style.color = color || "";
    f.bw.style.color = color || "";
    f.ico.style.color = color || "";
  }
  function paintBurn(f, word, name) {
    f.bw.textContent = word || "";
    f.bx.innerHTML = "";
    if (name) appx(f.bx, name);
  }
  const mainFuel = fuelRow("");
  rowsBox.append(mainFuel.el);
  const fuelBox = el("div", { class: "tk-fuel" }, rowsBox);
  const fuelCard = el("div", { class: "card tk-card tk-fuelcard",
    style: "display:none" }, fuelBox);
  app.append(el("div", { class: "tk-bleed" }, trackBox));   // full-bleed ring
  app.append(fuelCard);   // hidden until a race or replay is running

  function makeBot(cls) {
    const lab = el("span", { class: "tk-cartlab" + (cls ? " " + cls : "") });
    const wrap = el("div", { class: "tk-botw", html: botSvg });
    const div = el("div", { class: "tk-cart" + (cls ? " " + cls : "") }, wrap, lab);
    racerBox.append(div);
    return { div, lab, wrap };
  }
  const mainBot = makeBot();
  // bots/rows spawned for multi-replay get class "x" so the next race clears them
  function clearExtras() {
    racerBox.querySelectorAll(".tk-cart.x").forEach(e => e.remove());
    rowsBox.querySelectorAll(".tk-fuel-row.x").forEach(e => e.remove());
    liveExtras.clear();
    mainFuel.el.style.display = "";
  }

  let ringLen = 0, trackSig = "";
  function paintTrack(segs) {
    // idle paints the leader's lap shape as the arena template — ghost it so
    // an empty grid never reads as a race in progress (labels off too: a
    // named segment on an idle track looks like something is running it)
    trackBox.classList.toggle("ghost", mode === "idle");
    const sig = segs.map(s => s.id + ":" + s.ms).join();
    if (sig === trackSig) return;   // same lap shape — SVG already drawn
    trackSig = sig;
    segG.innerHTML = ""; labG.innerHTML = ""; finG.innerHTML = "";
    ringLen = measure.getTotalLength();
    const total = segs.reduce((a, s) => a + s.ms, 0) || 1;
    let cum = 0;
    segs.forEach(s => {
      const len = s.ms / total * ringLen;
      segG.append(sEl("path", { d: trackD, class: "tk-seg",
        style: `stroke:hsl(${hue(s.id)} 42% 34%);stroke-dasharray:${len} ${ringLen};stroke-dashoffset:${-cum}` }));
      const lab = tName(s.id), lw = lab.length * 6.6 + 8;
      if (len > lw) {
        const pt = measure.getPointAtLength(cum + len / 2);
        labG.append(sEl("text", { class: "tk-seglab",
          x: Math.min(Math.max(pt.x, VBX + lw / 2), VBX + VBW - lw / 2), y: pt.y }, lab));
      }
      cum += len;
    });
    // start/finish — checkered band across the track at path start
    const cell = 5, g = sEl("g", { transform: `translate(${TM - 5},${TM - 10})` });
    for (let r = 0; r < 4; r++) for (let c = 0; c < 2; c++)
      g.append(sEl("rect", { x: c * cell, y: r * cell, width: cell, height: cell,
        fill: (r + c) % 2 ? "#e6e6e6" : "#14161c" }));
    finG.append(g);
  }
  function ringPt(pos, lane) {
    const at = Math.min(1, Math.max(0, pos)) * ringLen;
    const pt = measure.getPointAtLength(at);
    let nx = pt.x - CX, ny = pt.y - CY;
    const l = Math.hypot(nx, ny) || 1;
    const sx = ring.clientWidth / VBW, sy = ring.clientHeight / VBH;
    const x = (pt.x + nx / l * (lane || 0) * 15 - VBX) * sx;
    const y = (pt.y + ny / l * (lane || 0) * 15 - VBY) * sy;
    // heading = tangent of travel — the bot banks into corners, flips to stay
    // upright on the return straight, and its jet trail always points behind
    const p2 = measure.getPointAtLength(Math.min(ringLen, at + 8));
    const ang = Math.atan2((p2.y - pt.y) * sy, (p2.x - pt.x) * sx) * 180 / Math.PI;
    return [x, y, ang];
  }
  // `slot`: place in the queue at the flag. The first one home stands on the
  // line, the next ones below it with their names beside them
  function paintBot(b, pos, name, thinking, isLeader, lane, live, slot = 0) {
    b.div.style.display = pos == null ? "none" : "";
    b.div.classList.toggle("parked", slot > 0);
    b.div.classList.toggle("think", !!thinking);
    if (pos == null) return;
    const [x, y, ang] = ringPt(pos, lane);
    b.div.style.left = x.toFixed(1) + "px";
    b.div.style.top = (y + slot * Math.max(14, ring.clientHeight / 10)).toFixed(1) + "px";
    b.div.classList.toggle("lab-below", (lane || 0) < -0.4);
    // heading left → mirror the bot instead of letting it ride upside-down.
    // Two traps: the angle must be unwrapped so heading never jumps ±360°,
    // and the flip frame itself must not animate — rotate(89°) →
    // rotate(-89°) scaleX(-1) would otherwise spin ~180° mid-corner
    const flip = Math.cos(ang * Math.PI / 180) < 0;
    let show = ang;
    if (b.ang != null)
      show = b.ang + (((ang - b.ang) % 360 + 540) % 360 - 180);
    b.ang = show;
    if (b.flip !== flip) { b.wrap.style.transition = "none"; b.flip = flip; }
    else if (b.wrap.style.transition) b.wrap.style.transition = "";
    b.wrap.style.transform = flip
      ? `rotate(${(show - 180).toFixed(1)}deg) scaleX(-1)`
      : `rotate(${show.toFixed(1)}deg)`;
    b.lab.innerHTML = "";
    if (name) appx(b.lab, isLeader ? "🏆 " : null,
      live ? [el("span", { class: "live-dot" }, "●"), " live "] : null, name);
  }
  const paintCart = (pos, n, t, l, live) => paintBot(mainBot, pos, n, t, l, 0, live);

  // fuel ticks — reversed: remaining fuel left, spent husks right, the burn
  // tick splits amber→husk at burnFrac so the wet edge = the bot's position.
  // Ticks persist across frames (rebuild only on state change — no strobing).
  // Burnt shells tint by case score (good/mid/bad = scoreClass buckets) so a
  // slow-but-accurate lap reads green even when the gasoline was slow-burning;
  // answers that nobody has judged yet (and synth rows) stay gray, hard
  // failures (error/timeout/aborted) stay loud red.
  // the automatic score of an answer that waits for review is provisional
  const judged = c => c.status === "needs_review" ? null : c.score_human ?? c.score_auto;
  const shellCls = s => s == null ? "" : s >= 70 ? " good" : s >= 40 ? " mid" : " bad";
  const fuelStates = new WeakMap();
  // More cases than the gauge has room for: neighbours share a shell.
  function bundle(states, caseMs, burnFrac, scores, names, room) {
    const size = Math.ceil(states.length / room), out = { states: [], ms: [], scores: [], names: [], burn: 0 };
    const left = s => ["pending", "queued", "running"].includes(s);
    for (let i = 0; i < states.length; i += size) {
      const idx = [...Array(Math.min(size, states.length - i)).keys()].map(k => k + i);
      const ms = idx.reduce((a, k) => a + (caseMs?.[k] ?? 1), 0);
      const open = idx.filter(k => left(states[k])).length;
      const got = idx.map(k => scores?.[k]).filter(s => s != null);
      const burning = idx.some(k => states[k] === "running") || (open && open < idx.length);
      if (burning) out.burn = idx.reduce((a, k) => a + (caseMs?.[k] ?? 1) *
        (states[k] === "running" ? Math.min(1, burnFrac || 0) : left(states[k]) ? 0 : 1), 0) / (ms || 1);
      out.states.push(burning ? "running" : open ? "pending" : "scored");
      out.ms.push(ms);
      out.scores.push(got.length ? got.reduce((a, b) => a + b, 0) / got.length : null);
      out.names.push(names?.[idx[0]] ? `${names[idx[0]]} … ${names[idx.at(-1)]}` : null);
    }
    return out;
  }
  function paintTicks(g, states, caseMs, burnFrac, color, scores, names) {
    const nLeft = states.filter(s => ["pending", "queued", "running"].includes(s)).length;
    const room = Math.max(30, Math.floor((rowsBox.clientWidth || 800) / 7));
    if (states.length > room) {
      const b = bundle(states, caseMs, burnFrac, scores, names, room);
      ({ states, scores, names } = b); caseMs = b.ms; burnFrac = b.burn;
    }
    let st = fuelStates.get(g);
    const sig = states.join();
    if (!st || st.sig !== sig) {
      g.innerHTML = "";
      st = { sig, ticks: states.slice().reverse().map(() => g.appendChild(el("i"))) };
      fuelStates.set(g, st);
    }
    st.ticks.forEach((tick, ri) => {
      const i = states.length - 1 - ri;
      const s = states[i];
      // hover tip: which case this shell is — name · duration (~ = expected
      // for pending/burning) · score once judged
      if (names?.[i]) {
        const ms = caseMs?.[i];
        tick.dataset.tip = names[i]
          + (ms ? ` · ${["pending", "queued", "running"].includes(s) ? "~" : ""}${fmtDur(ms / 1000)}` : "")
          + (scores?.[i] != null ? ` · ${Math.round(scores[i])}` : s === "needs_review" ? " · to review" : "");
      } else tick.removeAttribute("data-tip");
      tick.className = s === "running" ? "burn"
                : s === "pending" || s === "queued" ? ""
                : ["error", "timeout", "aborted"].includes(s) ? "spent dead"
                : "spent" + shellCls(scores?.[i]);
      tick.style.flexGrow = (caseMs?.[i] ?? 1).toFixed(0);
      const f = 100 - Math.min(1, Math.max(0, burnFrac || 0)) * 100;
      tick.style.background =
        s === "running"
          ? `linear-gradient(90deg, ${color || "#f59e0b"} ${f}%, color-mix(in srgb, ${color || "#fbbf24"} 5%, transparent) ${f}%)`
        : color && (s === "pending" || s === "queued")
          ? `linear-gradient(180deg, ${color}, color-mix(in srgb, ${color} 72%, #000))`
        : "";   // husks: CSS score tints (or amber/dead fallbacks)
    });
    return nLeft;
  }
  function paintFuel(states, names, caseMs, burnFrac, overMs, burnTid, color, scores) {
    const left = paintTicks(mainFuel.g, states, caseMs, burnFrac, color, scores, names);
    const remMs = states.reduce((a, s, i) => a + (caseMs?.[i] ?? 0) *
      (s === "running" ? Math.max(0, 1 - (burnFrac || 0))
       : ["pending", "queued"].includes(s) ? 1 : 0), 0);
    mainFuel.n.textContent = `${left}/${states.length} · ~${fmtDur(remMs / 1000)}`;
    const bi = states.indexOf("running");
    paintBurn(mainFuel, bi >= 0 && names ? "burning " : "",
      bi >= 0 && names ? [
        el("span", { style: burnTid ? `color:hsl(${hue(burnTid)} 60% 62%)` : "" }, names[bi]),
        overMs > 0 ? ` +${fmtDur(overMs / 1000)}` : ""] : null);
  }
  function paintFuelFrac(frac) {
    fuelStates.delete(mainFuel.g);
    mainFuel.g.innerHTML = "";
    mainFuel.g.append(el("i", { class: "bar", style: `width:${(frac * 100).toFixed(1)}%` }));
    mainFuel.n.textContent = `${Math.round(frac * 100)}%`;
    paintBurn(mainFuel);
  }

  // ---- live run --------------------------------------------------------
  let mode = "idle", liveCtx = null, replayCtx = null, livePending = null;
  let racedSet = new Set();     // models on track in the current replay — row highlight
  let scopeKey = "";              // which test set the leaderboard reflects
  const lbHead = el("h2", null, "speed leaderboard — tick models, race them together");
  const selSet = new Set();
  // historical pace bots riding alongside a LIVE run — dimmed (.hist),
  // positioned where each model was at the same wall-clock in its own lap
  const liveExtras = new Map();
  // who is home after `t` ms, in the order they got there
  const homeBy = (racers, t) => racers.filter(r => t >= r.total).sort((a, b) => a.total - b.total);
  // where the ticked rivals were after `elapsed` ms, best standing on top;
  // `ahead`: places at the flag that are already taken
  function paintRivals(elapsed, remaining, segs, atFlag, ahead = 0) {
    const total = segs.reduce((a, s) => a + s.ms, 0) || 1;
    const home = homeBy([...liveExtras.values()], elapsed);
    liveExtras.forEach(r => {
      const own = Math.min(elapsed, r.total);
      const done = own >= r.total;
      const rpos = done ? 1 : trackPos(r.ownSeg, segs, total, own);
      const f = racerFuel(r.caseRows, own);
      const rbf = f.burnI >= 0 ? (own - f.burnStart) / f.ms[f.burnI] : null;
      paintBot(r.bot, rpos, r.name, !done && !atFlag, false, done ? 0 : r.lane, false,
        done ? home.indexOf(r) + ahead : 0);
      r.fuel.t.textContent = done
        ? `🏁 ${fmtDur(r.total / 1000)}`
        : `${fmtDur(own / 1000)} / ${fmtDur(r.total / 1000)}`;
      const left = paintTicks(r.fuel.g, f.states, f.ms, rbf, r.color, f.scores, f.names);
      r.fuel.n.textContent = `${left}/${f.states.length}`
        + (atFlag && !done ? ` · ${fmtDur((r.total - own) / 1000)} behind` : "");
      paintBurn(r.fuel, f.burnI >= 0 ? (atFlag ? "was at " : "burning ") : "",
        f.burnI >= 0 ? el("span",
          { style: `color:hsl(${hue(r.caseRows[f.burnI].tid)} 60% 62%)` },
          r.caseRows[f.burnI].name) : null);
      r._rem = r.total - own;
    });
    // lap total breaks the rem=0 tie so finishers stack in true order
    [{ el: mainFuel.el, rem: remaining, tot: atFlag ? elapsed : total },
     ...[...liveExtras.values()].map(r => ({ el: r.fuel.el, rem: r._rem, tot: r.total }))]
      .sort((a, b) => a.rem - b.rem || a.tot - b.tot)
      .forEach(x => rowsBox.append(x.el));
  }
  function syncLiveExtras() {
    if (!liveCtx) {
      liveExtras.forEach(r => { r.bot.div.remove(); r.fuel.el.remove(); });
      liveExtras.clear(); return;
    }
    const want = [...selSet].filter(n => n !== liveCtx.run.model &&
      lb.models.some(m => m.model === n));
    [...liveExtras.keys()].forEach(n => {
      if (want.includes(n)) return;
      liveExtras.get(n).bot.div.remove(); liveExtras.get(n).fuel.el.remove();
      liveExtras.delete(n);
    });
    want.forEach((n, i) => {
      if (liveExtras.has(n)) return;
      const m = lb.models.find(mm => mm.model === n);
      const color = RACER_COLORS[(i + 1) % RACER_COLORS.length];
      const r = { name: n, color, ownSeg: {}, total: 0, caseRows: [] };
      liveCtx.tids.forEach(t => {
        const ms = m.tests[t]?.time_ms ?? (testMedian(pacer, t) || 60000);
        r.ownSeg[t] = ms; r.total += ms;
      });
      // synthetic ticks until the real per-case fetch lands
      r.caseRows = liveCtx.tids.map(t => ({ tid: t, name: tName(t),
        ms: r.ownSeg[t], status: "scored" }));
      r.bot = makeBot("x hist");
      r.bot.div.style.setProperty("--botc", color);
      r.bot.lab.style.color = color;
      r.fuel = fuelRow(n, color);
      r.fuel.el.classList.add("x", "hist");
      rowsBox.append(r.fuel.el);
      liveExtras.set(n, r);
      const runId = liveCtx.run.id;
      Promise.all(liveCtx.tids.map(tid =>
        api.get(`/api/cell?model=${encodeURIComponent(n)}&test=${encodeURIComponent(tid)}`)
          .catch(() => null))).then(cells => {
        if (liveCtx?.run.id !== runId || !liveExtras.has(n)) return;
        const real = [], inRun = new Set(liveCtx.caseNames);   // it may run a part of a test
        cells.forEach((d, i) => (d?.cases || []).filter(c => inRun.has(`${tName(liveCtx.tids[i])}/${c.case_id}`)).forEach(c => real.push(
          { tid: liveCtx.tids[i], name: `${tName(liveCtx.tids[i])}/${c.case_id}`,
            ms: c.duration_ms || 1000, status: c.status,
            score: judged(c) })));
        if (!real.length) return;
        r.caseRows = real;
        r.ownSeg = {};
        real.forEach(c => r.ownSeg[c.tid] = (r.ownSeg[c.tid] || 0) + c.ms);
        r.total = real.reduce((a, c) => a + c.ms, 0);
      });
    });
    // inner-edge lanes: just inside the stroke (half-width ≈10 units),
    // staggered a hair so their labels don't stack
    [...liveExtras.values()].forEach((r, i) => r.lane = -(0.55 + i * 0.35));
    if (liveExtras.size) fuelCard.style.display = "";
    racedSet = new Set([liveCtx.run.model, ...liveExtras.keys()]);
    renderRows();
  }
  // a model ticked mid-replay joins the race on the same clock — spawned
  // like a normal racer, synthetic fuel ticks until the cell fetch lands
  function addRacer(name) {
    const m = lb.models.find(mm => mm.model === name);
    if (!m || !replayCtx) return null;
    const used = new Set(replayCtx.racers.map(r => r.color));
    const color = RACER_COLORS.find(c => !used.has(c)) || RACER_COLORS[0];
    const tids = replayCtx.segs.map(s => s.id)
      .filter(t => m.tests[t]?.time_ms != null);
    const r = { m, name, tids, ownSeg: {}, total: 0, color };
    tids.forEach(t => { r.ownSeg[t] = m.tests[t].time_ms; r.total += m.tests[t].time_ms; });
    if (!r.total) return null;
    r.isLeader = false;
    r.bot = makeBot("x");
    r.bot.div.style.setProperty("--botc", color);
    r.bot.lab.style.color = color;
    r.fuel = fuelRow(name, color);
    r.fuel.el.classList.add("x");
    rowsBox.append(r.fuel.el);
    r.caseRows = tids.map(t => ({ tid: t, name: tName(t),
      ms: m.tests[t].time_ms, status: "scored" }));
    replayCtx.racers.push(r);
    replayCtx.single = replayCtx.racers.length === 1;
    replayCtx.racers.forEach((rr, i) =>
      rr.lane = (i - (replayCtx.racers.length - 1) / 2) * 0.5);
    Promise.all(tids.map(tid =>
      api.get(`/api/cell?model=${encodeURIComponent(name)}&test=${encodeURIComponent(tid)}`)
        .catch(() => null))).then(cells => {
      if (!replayCtx?.racers.includes(r)) return;
      const real = [];
      cells.forEach((d, i) => (d?.cases || []).forEach(c => real.push(
        { tid: tids[i], name: `${tName(tids[i])}/${c.case_id}`,
          ms: c.duration_ms || 1000, status: c.status,
          score: judged(c) })));
      if (real.length) r.caseRows = real;
    });
    return r;
  }
  // tick/untick mid-race: live → add/remove a pace bot; replay → add/hide
  function syncRacers(name) {
    if (mode === "live") { syncLiveExtras(); return; }
    if (mode !== "replay" && mode !== "done") return;
    let r = replayCtx?.racers.find(r => r.name === name);
    if (!r) {
      if (mode !== "replay" || !selSet.has(name)) return;
      r = addRacer(name);       // joins the field mid-race
      if (!r) return;
    }
    r.hidden = !selSet.has(name);
    r.bot.div.style.display = r.hidden ? "none" : "";
    r.fuel.el.style.display = r.hidden ? "none" : "";
    r.hidden ? racedSet.delete(name) : racedSet.add(name);
    // nobody left on track → the replay is over
    if (!replayCtx.racers.some(r => !r.hidden)) { stopReplay(); return; }
    if (mode === "replay") {
      const n = replayCtx.racers.filter(r => !r.hidden).length;
      statusLine.textContent = `racing ${n} model${n > 1 ? "s" : ""}`;
    }
  }
  const replayBtn = el("button", { class: "btn primary", disabled: true, onclick: () => {
    if (mode === "replay") stopReplay();
    else startReplay([...selSet]
      .map(n => lb.models.find(m => m.model === n)).filter(Boolean));
  } });
  const lbHeadRow = el("div", { class: "tk-lbhead" }, lbHead, statusLine, replayBtn);
  function paintBtn() {
    const racing = mode === "replay", live = mode === "live";
    replayBtn.textContent = racing ? "■ stop the replay"
      : live ? "● live — replay locked"
      : selSet.size ? `▶ replay selected (${selSet.size})` : "▶ replay selected";
    replayBtn.className = racing ? "btn danger" : "btn primary";
    replayBtn.disabled = live || (!racing && !selSet.size);
  }
  paintBtn();
  if (window.__ttKeyH) document.removeEventListener("keydown", window.__ttKeyH);
  window.__ttKeyH = e => {
    if (e.key !== "Enter" || !trackBox.isConnected) return;
    const t = e.target;
    // skip real text fields, and buttons — a focused button fires its own
    // click on Enter, so handling it here too would double-trigger
    if (t && (t.tagName === "TEXTAREA" || t.tagName === "SELECT" ||
        t.isContentEditable || t.tagName === "BUTTON" ||
        (t.tagName === "INPUT" &&
         !["checkbox", "radio", "range"].includes(t.type)))) return;
    if (mode === "replay") stopReplay();
    else if ((mode === "idle" || mode === "done") && selSet.size)
      startReplay([...selSet]
        .map(n => lb.models.find(m => m.model === n)).filter(Boolean));
  };
  document.addEventListener("keydown", window.__ttKeyH);
  function paintIdleTrack() {
    const segs = allKit.leader ? tests.map(t => t.id)
      .filter(tid => allKit.leader.m.tests[tid]?.time_ms != null)
      .map(tid => ({ id: tid, ms: allKit.leader.m.tests[tid].time_ms })) : [];
    if (allKit.leader) {
      paintClock(allKit.leader.l.lap / 1000,
        [allKit.leader.l.est ? "🏆 fastest lap, partly estimated — " : "🏆 fastest lap — ", el("span", { style: "color:var(--accent)" }, allKit.leader.m.model)]);
    }
    paintTrack(segs.length ? segs
      : tests.map(t => ({ id: t.id, ms: (testMedian(pacer, t.id) || 60000) })));
  }
  function stopReplay() {
    if (mode !== "replay" && mode !== "done") return;
    mode = "idle"; replayCtx = null; racedSet = new Set();
    clearExtras();
    fuelCard.style.display = "none";
    fuelStates.delete(mainFuel.g);
    mainFuel.g.innerHTML = ""; mainFuel.n.textContent = ""; paintBurn(mainFuel);
    mainFuel.nm.textContent = ""; mainFuel.t.textContent = "";
    fuelColor(mainFuel, "");
    paintCart(null);
    statusLine.textContent = "Tick models below, then hit replay";
    paintIdleTrack();
    renderRows(); paintBtn();
    pollLive();   // a live run re-takes the track if one is on the grid
  }
  function setScope(tids) {
    const key = tids ? [...tids].sort().join(",") : "";
    if (key === scopeKey) return;
    scopeKey = key;
    kit = tids ? makeKit(new Set(tids)) : allKit;
    lbHead.textContent = tids
      ? `speed leaderboard — the lap on track now (${tids.length} tests)`
      : "speed leaderboard — all tests · tick models, race them together";
    renderRows();
  }
  function buildLive(run, cases) {
    // sweep replay/finished bots only on handover — pace bots survive polls
    if (mode !== "live" || liveCtx?.run.id !== run.id) clearExtras();
    mode = "live"; statusLine.title = "";
    fuelCard.style.display = "";
    fuelColor(mainFuel, RACER_COLORS[0]);   // live strip = live bot's color
    mainFuel.nm.innerHTML = "";
    appx(mainFuel.nm, el("span", { class: "live-dot" }, "●"), " live ", run.model);
    const tids = JSON.parse(run.test_ids_json || "[]");
    setScope(tids);
    const byTest = {};
    cases.forEach(c => (byTest[c.test_id] = byTest[c.test_id] || []).push(c));
    const doneMs = cases.reduce((a, c) => a + (c.duration_ms || 0), 0);
    const runningCase = cases.find(c => c.status === "running");
    const startedAt = run.started_at ? Date.parse(run.started_at) : Date.now();
    // Only answering counts, as in the laps of the rivals: not the start of the
    // server. A run by an older version does not say when a case began; then it
    // is the moment this page saw it, or a guess for the first one it sees.
    const curKey = runningCase && `${runningCase.test_id}/${runningCase.case_id}`;
    const seen = liveCtx?.run.id === run.id ? liveCtx : null;
    const caseStart = runningCase?.started_at ? Date.parse(runningCase.started_at)
      : !seen ? startedAt + doneMs
      : seen.curKey === curKey ? seen.caseStart : Date.now();
    // The lap keeps the shape it started with: with the real times put in after
    // every answer, all the bots would shift, some of them backwards.
    const med = seen?.med ?? pacer;
    const exp = c => med[c.test_id]?.[c.case_id] ?? 120000;
    const sumExp = cs => cs.reduce((a, c) => a + exp(c), 0);
    let remaining = 0;
    cases.forEach(c => {
      if (c.duration_ms != null) return;
      if (c === runningCase)
        remaining += Math.max(0, exp(c) - Math.max(0, Date.now() - caseStart));
      else remaining += exp(c);
    });
    liveCtx = {
      run, doneMs, caseStart, curKey, remaining, fetchedAt: Date.now(),
      curName: runningCase ? `${tName(runningCase.test_id)}/${runningCase.case_id}` : "between cases",
      med, clock: seen?.clock ?? {},
      segs: tids.map(tid => ({ id: tid, ms: sumExp(byTest[tid] || []) || 1000 })),
      homeMs: sumExp(cases.filter(c => c.duration_ms != null)),     // answered, on the lap's scale
      estMs: cases.reduce((a, c) => a + (c.duration_ms ?? exp(c)), 0),
      caseStates: cases.map(c => c.status),
      caseScores: cases.map(judged),
      caseNames: cases.map(c => `${tName(c.test_id)}/${c.case_id}`),
      caseMs: cases.map(c => c.duration_ms ?? exp(c)),
      curExp: runningCase ? exp(runningCase) : 0,
      curTid: runningCase?.test_id || null,
      rival: kit.rivalFor(run.model),
      hasRunning: !!runningCase,
      tids,
    };
    selSet.add(run.model);            // the live bot is locked on the track
    renderRows();            // repaint — the racer's row gets its ●
    syncLiveExtras();        // ticked rivals join the race as pace bots
    paintBtn();
  }

  // chequered flag — hold the final frame, the rivals where they were
  function finish(fin) {
    const ok = fin.run.status === "completed", flag = ok ? "🏁" : "■";
    mode = "done"; replayCtx = null;
    paintTrack(fin.segs);
    const lap = fin.segs.reduce((a, s) => a + s.ms, 0) || 1;
    paintCart(ok ? 1 : Math.min(.99, fin.homeMs / lap), fin.run.model, false,   // a stopped run is not home
      ok && allKit.leader?.m.model === fin.run.model);
    paintClock(fin.doneMs / 1000, `${flag} ${ok ? "finished" : fin.run.status}`);
    mainFuel.nm.textContent = `${flag} ${fin.run.model}`;
    mainFuel.t.textContent = fmtDur(fin.doneMs / 1000);
    paintFuel(fin.caseStates, fin.caseNames, fin.caseMs, null, 0, null, RACER_COLORS[0], fin.caseScores);
    mainFuel.n.textContent = ok ? "" : `${fin.caseMs.filter((_, i) => fin.caseStates[i] !== "aborted").length} of ${fin.caseStates.length} answered`;
    paintRivals(fin.doneMs, 0, fin.segs, true, ok ? 1 : 0);
    statusLine.innerHTML = "";
    appx(statusLine, el("span", null, flag),
      ` ${ok ? "finished in" : fin.run.status + " after"} ${fmtDur(fin.doneMs / 1000)}`,
      ok ? [...liveExtras.values()].sort((a, b) => a.total - b.total).map(r => el("span", { class: "tk-gap" },
        ` · ${fmtDur(Math.abs(r.total - fin.doneMs) / 1000)} ${r.total > fin.doneMs ? "ahead of" : "behind"} ${r.name}`)) : null);
    statusLine.title = `${fin.run.model}: ${statusLine.textContent}`;     // many rivals do not fit
    renderRows(); paintBtn();
  }

  async function pollLive() {
    const d = await api.get("/api/runs?limit=50").catch(() => null);
    if (!d) return;                    // no answer is not a finish
    const running = d.runs.find(r => r.status === "running");
    const queued = d.runs.find(r => r.status === "queued");
    if (!running) {
      livePending = queued || null;
      let fin = liveCtx;
      liveCtx = null;                  // clear FIRST so the table drops its ●
      if (fin) {                       // the run just wrote results — refresh
        const [nl, np, det] = await Promise.all([   // before the table repaints
          api.get("/api/leaderboard").catch(() => null),
          api.get("/api/pacer").catch(() => null),
          api.get("/api/runs/" + fin.run.id).catch(() => null)]);
        // the last look was before the last answer
        if (det && mode === "live") {
          liveCtx = fin;               // the same race: its rivals stay
          buildLive(det.run, det.cases || []);
          fin = liveCtx; liveCtx = null;
        }
        if (nl?.models) lb = nl;
        if (np?.pacer) pacer = np.pacer;
        allKit = makeKit(null);
      }
      setScope(null);
      if (mode === "live" && fin) finish(fin);
      else if (queued) {
        statusLine.textContent = `⧖ next on the grid — ${queued.model} (${JSON.parse(queued.test_ids_json || "[]").length} tests)`;
      } else if (mode !== "replay" && mode !== "done") {
        statusLine.textContent = "Tick models below, then hit replay";
      }
      return;
    }
    livePending = running;
    if (mode === "replay") return;   // an explicit replay click owns the track
    const det = await api.get("/api/runs/" + running.id).catch(() => null);
    if (det) buildLive(det.run, det.cases || []);
  }

  // ---- replay ----------------------------------------------------------
  const RACER_COLORS = ["#5eead4", "#fbbf24", "#f472b6", "#a3e635", "#93c5fd", "#fb923c", "#c4b5fd"];
  async function startReplay(models) {
    const racers = models.map((m, i) => {
      const tids = tests.map(t => t.id).filter(tid => m.tests[tid]?.time_ms != null);
      return { m, name: m.model, tids,
               total: tids.reduce((a, t) => a + m.tests[t].time_ms, 0),
               ownSeg: Object.fromEntries(tids.map(t => [t, m.tests[t].time_ms])),
               color: RACER_COLORS[i % RACER_COLORS.length] };
    }).filter(r => r.total > 0);
    if (!racers.length) return;
    const single = racers.length === 1;
    // shared ring: the union of raced tests at field-median width — one lap
    // shape every racer drives at its own pace
    const base = tests.map(t => t.id).filter(tid =>
      racers.some(r => r.m.tests[tid]?.time_ms != null));
    const segs = base.map(t => ({ id: t, ms: testMedian(pacer, t)
      || racers.reduce((a, r) => a + (r.m.tests[t]?.time_ms || 0), 0) / racers.length || 60000 }));
    // per-case durations — each fuel strip burns at its own model's REAL pace
    await Promise.all(racers.map(async r => {
      const cells = await Promise.all(r.tids.map(tid =>
        api.get(`/api/cell?model=${encodeURIComponent(r.name)}&test=${encodeURIComponent(tid)}`).catch(() => null)));
      r.caseRows = [];
      cells.forEach((d, i) => (d?.cases || []).forEach(c => r.caseRows.push(
        { tid: r.tids[i], name: `${tName(r.tids[i])}/${c.case_id}`,
          ms: c.duration_ms || 1000, status: c.status,
          score: judged(c) })));
    }));
    clearExtras();
    paintCart(null);                    // the bot of a finished live run
    const rk = makeKit(new Set(base));
    const rival = single ? rk.rivalFor(racers[0].name) : null;
    racers.forEach((r, i) => {
      r.lane = single ? 0 : (i - (racers.length - 1) / 2) * 0.5;
      r.isLeader = rk.leader?.m.model === r.name;
      if (single) { r.bot = mainBot; r.fuel = mainFuel;
        mainFuel.nm.textContent = r.name;
        fuelColor(mainFuel, r.color); }
      else {
        r.bot = makeBot("x");
        r.bot.div.style.setProperty("--botc", r.color);
        r.bot.lab.style.color = r.color;
        // a crowd's names would pile up; the gauges below carry the colours
        r.bot.div.classList.toggle("nameless", racers.length > 5 && !r.isLeader);
        r.fuel = fuelRow(r.name, r.color);
        r.fuel.el.classList.add("x");
        rowsBox.append(r.fuel.el);
      }
    });
    mainFuel.el.style.display = single ? "" : "none";
    fuelCard.style.display = "";
    mode = "replay"; statusLine.title = "";
    replayCtx = { segs, racers, single, rival, rk,
                  sharedTotal: segs.reduce((a, s) => a + s.ms, 0) || 1,
                  ghostTotal: rival ? rk.proj(rival.m, base) : 0,
                  maxT: Math.max(...racers.map(r => r.total)),
                  dur: Math.min(45000, Math.max(8000,
                    Math.max(...racers.map(r => r.total)) / 40)),
                  start: Date.now() };
    statusLine.innerHTML = "";
    appx(statusLine,
      single ? `replaying lap — ${racers[0].name}` : `racing ${racers.length} models`,
      livePending ? el("a", { class: "chip", style: "margin-left:10px;cursor:pointer",
        onclick: () => { mode = "idle"; pollLive(); } },
        `● live: ${livePending.model} — watch`) : null);
    racedSet = new Set(racers.map(r => r.name));
    renderRows(); paintBtn();
  }
  // map virtual lap-time t onto the SHARED ring: walk the racer's own
  // per-test times; the current test's fraction lands inside that test's
  // shared segment — the bot always sits over the test it's burning
  function trackPos(ownSeg, segs, sharedTotal, t) {
    let cumS = 0, cumO = 0;
    for (const s of segs) {
      const o = ownSeg[s.id] || 0;
      if (!o) { cumS += s.ms; continue; }        // racer never ran this test
      if (t < cumO + o) return (cumS + (t - cumO) / o * s.ms) / sharedTotal;
      cumO += o; cumS += s.ms;
    }
    return 1;
  }
  // a racer's fuel walk at virtual lap-time vT — states + the burning tick
  function racerFuel(caseRows, vT) {
    let acc = 0, burnI = -1, burnStart = 0;
    const states = [], names = [], ms = [], scores = [];
    caseRows.forEach(c => {
      ms.push(c.ms); names.push(c.name); scores.push(c.score ?? null);
      if (vT >= acc + c.ms)
        states.push(["error", "timeout", "aborted"].includes(c.status) ? "error" : "scored");
      else if (vT > acc) { states.push("running"); burnI = states.length - 1; burnStart = acc; }
      else states.push("pending");
      acc += c.ms;
    });
    return { states, names, ms, scores, burnI, burnStart };
  }

  // ---- 500ms heartbeat ---------------------------------------------------
  function tick() {
    if (mode === "live" && liveCtx) {
      const caseElapsed = liveCtx.hasRunning ? Math.max(0, Date.now() - liveCtx.caseStart) : 0;
      // An answer tells only afterwards how much of its time was loading the
      // model, which does not count. The clock never jumps back for that: it
      // runs at half speed until it is right again.
      const now = Date.now(), ck = liveCtx.clock, real = liveCtx.doneMs + caseElapsed;
      const elapsed = ck.ms == null ? real : Math.max(real, ck.ms + (now - ck.at) / 2);
      Object.assign(ck, { ms: elapsed, at: now });
      const remaining = Math.max(0, liveCtx.remaining - (now - liveCtx.fetchedAt));
      // the bot lives inside the burning test's segment, crawling toward its
      // boundary in proportion to elapsed vs expected — an overrun saturates at
      // the boundary rather than drifting into the wrong test
      const total = liveCtx.segs.reduce((a, s) => a + s.ms, 0) || 1;
      const burnFrac = liveCtx.curExp ? caseElapsed / liveCtx.curExp : 0;
      const pos = Math.min(1, (liveCtx.homeMs + Math.min(caseElapsed, liveCtx.curExp)) / total);
      paintTrack(liveCtx.segs);
      paintCart(pos, liveCtx.run.model, liveCtx.hasRunning, false, true);
      // ticked rivals ride the same clock
      paintRivals(elapsed, remaining, liveCtx.segs);
      paintClock(elapsed / 1000,
        [el("span", { class: "live-dot" }, "●"), " live — answering time"]);
      const gt = liveCtx.rival ? kit.proj(liveCtx.rival.m, liveCtx.tids) : 0;
      statusLine.innerHTML = "";
      appx(statusLine, el("span", null, el("span", { class: "live-dot" }, "●"), el("span", { class: "status running" }, " live")),
        ` ${liveCtx.run.model}`,
        liveCtx.rival ? el("span", { class: "tk-gap" },
          elapsed + remaining <= gt
            ? ` · ${fmtDur((gt - elapsed - remaining) / 1000)} ahead of ${liveCtx.rival.m.model}`
            : ` · ${fmtDur((elapsed + remaining - gt) / 1000)} behind ${liveCtx.rival.m.model}`) : null);
      mainFuel.t.textContent = `${fmtDur(elapsed / 1000)} / ~${fmtDur(liveCtx.estMs / 1000)}`;
      paintFuel(liveCtx.caseStates, liveCtx.caseNames, liveCtx.caseMs,
        liveCtx.hasRunning ? burnFrac : null,
        Math.max(0, caseElapsed - (liveCtx.curExp || 0)), liveCtx.curTid,
        RACER_COLORS[0], liveCtx.caseScores);
    } else if (mode === "replay" && replayCtx) {
      const p = Math.min(1, (Date.now() - replayCtx.start) / replayCtx.dur);
      const vT = p * replayCtx.maxT;
      const rate = replayCtx.maxT / replayCtx.dur;
      paintClock(vT / 1000,
        `lap time — replay ×${rate >= 1 ? rate.toFixed(1) : rate.toFixed(2)}`);
      paintTrack(replayCtx.segs);
      const finished = p >= 1;
      const visible = replayCtx.racers.filter(r => !r.hidden);
      // the cup goes to the fastest QUALIFIED lap — a partial racer crosses
      // the flag early (shorter lap) but never takes the win
      const cand = visible.filter(r => replayCtx.rk.qualified(r.m));
      const pool = cand.length ? cand : visible;
      const winner = finished && pool.length
        ? pool.reduce((a, b) => a.total < b.total ? a : b) : null;
      const home = homeBy(visible, vT);
      replayCtx.racers.forEach(r => {
        if (r.hidden) return;
        const own = Math.min(vT, r.total);
        const pos = trackPos(r.ownSeg, replayCtx.segs, replayCtx.sharedTotal, own);
        const f = racerFuel(r.caseRows, own);
        const burnFrac = f.burnI >= 0 ? (own - f.burnStart) / f.ms[f.burnI] : null;
        const slot = home.indexOf(r);
        paintBot(r.bot, slot < 0 ? pos : 1, r.name, slot < 0,
          winner ? r === winner : false, slot < 0 ? r.lane : 0, false, Math.max(0, slot));
        r.fuel.t.textContent = finished
          ? `🏁 ${fmtDur(r.total / 1000)}`
          : `${fmtDur(own / 1000)} / ${fmtDur(r.total / 1000)}`;
        if (r.fuel === mainFuel)
          paintFuel(f.states, f.names, f.ms, burnFrac, 0,
            f.burnI >= 0 ? r.caseRows[f.burnI].tid : null, r.color, f.scores);
        else {
          const left = paintTicks(r.fuel.g, f.states, f.ms, burnFrac, r.color, f.scores, f.names);
          r.fuel.n.textContent = `${left}/${f.states.length}`;
          paintBurn(r.fuel, f.burnI >= 0 ? "burning " : "",
            f.burnI >= 0 ? el("span",
              { style: `color:hsl(${hue(r.caseRows[f.burnI].tid)} 60% 62%)` },
              r.caseRows[f.burnI].name) : null);
        }
      });
      // standings order — least time to the flag on top; lap total breaks
      // the rem=0 tie at the flag so finishers stack in true order
      visible.sort((a, b) => (a.total - Math.min(vT, a.total))
        - (b.total - Math.min(vT, b.total)) || a.total - b.total)
        .forEach(r => rowsBox.append(r.fuel.el));
      if (finished) {
        paintClock(winner.total / 1000,
          replayCtx.single ? "final lap" : `winning lap — ${winner.name}`);
        statusLine.innerHTML = "";
        if (replayCtx.single) {
          const wQual = replayCtx.rk.qualified(winner.m);
          const beat = wQual && replayCtx.ghostTotal
            && winner.total < replayCtx.ghostTotal;
          appx(statusLine, el("span", null, beat ? "🏆" : "🏁"),
            ` ${winner.name} — lap ${fmtDur(winner.total / 1000)}`,
            wQual && replayCtx.rival
              ? ` (${beat ? "beat" : "vs"} ${replayCtx.rival.m.model} ${fmtDur(replayCtx.ghostTotal / 1000)})` : "");
        } else {
          const second = pool.map(r => r.total).sort((a, b) => a - b)[1];
          appx(statusLine, el("span", null, "🏆"),
            ` ${winner.name} wins — lap ${fmtDur(winner.total / 1000)}`,
            second ? ` (+${fmtDur((second - winner.total) / 1000)} to 2nd)` : "");
        }
        mode = "done";              // hold the result — don't fall back to idle prompt
        paintBtn();                 // "stop the race" flips back to "replay selected"
      }
    }
  }
  const animT = setInterval(tick, 500);
  const pollT = setInterval(pollLive, 4000);
  routeCleanup = () => { clearInterval(animT); clearInterval(pollT); };

  // ---- speed leaderboard -------------------------------------------------
  const extremum = (m, dir) => {
    let best = null;
    for (const [tid, c] of Object.entries(m.tests))
      if (c.time_ms != null && kit.timed(m).has(tid) &&
          (!best || dir * (c.time_ms - best[1].time_ms) > 0)) best = [tid, c];
    return best;
  };
  const taVal = (m, key) => {
    if (key === "model") return m.model.toLowerCase();
    if (key === "lap") return kit.lap(m)?.lap ?? null;
    if (key === "gap") return kit.lap(m) != null && kit.leader ? kit.lap(m).lap - kit.leader.l.lap : null;
    if (key === "n") return kit.lap(m)?.n ?? null;
    if (key === "tps") return m.perf?.avg_tps ?? null;
    if (key === "ttft") return m.perf?.avg_ttft_s ?? null;
    if (key === "slowest") return extremum(m, 1)?.[1].time_ms ?? null;
  };
  const cols = [
    { key: "model", label: "model" }, { key: "lap", label: "lap ⏱", cls: "num", tip: "projected lap — real times + field-median estimates for tests a model hasn't run (~ = estimated · keeps laps fair across coverage gaps)" },
    { key: "gap", label: "+gap", cls: "num", tip: "time behind the leader" },
    { key: "tps", label: "t/s", cls: "num", tip: "avg tokens/sec — generation throughput once answering" },
    { key: "ttft", label: "ttft s", cls: "num", tip: "avg time to first token — seconds until the model starts writing (thinking counts)" },
    { key: "slowest", label: "slowest test", cls: "num" },
    { key: "n", label: "tests (cases)", cls: "num" },
  ];
  const tbl = el("table", { class: "speed-table" });
  const arrows = {};
  const tbody = el("tbody");
  function paintArrows() {
    for (const [k, { th, a }] of Object.entries(arrows)) {
      const on = stSort.key === k;
      th.classList.toggle("sorted", on);
      a.textContent = on ? (stSort.dir < 0 ? " ▾" : " ▴") : "";
    }
  }
  tbl.append(el("thead", null, el("tr", null,
    el("th", { class: "tk-selc", "data-tip": "tick models, then replay them together" }),
    cols.map(c => {
    const a = el("span", { class: "sort-arrow" });
    const th = el("th", { class: (c.cls || "") + " sortable",
      "data-tip": (c.tip ? c.tip + " · " : "") + "click to sort" }, c.label, a);
    arrows[c.key] = { th, a };
    th.onclick = () => {
      if (stSort.key === c.key) stSort.dir *= -1;
      else stSort = { key: c.key, dir: (c.key === "tps" || c.key === "n") ? -1 : 1 };
      paintArrows(); renderRows();
    };
    return th;
  }))));
  function renderRows() {
    tbody.innerHTML = "";
    const rows = lb.models.slice().sort((a, b) => {
      const av = taVal(a, stSort.key), bv = taVal(b, stSort.key);
      if (av == null && bv == null) return a.model.localeCompare(b.model);
      if (av == null) return 1;
      if (bv == null) return -1;
      const d = typeof av === "string" ? av.localeCompare(bv) : av - bv;
      return stSort.dir * d || a.model.localeCompare(b.model);
    });
    // partials sink below a divider — still tickable, never the leader; a
    // live model counts as covered (it's running the tests right now)
    const isQual = m => kit.qualified(m) || m.model === liveCtx?.run.model;
    const partials = rows.filter(m => !isQual(m));
    const addRow = (m, partial) => {
      const lap = kit.lap(m), slow = extremum(m, 1);
      const isLive = liveCtx?.run.model === m.model;
      const isLeader = kit.leader?.m.model === m.model;
      const tr = el("tr", { class: (isLeader ? "leader " : "") + (isLive ? "live" : "")
          + (racedSet.has(m.model) ? " sel" : "") + (partial ? " partial" : "") },
        el("td", { class: "tk-selc" },
          el("input", { type: "checkbox", class: "tk-sel",
            ...(isLive ? { checked: "", disabled: "",
                "data-tip": "live — locked on the track" }
              : selSet.has(m.model) ? { checked: "" } : {}),
            onclick: e => { e.stopPropagation();
              if (isLive) return;
              e.target.checked ? selSet.add(m.model) : selSet.delete(m.model);
              syncRacers(m.model);
              paintBtn(); } })),
        el("td", null,
          el("span", { class: "model-name" },
            isLeader ? "🏆 " : "", m.model),
          isLive ? el("span", { class: "tk-livetag" },
            el("span", { class: "run-dot running" }, "●"),
            el("span", { class: "tk-livetxt" }, " live")) : null),
        el("td", { class: "num" }, lap ? el("span", { class: "mono",
            "data-tip": lap.est
              ? `projected lap — ${plural(lap.est, "test")} estimated from the field median so laps stay comparable across coverage gaps`
              : "lap — all real times" },
          (lap.est ? "~" : "") + fmtDur(lap.lap / 1000)) : "–"),
        el("td", { class: "num dim" }, isLeader ? "leader"
          : lap && kit.leader && !partial ? `+${fmtDur((lap.lap - kit.leader.l.lap) / 1000)}` : "–"),
        el("td", { class: "num dim" }, m.perf?.avg_tps ?? "–"),
        el("td", { class: "num dim" }, fmtTtft(m.perf?.avg_ttft_s)),
        el("td", { class: "num dim" }, slow ? `${tName(slow[0])} ${fmtDur(slow[1].time_ms / 1000)}` : "–"),
        el("td", { class: "num dim" }, lap
          ? `${lap.n} (${[...kit.timed(m)].reduce((a, t) => a + (m.tests[t].n || 0), 0)})` : "–"));
      tr.dataset.model = m.model;
      tr.style.cursor = "pointer";
      tr.dataset.tip = isLive ? "live — racing right now"
        : "click to tick this model for a race";
      tr.onclick = () => {
        if (isLive) return;                       // locked — can't unseat
        const cb = tr.querySelector(".tk-sel");
        cb.checked = !cb.checked;
        cb.checked ? selSet.add(m.model) : selSet.delete(m.model);
        syncRacers(m.model);                      // pace bots join instantly
        paintBtn();
      };
      tbody.append(tr);
    };
    rows.filter(isQual).forEach(m => addRow(m, false));
    if (partials.length) {
      tbody.append(el("tr", { class: "cov-sep" }, el("td",
        { colspan: cols.length + 1 },
        `incomplete coverage — ran under half of the ${kit.nBase} timed tests · can race, won't take the cup`)));
      partials.forEach(m => addRow(m, true));
    }
  }
  tbl.append(tbody);
  app.append(lbHeadRow);
  app.append(el("div", { class: "card table-scroll" }, tbl));
  paintArrows();
  renderRows();

  // ---- opening state -------------------------------------------------------
  await pollLive();
  if (mode !== "live") {
    paintIdleTrack();
    paintCart(null);   // empty grid — no bot until a race or replay starts
    if (mode === "idle" && !statusLine.textContent)
      statusLine.textContent = "Tick models below, then hit replay";
  }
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
  [/^#\/speedtest\/?$/, viewSpeedtest],
  [/^#\/timetrial\/?$/, () => { location.hash = "#/speedtest"; }],
  [/^#\/timeattack\/?$/, () => { location.hash = "#/speedtest"; }],
  [/^#\/review\/?$/, viewReview],
  [/^#\/model\/([^?]+)$/, m => viewModel(decodeURIComponent(m[1]))],
  [/^#\/compare/, () => {   // legacy link -> merged Compare page (vertical)
    const p = new URLSearchParams(location.hash.split("?")[1] || "");
    const ms = p.get("models");
    location.hash = "#/?orient=v" + (ms ? "&models=" + encodeURIComponent(ms) : "");
  }],
];

let routeGen = 0;
async function route() {
  const gen = ++routeGen;
  refreshLiveNav();                         // on entry, and right after a launch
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
                ["#/test", "tests"], ["#/run", "runs"], ["#/speedtest", "speedtest"]];
window.addEventListener("hashchange", () => {
  setActiveNav((NAV_OF.find(([p]) => location.hash.startsWith(p)) || [0, "dash"])[1]);
  route();
});
// one-click login: /?token=<tok> → trade for the cookie, scrub the URL
(async () => {
  const t = new URLSearchParams(location.search).get("token");
  if (t) {
    try {
      await fetch("/api/login", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: t }) });
    } catch {}
    history.replaceState(null, "", location.pathname + location.hash);
  }
  connectBus();
  checkEngines();
  // servers start and stop outside this page too, so keep the label current
  setInterval(() => { if (!document.hidden) checkEngines(); }, 15000);
  setInterval(() => { if (!document.hidden) refreshLiveNav(); }, 5000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { checkEngines(); refreshLiveNav(); } });
  route();
})();
