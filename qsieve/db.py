# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SQLite storage for runs and case results.

Schema is versioned via PRAGMA user_version. Final score convention:
  score_final = COALESCE(score_human, score_auto)
i.e. a human review always overrides the deterministic grader.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    seed INTEGER NOT NULL DEFAULT 42,
    options_json TEXT NOT NULL DEFAULT '{}',
    model_meta_json TEXT NOT NULL DEFAULT '{}',
    hardware TEXT NOT NULL DEFAULT '',
    test_ids_json TEXT NOT NULL DEFAULT '[]',
    n_cases INTEGER NOT NULL DEFAULT 0,
    n_done INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    telemetry_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS case_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    test_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    prompt_rendered TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '{}',
    system TEXT,
    response TEXT NOT NULL DEFAULT '',
    score_auto REAL,
    score_human REAL,
    human_note TEXT,
    grader_detail_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    ttft_ms INTEGER,
    duration_ms INTEGER,
    tps REAL,
    prompt_tokens INTEGER,
    eval_tokens INTEGER,
    transcript_json TEXT,
    thinking TEXT,
    done_reason TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    load_ms INTEGER,
    prompt_tps REAL,
    UNIQUE(run_id, test_id, case_id)
);
CREATE INDEX IF NOT EXISTS idx_cases_run ON case_results(run_id);
CREATE INDEX IF NOT EXISTS idx_cases_test ON case_results(test_id);
CREATE INDEX IF NOT EXISTS idx_cases_review ON case_results(status) WHERE status = 'needs_review';

-- free-form model notes; run_id optionally anchors a note to one run
CREATE TABLE IF NOT EXISTS model_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL,
    run_id TEXT,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        # the daemon and the CLI write at the same time
        self._conn.execute("PRAGMA busy_timeout = 10000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            ver = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if ver < SCHEMA_VERSION:
                for table, col, kind in (
                    ("case_results", "thinking", "TEXT"),          # 2
                    ("case_results", "done_reason", "TEXT"),
                    ("case_results", "load_ms", "INTEGER"),        # 3
                    ("case_results", "prompt_tps", "REAL"),
                    ("runs", "error", "TEXT"),
                    ("runs", "telemetry_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("case_results", "started_at", "TEXT"),        # 4
                ):
                    have = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                    if col not in have:
                        self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.commit()

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, args).fetchone()

    def _x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------ runs

    def create_run(
        self,
        model: str,
        test_ids: list[str],
        n_cases: int,
        seed: int,
        options: dict[str, Any],
        model_meta: dict[str, Any] | None = None,
        hardware: str = "",
    ) -> str:
        rid = uuid.uuid4().hex[:12]
        self._x(
            """INSERT INTO runs (id, model, status, created_at, seed, options_json,
                                 model_meta_json, hardware, test_ids_json, n_cases)
               VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)""",
            (
                rid,
                model,
                _now(),
                seed,
                json.dumps(options),
                json.dumps(model_meta or {}),
                hardware,
                json.dumps(test_ids),
                n_cases,
            ),
        )
        return rid

    def set_run_status(self, run_id: str, status: str, *, started: bool = False, finished: bool = False) -> None:
        sets = ["status = ?"]
        args: list[Any] = [status]
        if started:
            sets.append("started_at = ?")
            args.append(_now())
        if finished:
            sets.append("finished_at = ?")
            args.append(_now())
        args.append(run_id)
        self._x(f"UPDATE runs SET {', '.join(sets)} WHERE id = ?", tuple(args))

    def update_run(self, run_id: str, **fields: Any) -> None:
        vals = [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                for v in fields.values()]
        self._x(f"UPDATE runs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                (*vals, run_id))

    def start_run(self, run_id: str) -> bool:
        """queued -> running. False when the run was aborted in the meantime."""
        return bool(self._x("UPDATE runs SET status = 'running', started_at = ? "
                            "WHERE id = ? AND status = 'queued'", (_now(), run_id)))

    def abort_queued(self, run_id: str) -> bool:
        """queued -> aborted. False when the run has already started."""
        n = self._x("UPDATE runs SET status = 'aborted', finished_at = ? "
                    "WHERE id = ? AND status = 'queued'", (_now(), run_id))
        if n:
            self.abort_open_cases(run_id)
        return bool(n)

    def bump_done(self, run_id: str) -> None:
        self._x("UPDATE runs SET n_done = n_done + 1 WHERE id = ?", (run_id,))

    def next_queued_model(self, exclude_run_id: str) -> str | None:
        """The tag the next run will use, which can differ from the name its
        results are kept under."""
        row = self._one(
            "SELECT model, options_json FROM runs WHERE status = 'queued' AND id != ? "
            "ORDER BY created_at, rowid LIMIT 1", (exclude_run_id,))
        if not row:
            return None
        return json.loads(row["options_json"] or "{}").get("launched_tag") or row["model"]

    def mark_dead_runs_aborted(self, keep: str = "") -> int:
        """Crash recovery — runs left in queued/running state when their
        process died (SIGKILL, power loss). Only call when you know no live
        runner exists (e.g. the run lock was just probe-acquired)."""
        n = self._x(
            "UPDATE runs SET status = 'aborted', finished_at = ? "
            "WHERE status IN ('queued','running') AND id != ?", (_now(), keep))
        if n:
            self._x("UPDATE case_results SET status = 'aborted' "
                    "WHERE status IN ('pending','running') AND run_id != ?", (keep,))
        return n

    def abort_open_cases(self, run_id: str) -> None:
        """Interrupt path: flip a run's never-finished cases to 'aborted'
        (distinct from the global crash sweep — scoped to one run)."""
        self._x(
            "UPDATE case_results SET status = 'aborted', error = 'interrupted' "
            "WHERE run_id = ? AND status IN ('pending','running')", (run_id,))

    def get_run(self, run_id: str) -> dict | None:
        row = self._one("SELECT * FROM runs WHERE id = ?", (run_id,))
        return dict(row) if row else None

    def list_runs(self, limit: int = 100, offset: int = 0) -> list[dict]:
        rows = self._q(
            """SELECT * FROM runs
               ORDER BY created_at DESC LIMIT ? OFFSET ?""",
            (limit, offset),
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ whole models

    def drop_archive(self) -> None:
        """Deleted models used to be hidden by this table. Now they are deleted;
        what was hidden shows up again as results without a model. Only for the
        one daemon: an older process may still read the table."""
        self._x("DROP TABLE IF EXISTS model_archive")

    def names_kept(self) -> set[str]:
        """Every model name that something is stored under."""
        return {r[0] for r in self._q("SELECT model FROM runs UNION SELECT model FROM model_notes")}

    def open_runs(self, models: list[str]) -> list[str]:
        marks = ",".join("?" * len(models))
        return [r[0] for r in self._q(
            f"SELECT id FROM runs WHERE model IN ({marks}) AND status IN ('queued','running')",
            tuple(models))]

    def everything_about(self, models: list[str]) -> dict[str, list[dict]]:
        """All rows kept under these names, oldest first."""
        marks, args = ",".join("?" * len(models)), tuple(models)
        return {
            "runs": [dict(r) for r in self._q(
                f"SELECT * FROM runs WHERE model IN ({marks}) ORDER BY created_at, rowid", args)],
            "cases": [dict(r) for r in self._q(
                f"SELECT * FROM case_results WHERE run_id IN "
                f"(SELECT id FROM runs WHERE model IN ({marks})) ORDER BY id", args)],
            "notes": [dict(r) for r in self._q(
                f"SELECT * FROM model_notes WHERE model IN ({marks}) ORDER BY id", args)]}

    def count_about(self, models: list[str]) -> dict[str, int]:
        marks, args = ",".join("?" * len(models)), tuple(models)
        runs = f"(SELECT id FROM runs WHERE model IN ({marks}))"
        return {"runs": self._one(f"SELECT COUNT(*) FROM runs WHERE model IN ({marks})", args)[0],
                "cases": self._one(f"SELECT COUNT(*) FROM case_results WHERE run_id IN {runs}", args)[0],
                "notes": self._one(f"SELECT COUNT(*) FROM model_notes WHERE model IN ({marks})", args)[0]}

    def delete_results(self, models: list[str]) -> None:
        """Runs, their cases and all notes under these names, for good."""
        marks, args = ",".join("?" * len(models)), tuple(models)
        runs = f"(SELECT id FROM runs WHERE model IN ({marks}))"
        with self._lock, self._conn:         # all of it or nothing
            self._conn.execute(f"DELETE FROM model_notes WHERE model IN ({marks}) "
                               f"OR run_id IN {runs}", args * 2)
            self._conn.execute(f"DELETE FROM case_results WHERE run_id IN {runs}", args)
            self._conn.execute(f"DELETE FROM runs WHERE model IN ({marks})", args)

    def models_with_results(self) -> list[dict]:
        """Every model name that has runs — live or orphaned."""
        rows = self._q(
            """SELECT model, COUNT(*) AS n_runs, MAX(created_at) AS last_run
               FROM runs
               GROUP BY model ORDER BY last_run DESC"""
        )
        return [dict(r) for r in rows]

    def latest_model_meta(self, model: str) -> dict:
        """model_meta snapshot from the model's most recent run."""
        row = self._one(
            "SELECT model_meta_json FROM runs WHERE model = ? "
            "ORDER BY created_at DESC LIMIT 1", (model,))
        return json.loads(row[0]) if row else {}

    def relink_model(self, old: str, new: str) -> int:
        """Point old-name results at a new model name (model renamed in ollama).
        Returns number of runs moved."""
        n = self._x("UPDATE runs SET model = ? WHERE model = ?", (new, old))
        if n:
            self._x("UPDATE model_notes SET model = ? WHERE model = ?", (new, old))
        return n

    # ------------------------------------------------------------ cases

    def add_case(self, run_id: str, test_id: str, case_id: str) -> None:
        self._x(
            """INSERT OR IGNORE INTO case_results (run_id, test_id, case_id, status, created_at)
               VALUES (?, ?, ?, 'pending', ?)""",
            (run_id, test_id, case_id, _now()),
        )

    def update_case(self, run_id: str, test_id: str, case_id: str, **fields: Any) -> None:
        if fields.get("status") == "running":
            fields["started_at"] = _now()
        sets, args = [], []
        for k, v in fields.items():
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            sets.append(f"{k} = ?")
            args.append(v)
        args += [run_id, test_id, case_id]
        self._x(
            f"UPDATE case_results SET {', '.join(sets)} WHERE run_id = ? AND test_id = ? AND case_id = ?",
            tuple(args),
        )

    def get_cases(self, run_id: str) -> list[dict]:
        rows = self._q(
            "SELECT * FROM case_results WHERE run_id = ? ORDER BY id", (run_id,)
        )
        return [dict(r) for r in rows]

    def answered_cases(self) -> list[dict]:
        """Every case with a finished answer, of every run."""
        return [dict(r) for r in self._q(
            """SELECT c.*, r.model FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE c.status IN ('scored', 'needs_review') ORDER BY c.id""")]

    def get_case(self, result_id: int) -> dict | None:
        row = self._one("SELECT * FROM case_results WHERE id = ?", (result_id,))
        return dict(row) if row else None

    _REVIEW = """WITH latest AS (
                   SELECT c.test_id, c.case_id, r.model, MAX(r.created_at) AS latest_ts
                   FROM case_results c JOIN runs r ON r.id = c.run_id
                   WHERE r.status IN ('completed', 'running')
                   GROUP BY c.test_id, c.case_id, r.model
               )
               SELECT {cols} FROM case_results c
               JOIN runs r ON r.id = c.run_id
               JOIN latest l ON l.test_id = c.test_id AND l.case_id = c.case_id AND l.model = r.model
                            AND l.latest_ts = r.created_at
               WHERE c.status = 'needs_review'
               {tail}"""

    def review_queue(self, limit: int = 1000) -> list[dict]:
        # Latest run per (model, test, case) wins, as in leaderboard() — a re-run
        # supersedes the same case of older passes, not its neighbours. Running runs
        # count too: their needs_review cases appear live and hide the old
        # pass immediately; queued/failed/aborted runs don't supersede.
        rows = self._q(self._REVIEW.format(
            cols="c.*, r.model", tail="ORDER BY c.run_id DESC, c.id LIMIT ?"), (limit,))
        return [dict(r) for r in rows]

    def review_count(self) -> int:
        """How many cases review_queue() would hold, without loading them."""
        return self._one(self._REVIEW.format(cols="COUNT(*) AS n", tail=""))["n"]

    def set_human_score(self, result_id: int, score: float, note: str | None = None) -> None:
        self._x(
            "UPDATE case_results SET score_human = ?, human_note = ?, status = 'scored' WHERE id = ?",
            (max(0.0, min(100.0, float(score))), note, result_id),
        )

    def prev_human_verdict(
        self, model: str, test_id: str, case_id: str, run_id: str
    ) -> dict | None:
        """Latest human verdict for (model, test, case) in runs completed
        BEFORE run_id — used to carry the verdict across deterministic
        reruns (runner compares the stored response, not just the score)."""
        from .engine.aliases import registry_name
        rows = self._q(
            """SELECT c.response, c.score_human, c.human_note, c.run_id, r.model AS rmodel
               FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE c.test_id = ? AND c.case_id = ? AND c.score_human IS NOT NULL
                 AND r.status = 'completed'
                 AND r.created_at < (SELECT created_at FROM runs WHERE id = ?)
               ORDER BY r.created_at DESC, c.id DESC""",
            (test_id, case_id, run_id),
        )
        for r in rows:
            if registry_name(r["rmodel"]) == registry_name(model):
                return dict(r)
        return None

    # ------------------------------------------------------------ model notes

    def add_model_note(self, model: str, note: str, run_id: str | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO model_notes (model, run_id, note, created_at) VALUES (?,?,?,?)",
                (model, run_id, note.strip(), _now()),
            )
            self._conn.commit()
            return cur.lastrowid

    def model_notes(self, model: str) -> list[dict]:
        """The model's human-written log: free notes + every human/judge
        note attached to its case results, newest first. Case notes carry
        the run + case they were judged on — a model-level remarks feed."""
        from .engine.aliases import registry_name
        want = registry_name(model)
        out: list[dict] = []
        for r in self._q(
            "SELECT id, model, run_id, note, created_at FROM model_notes"
        ):
            if registry_name(r["model"]) == want:
                out.append({"kind": "note", "id": r["id"], "note": r["note"],
                            "run_id": r["run_id"], "created_at": r["created_at"]})
        for r in self._q(
            """SELECT c.test_id, c.case_id, c.score_human, c.human_note,
                      c.run_id, c.created_at, r.model AS rmodel
               FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE c.human_note IS NOT NULL AND c.human_note != ''"""
        ):
            if registry_name(r["rmodel"]) == want:
                out.append({"kind": "case", "note": r["human_note"],
                            "run_id": r["run_id"], "created_at": r["created_at"],
                            "test_id": r["test_id"], "case_id": r["case_id"],
                            "score_human": r["score_human"]})
        out.sort(key=lambda n: n["created_at"], reverse=True)
        return out

    def note_counts(self) -> dict[str, int]:
        """notes per (canonical) model — free notes + case notes."""
        from .engine.aliases import registry_name
        counts: dict[str, int] = {}
        for r in self._q("SELECT model FROM model_notes"):
            m = registry_name(r["model"])
            counts[m] = counts.get(m, 0) + 1
        for r in self._q(
            """SELECT r.model FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE c.human_note IS NOT NULL AND c.human_note != ''"""
        ):
            m = registry_name(r["model"])
            counts[m] = counts.get(m, 0) + 1
        return counts

    def carry_verdicts(self) -> int:
        """Backfill: revive human verdicts masked by reruns. For every
        (model, test, case) whose latest completed-run row lacks
        score_human, find the most recent earlier verdict and copy it when
        the stored response is identical — the same rule the runner applies
        live. Returns the number of rows updated."""
        from .engine.aliases import registry_name
        norm = lambda t: " ".join((t or "").split())
        rows = self._q(
            """SELECT c.id, c.response, c.status, c.score_human, c.human_note,
                      c.test_id, c.case_id, c.run_id, r.model, r.created_at
               FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE r.status = 'completed'
               ORDER BY r.created_at, c.id"""
        )
        latest: dict[tuple, sqlite3.Row] = {}
        verdict: dict[tuple, sqlite3.Row] = {}
        for r in rows:
            k = (registry_name(r["model"]), r["test_id"], r["case_id"])
            latest[k] = r
            if r["score_human"] is not None:
                verdict[k] = r
        n = 0
        for k, l in latest.items():
            v = verdict.get(k)
            if (not v or l["score_human"] is not None
                    or l["status"] in ("error", "timeout", "aborted")
                    or norm(l["response"]) != norm(v["response"])):
                continue
            note = re.sub(r"\s*\[carried from run [a-f0-9]+\]", "",
                          (v["human_note"] or "")).strip()
            tag = f"[carried from run {v['run_id'][:8]}]"
            self._x(
                "UPDATE case_results SET score_human = ?, human_note = ?, status = 'scored' WHERE id = ?",
                (v["score_human"], f"{note} {tag}".strip(), l["id"]),
            )
            n += 1
        return n

    def run_pending(self, run_id: str) -> bool:
        row = self._one(
            "SELECT COUNT(*) AS n FROM case_results WHERE run_id = ? AND status IN ('pending','running')",
            (run_id,),
        )
        return bool(row and row["n"])

    # ------------------------------------------------------------ leaderboard

    def leaderboard(self, weights: dict[tuple[str, str], float] | None = None) -> list[dict]:
        """Latest result per case across completed runs; mean over the cases,
        weighted by `weights[(test_id, case_id)]` where the test sets them.
        A partial (filtered) run supersedes only the cases it ran, not the
        whole cell — single-case reruns patch the cell, not replace it.
        Failed cases (error/timeout) score 0 — a non-answer is not a pass."""
        from .engine.aliases import registry_name
        rows = self._q(
            """
            SELECT c.test_id, c.case_id, c.status, c.score_auto, c.score_human,
                   c.tps, c.duration_ms,
                   -- opencode reports whole messages, so its first token means nothing
                   CASE WHEN c.transcript_json IS NULL THEN c.ttft_ms END AS ttft_ms,
                   r.model, r.model_meta_json, r.id AS run_id, r.created_at AS run_at
            FROM case_results c JOIN runs r ON r.id = c.run_id
            WHERE r.status = 'completed'
            ORDER BY r.created_at, c.id
            """
        )
        latest: dict[tuple, dict] = {}
        for r in rows:
            d = dict(r)
            d["model"] = registry_name(d["model"])
            latest[(d["test_id"], d["model"], d["case_id"])] = d
        cells: dict[tuple, dict] = {}
        for (tid, model, _), c in latest.items():
            cell = cells.setdefault((tid, model), {
                "test_id": tid, "model": model, "run_id": c["run_id"],
                "run_at": c["run_at"], "model_meta_json": c["model_meta_json"],
                "_scores": [], "_tps": [], "_ttft": [], "_dur": [],
                "n": 0, "n_failed": 0, "n_human": 0, "pending": 0,
            })
            if c["run_at"] >= cell["run_at"]:
                cell.update(run_id=c["run_id"], run_at=c["run_at"],
                            model_meta_json=c["model_meta_json"])
            cell["n"] += 1
            w = (weights or {}).get((tid, c["case_id"]), 1.0)
            if c["status"] in ("error", "timeout"):
                cell["_scores"].append((0.0, w))
                cell["n_failed"] += 1
            elif c["status"] == "aborted":
                cell["n_failed"] += 1
            else:
                s = c["score_human"] if c["score_human"] is not None else c["score_auto"]
                if s is not None:
                    cell["_scores"].append((s, w))
                if c["status"] == "needs_review":
                    cell["pending"] += 1
            if c["score_human"] is not None:
                cell["n_human"] += 1
            for dst, src in (("_tps", "tps"), ("_ttft", "ttft_ms"), ("_dur", "duration_ms")):
                if c[src] is not None:
                    cell[dst].append(c[src])
        out = []
        for cell in cells.values():
            total = sum(w for _, w in cell["_scores"])
            cell["score"] = sum(s * w for s, w in cell["_scores"]) / total if total else None
            cell["avg_tps"] = (sum(cell["_tps"]) / len(cell["_tps"])) if cell["_tps"] else None
            cell["avg_ttft"] = (sum(cell["_ttft"]) / len(cell["_ttft"])) if cell["_ttft"] else None
            cell["avg_duration"] = (sum(cell["_dur"]) / len(cell["_dur"])) if cell["_dur"] else None
            cell["time_ms"] = sum(cell["_dur"]) if cell["_dur"] else None
            for k in ("_scores", "_tps", "_ttft", "_dur"):
                del cell[k]
            out.append(cell)
        return out

    def pacer(self) -> dict[str, dict[str, float]]:
        """Expected wall time per case — median duration_ms across all
        completed runs (all models). Speedtest sizes track segments with
        these until a live run supplies real numbers."""
        rows = self._q(
            """SELECT c.test_id, c.case_id, c.duration_ms
               FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE r.status = 'completed' AND c.duration_ms IS NOT NULL
               ORDER BY c.test_id, c.case_id, c.duration_ms"""
        )
        groups: dict[tuple, list] = {}
        for r in rows:
            groups.setdefault((r["test_id"], r["case_id"]), []).append(r["duration_ms"])
        out: dict[str, dict[str, float]] = {}
        for (tid, cid), ds in groups.items():
            m = len(ds) // 2
            med = ds[m] if len(ds) % 2 else (ds[m - 1] + ds[m]) / 2
            out.setdefault(tid, {})[cid] = med
        return out

    def cell_cases(self, model: str, test_id: str) -> list[dict]:
        """Latest result per case for one (model, test) cell across all
        completed runs — same merge semantics as leaderboard()."""
        from .engine.aliases import registry_name
        rows = self._q(
            """SELECT c.*, r.model, r.created_at AS run_at
               FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE c.test_id = ? AND r.status = 'completed'
               ORDER BY r.created_at, c.id""",
            (test_id,),
        )
        latest: dict[str, dict] = {}
        for r in rows:
            d = dict(r)
            if registry_name(d["model"]) != model:
                continue
            latest[d["case_id"]] = d
        return list(latest.values())

    def profile(self, model: str) -> dict:
        """What is known about one model: its latest result per case next to
        how the other models did on that case, and what its runs cost."""
        from .engine.aliases import registry_name
        rows = self._q(
            """SELECT c.test_id, c.case_id, c.status, c.score_auto, c.score_human,
                      c.tps, c.prompt_tps, c.ttft_ms, c.duration_ms, c.load_ms,
                      c.prompt_tokens, c.eval_tokens, c.done_reason,
                      r.model, r.id AS run_id
               FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE r.status = 'completed'
               ORDER BY r.created_at, c.id""")
        latest: dict[tuple, dict] = {}
        for r in rows:
            d = dict(r)
            d["model"] = registry_name(d["model"])
            d["score"] = (0.0 if d["status"] in ("error", "timeout") else
                          d["score_human"] if d["score_human"] is not None else d["score_auto"])
            latest[(d["test_id"], d["case_id"], d["model"])] = d
        field: dict[tuple, list[float]] = {}
        for (tid, cid, m), d in latest.items():
            if m != model and d["score"] is not None:
                field.setdefault((tid, cid), []).append(d["score"])
        cases = []
        for (tid, cid, m), d in latest.items():
            if m != model:
                continue
            others = field.get((tid, cid), [])
            d["field_n"] = len(others)
            d["field_mean"] = round(sum(others) / len(others), 1) if others else None
            cases.append(d)
        sizes = {r["id"]: r for r in self._q(
            """SELECT c.run_id || '/' || c.test_id || '/' || c.case_id AS id,
                      LENGTH(c.thinking) AS t, LENGTH(c.response) AS a
               FROM case_results c WHERE c.run_id IN (SELECT id FROM runs WHERE status = 'completed')""")
        } if cases else {}
        for d in cases:
            s = sizes.get(f"{d['run_id']}/{d['test_id']}/{d['case_id']}")
            d["thinking_chars"], d["answer_chars"] = (s["t"] or 0, s["a"] or 0) if s else (0, 0)
        runs = [dict(r) for r in self._q(
            """SELECT id, model, status, created_at, started_at, finished_at, n_cases, n_done,
                      error, model_meta_json, telemetry_json
               FROM runs
               ORDER BY created_at DESC""") if registry_name(r["model"]) == model]
        return {"cases": cases, "runs": runs}

    def model_scores(self, model: str) -> list[dict]:
        rows = self._q(
            """SELECT c.test_id, c.case_id, c.score_auto, c.score_human, c.status,
                      r.created_at
               FROM case_results c JOIN runs r ON r.id = c.run_id
               WHERE r.model = ? AND r.status = 'completed'
               ORDER BY c.test_id, c.case_id, r.created_at""",
            (model,),
        )
        return [dict(r) for r in rows]

    def distinct_models(self) -> list[dict]:
        rows = self._q(
            """SELECT model, model_meta_json, COUNT(DISTINCT id) AS runs, MAX(created_at) AS last
               FROM runs WHERE status = 'completed'
               GROUP BY model ORDER BY last DESC"""
        )
        return [dict(r) for r in rows]
