# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Everything known about one model, as a file that outlives the model.

A zip with four views of the same data:
  report.md     the summary: place, strengths, speed, what it got wrong
  answers.md    every question with its answer
  results.csv   one row per case, for a spreadsheet
  results.json  all of it: every run, answer, thinking text, transcript, note
"""

from __future__ import annotations

import csv
import io
import json
import re
import statistics
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .. import __version__
from ..db import DB
from ..spec import TestSpec, case_weights


def mean_scores(cells: Iterable[tuple[str, float | None, float]]) -> tuple[dict[str, float | None], float | None]:
    """(category, score, weight) per test -> category means and their mean,
    the overall score. The web UI does the same in scoresOf()."""
    by: dict[str, list[tuple[float, float]]] = {}
    for cat, score, weight in cells:
        kept = by.setdefault(cat, [])
        if score is not None and weight > 0:
            kept.append((score, weight))
    cats = {c: sum(s * w for s, w in v) / sum(w for _, w in v) if v else None for c, v in by.items()}
    have = [v for v in cats.values() if v is not None]
    return cats, sum(have) / len(have) if have else None


def slug(model: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", model)


def _parsed(row: dict[str, Any]) -> dict[str, Any]:
    """x_json text columns -> x as data."""
    out = {}
    for k, v in row.items():
        if k.endswith("_json"):
            k = k.removesuffix("_json")
            v = json.loads(v) if v else None
        out[k] = v
    return out


def _score(c: dict[str, Any]) -> float | None:
    if c["status"] in ("error", "timeout"):
        return 0.0
    return c["score_human"] if c["score_human"] is not None else c["score_auto"]


def _fence(text: str | None) -> str:
    text = (text or "").strip("\n") or "(empty)"
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    marks = "`" * max(3, longest + 1)
    return f"{marks}\n{text}\n{marks}\n"


def _num(v: float | None, digits: int = 1) -> str:
    return "–" if v is None else f"{v:.{digits}f}".rstrip("0").rstrip(".") if digits else f"{v:.0f}"


def _collect(db: DB, tests: dict[str, TestSpec], model: str, names: list[str]) -> dict[str, Any]:
    raw = db.everything_about(names)
    rows = [r for r in db.leaderboard(case_weights(tests)) if r["model"] == model]

    def of(tid: str) -> tuple[str, float]:
        t = tests.get(tid)
        return (t.category, t.weight) if t else ("?", 1.0)
    cats, overall = mean_scores((of(r["test_id"])[0], r["score"], of(r["test_id"])[1])
                                for r in rows if r["test_id"] in tests)
    cases: dict[str, list[dict]] = {}
    for c in raw["cases"]:
        cases.setdefault(c["run_id"], []).append({**_parsed(c), "score": _score(c)})
    return {
        "format": "quantsieve-model-export", "version": 1,
        "model": model, "stored_as": names, "qsieve_version": __version__,
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "overall": overall, "categories": cats,
        "tests": [{"test_id": r["test_id"], "name": tests[r["test_id"]].name if r["test_id"] in tests else "",
                   "category": of(r["test_id"])[0], "score": r["score"], "cases": r["n"],
                   "failed": r["n_failed"], "avg_tps": r.get("avg_tps"), "run_id": r["run_id"]}
                  for r in sorted(rows, key=lambda r: (of(r["test_id"])[0], r["test_id"]))],
        "notes": raw["notes"],
        "runs": [{**_parsed(r), "cases": cases.get(r["id"], [])} for r in raw["runs"]],
    }


def _bar(score: float | None) -> str:
    n = round((score or 0) / 10)
    return "█" * n + "░" * (10 - n)


def _time(ms: float) -> str:
    s = ms / 1000
    return f"{s:.1f} s" if s < 10 else f"{s:.0f} s" if s < 90 else f"{s / 60:.0f} min"


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _energy(t: dict[str, Any]) -> str:
    if not t.get("gpu_wh"):
        return "–"
    return f"{t['gpu_wh']} Wh, GPU only" if t.get("cpu_wh") is None else f"{t['gpu_wh'] + t['cpu_wh']:.1f} Wh"


def _table_md(head: list[str], rows: list[list[Any]], right: str = "") -> list[str]:
    """`right` names the columns with numbers."""
    def cell(v: Any) -> str:
        return " ".join(str(v).split()).replace("|", "\\|")
    return ["| " + " | ".join(head) + " |",
            "|" + "|".join("---:" if h and h in right.split(",") else "---" for h in head) + "|",
            *("| " + " | ".join(cell(v) for v in r) + " |" for r in rows), ""]


def _error(text: str) -> str:
    """OpenCode reports a whole event log; the message in it is what counts."""
    if m := re.search(r"""['"]message['"]: (?:'([^']+)'|"([^"]+)")""", text):
        return m[1] or m[2]
    return " ".join(text.split())[:300]


def _report(db: DB, tests: dict[str, TestSpec], d: dict[str, Any]) -> str:
    model, runs = d["model"], d["runs"]
    if not d["tests"]:
        return (f"# {model}\n\nNo finished run, so there are no scores. "
                "What there is stands in results.json.\n")
    # the others, to tell a weak model from a hard test
    per_model: dict[str, list[tuple[str, float | None, float]]] = {}
    for r in db.leaderboard(case_weights(tests)):
        if t := tests.get(r["test_id"]):
            per_model.setdefault(r["model"], []).append((t.category, r["score"], t.weight))
    enough = 0.8 * max((len(v) for v in per_model.values()), default=0)    # as on Compare
    board = {m: mean_scores(v) for m, v in per_model.items() if len(v) >= enough}
    others = [cats for m, (cats, _) in board.items() if m != model]
    overall = d["overall"]
    place = ""
    if model in board and overall is not None:
        ahead = sum(1 for m, (_, o) in board.items() if m != model and (o or 0) > overall)
        place = f", place {ahead + 1} of {len(board)}"

    cases = [{**c, "s": _score(c)} for t in d["tests"] for c in db.cell_cases(model, t["test_id"])]
    solved = [c for c in cases if (c["s"] or 0) >= 99.5]
    cats = sorted(((c, v) for c, v in d["categories"].items() if v is not None), key=lambda x: -x[1])
    out = [f"# {model}\n", f"**{_num(overall)} of 100{place}.** Solved {len(solved)} of "
           f"{_count(len(cases), 'question')} completely."]
    if len(cats) > 1:
        out[-1] += f" Best at {cats[0][0]} ({_num(cats[0][1])}), weakest at {cats[-1][0]} ({_num(cats[-1][1])})."
    out.append("")

    meta, tele = runs[-1]["model_meta"] or {}, [r["telemetry"] for r in runs if r.get("telemetry")]
    chat = [c for c in cases if c["transcript_json"] is None]
    tps = [c["tps"] for c in chat if c["tps"]]
    took = [c["duration_ms"] for c in cases if c["duration_ms"]]
    late = sum(c["status"] == "timeout" for c in cases)
    broken = sum(c["status"] == "error" for c in cases)
    loops = sum(c["done_reason"] == "loop" for c in cases)
    trouble = [_count(n, w) for n, w in ((late, "timeout"), (broken, "error")) if n]
    trouble += [f"{loops} stuck in a loop"] if loops else []
    facts = [
        ("Engine", f"{meta.get('engine') or 'ollama'} "
                   f"{meta.get('engine_version') or meta.get('ollama_version') or ''}".strip()),
        ("Model", ", ".join(x for x in (
            f"{meta['parameter_size']} parameters" if meta.get("parameter_size") else "",
            meta.get("quantization_level") or "",
            f"{meta['size_gb']} GB" if meta.get("size_gb") else "") if x)),
        ("Writing speed", f"{_num(statistics.median(tps), 0)} tokens per second (median)" if tps else ""),
        ("Time per question", f"{_time(statistics.median(took))} (median), longest {_time(max(took))}" if took else ""),
        ("Thinks before it answers", "yes" if any(c["thinking"] for c in chat) else "no"),
        ("Video memory", f"{max(t['vram_gb'] for t in tele if t.get('vram_gb'))} GB at most"
         if any(t.get("vram_gb") for t in tele) else ""),
        ("Went wrong", ", ".join(trouble)),
        ("Tested on", runs[-1]["hardware"]),
        ("Exported", d["exported_at"][:16].replace("T", " "))]
    out += _table_md(["", ""], [[f"**{k}**", v] for k, v in facts if v])

    out.append("## Strengths and weaknesses\n")
    rows = []
    for c, v in cats:
        rest = [o[c] for o in others if o.get(c) is not None]
        mid = statistics.median(rest) if rest else None
        diff = "" if mid is None else f"{round(v) - round(mid):+d}"
        rows.append([c, f"`{_bar(v)}`", _num(v, 0), _num(mid, 0), "0" if diff == "+0" else diff])
    out += _table_md(["category", "", "score", "others", "difference"], rows, "score,others,difference")
    out.append(f"*Others* is the median of the {_count(len(others), 'other model')} tested at the time of this export.\n"
               if others else "")

    out.append("## Tests\n")
    rows = []
    for t in d["tests"]:
        mine = [c for c in cases if c["test_id"] == t["test_id"]]
        missed = [c["case_id"] for c in mine if (c["s"] or 0) < 99.5]
        n = len(mine)
        rows.append([t["name"] or t["test_id"], f"{n - len(missed)} of {n}", _num(t["score"], 0),
                     "all" if n and len(missed) == n and n > 1 else ", ".join(missed) or "–"])
    out += _table_md(["test", "solved", "score", "not fully solved"], rows, "solved,score")

    field = [c for c in db.profile(model)["cases"] if c["field_mean"] is not None and c["score"] is not None]
    for title, sign in (("Better than the others", 1), ("Worse than the others", -1)):
        top = sorted((c for c in field if sign * (c["score"] - c["field_mean"]) >= 20),
                     key=lambda c: -sign * (c["score"] - c["field_mean"]))[:5]
        if top:
            out.append(f"## {title}\n")
            out += _table_md(["question", "score", "others on average"],
                             [[f"{c['test_id']} / {c['case_id']}", _num(c["score"], 0), _num(c["field_mean"], 0)]
                              for c in top], "score,others on average")
    if d["notes"]:
        out.append("## Notes\n")
        out += [f"- {n['created_at'][:10]}: {' '.join(n['note'].split())}" for n in d["notes"]] + [""]
    out.append("## Runs\n")
    out += _table_md(["started", "status", "answers", "energy"], [
        [r["created_at"][:16].replace("T", " "), r["status"], f"{r['n_done']} of {r['n_cases']}",
         _energy(r.get("telemetry") or {})]
        for r in reversed(runs)], "answers,energy")
    out.append("---\n\nScores go from 0 to 100. The overall score is the mean of the category scores, from the "
               "latest finished answer to each question.\n\n"
               "In this folder: [answers.md](answers.md) has every question with its answer, "
               "[results.csv](results.csv) one row per answer, [results.json](results.json) everything, "
               "older runs, thinking texts and agent transcripts included.\n")
    return "\n".join(out)


def _answers(db: DB, d: dict[str, Any]) -> str:
    out = [f"# {d['model']}: questions and answers\n",
           "The latest finished answer to each question. The summary is in [report.md](report.md).\n"]
    for t in d["tests"]:
        out.append(f"## {t['name'] or t['test_id']}\n\n{t['test_id']}, {t['category']}, score {_num(t['score'])}\n")
        for c in db.cell_cases(d["model"], t["test_id"]):
            took = f", {_time(c['duration_ms'])}" if c["duration_ms"] else ""
            how = "" if c["status"] == "scored" else f", {c['status'].replace('_', ' ')}"
            out.append(f"### {c['case_id']}: {_num(_score(c))}{how}{took}\n")
            if c["system"]:
                out.append(f"**System prompt**\n\n{_fence(c['system'])}")
            out.append(f"**Question**\n\n{_fence(c['prompt_rendered'])}")
            if c["response"] or not c["error"]:
                out.append(f"**Answer**\n\n{_fence(c['response'])}")
            if c["error"]:
                out.append(f"**Error:** {_error(c['error'])}\n")
            if c["human_note"]:
                out.append(f"**Reviewer:** {' '.join(c['human_note'].split())}\n")
    return "\n".join(out)


_COLS = ("run_id", "run_at", "test_id", "category", "case_id", "status", "score", "score_auto", "score_human",
         "duration_ms", "ttft_ms", "tps", "prompt_tokens", "eval_tokens", "done_reason", "error", "human_note")


def _table(d: dict[str, Any], tests: dict[str, TestSpec]) -> str:
    f = io.StringIO()
    w = csv.DictWriter(f, _COLS, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in d["runs"]:
        for c in r["cases"]:
            t = tests.get(c["test_id"])
            w.writerow({**c, "run_at": r["created_at"], "category": t.category if t else ""})
    return f.getvalue()


def export_model(db: DB, tests: dict[str, TestSpec], model: str, names: list[str]) -> tuple[str, bytes]:
    """-> (file name, zip)"""
    d = _collect(db, tests, model, names)
    top = f"{slug(model)}_{datetime.now():%Y-%m-%d_%H%M%S}"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{top}/report.md", _report(db, tests, d))
        z.writestr(f"{top}/answers.md", _answers(db, d))
        z.writestr(f"{top}/results.csv", _table(d, tests))
        z.writestr(f"{top}/results.json", json.dumps(d, ensure_ascii=False, indent=1))
    return f"{top}.zip", buf.getvalue()


def save_export(folder: Path, name: str, data: bytes) -> Path:
    """Write the zip and read it back: what comes next may be a deletion."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    with zipfile.ZipFile(path) as z:
        if bad := z.testzip():
            raise OSError(f"{path}: {bad} is damaged")
    return path
