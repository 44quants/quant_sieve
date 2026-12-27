"""Everything known about one model, as a file that outlives the model.

A zip with three views of the same data:
  report.md     to read: scores, then every question with its answer
  results.csv   one row per case, for a spreadsheet
  results.json  all of it: every run, answer, thinking text, transcript, note
"""

from __future__ import annotations

import csv
import io
import json
import re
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


def _report(db: DB, d: dict[str, Any]) -> str:
    meta = d["runs"][-1]["model_meta"] if d["runs"] else {}
    facts = [("Overall score", _num(d["overall"])),
             ("Engine", f"{meta.get('engine') or 'ollama'} "
                        f"{meta.get('engine_version') or meta.get('ollama_version') or ''}".strip()),
             ("Quantization", meta.get("quantization_level")), ("Parameters", meta.get("parameter_size")),
             ("Size", f"{meta['size_gb']} GB" if meta.get("size_gb") else ""),
             ("Hardware", d["runs"][-1]["hardware"] if d["runs"] else ""),
             ("Runs", str(len(d["runs"]))), ("Exported", d["exported_at"])]
    out = [f"# {d['model']}: QuantSieve results\n"]
    out += [f"- {k}: {v}" for k, v in facts if v]
    out += ["\nScores go from 0 to 100 and use the latest finished answer to each question. "
            "The overall score is the mean of the category means.\n",
            "## Scores\n", "| category | test | score | cases | timeouts and errors | tokens/s |",
            "|---|---|---:|---:|---:|---:|"]
    out += [f"| {t['category']} | {t['test_id']} | {_num(t['score'])} | {t['cases']} | {t['failed'] or 0} "
            f"| {_num(t['avg_tps'])} |" for t in d["tests"]]
    if d["notes"]:
        out.append("\n## Notes\n")
        out += [f"- {n['created_at'][:10]}: {n['note']}" for n in d["notes"]]
    out.append("\n## Answers\n")
    for t in d["tests"]:
        out.append(f"### {t['name'] or t['test_id']} ({t['test_id']})\n")
        for c in db.cell_cases(d["model"], t["test_id"]):
            took = f", {_num(c['duration_ms'] / 1000)} s" if c["duration_ms"] else ""
            out.append(f"#### {c['case_id']}: {_num(_score(c))} ({c['status']}{took})\n")
            if c["system"]:
                out.append(f"System prompt:\n\n{_fence(c['system'])}")
            out.append(f"Question:\n\n{_fence(c['prompt_rendered'])}\nAnswer:\n\n{_fence(c['response'])}")
            if c["error"]:
                out.append(f"Error: {c['error']}\n")
            if c["human_note"]:
                out.append(f"Reviewer: {c['human_note']}\n")
    out.append("Thinking texts, agent transcripts and older runs are in results.json.\n")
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
        z.writestr(f"{top}/report.md", _report(db, d))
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
