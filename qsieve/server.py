# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""FastAPI server: REST API + SSE progress stream + static web UI.

The UI is dependency-free vanilla JS served from qsieve/web/.
Every endpoint needs the auth token (Bearer or qsieve_token cookie) except
/api/health, /api/login, /login and the static assets the login flow needs.
`qsieve token` prints it.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hmac
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    JSONResponse, RedirectResponse, Response, StreamingResponse)
from pydantic import BaseModel

from . import __version__
from .config import (
    Config, ConfigError, config_stamp, ensure_token, get_config, load_config)
from .db import DB
from .engine import gpu, removal
from .engine.aliases import registry_name
from .engine.engines import EngineError, runnable
from .engine.export import export_model, save_export
from .engine.judge import grading_context, judge_case
from .engine.runner import EventBus, RunJob, Runner
from .engine.runlock import RunLock, RunLockError
from .spec import (
    TestSpec, case_weights, load_all, load_test_file,
    matches_labels, parse_label_selector,
)
from .webui import Assets, page


# request models must live at module scope so FastAPI can resolve
# the string annotations under `from __future__ import annotations`
class LoginBody(BaseModel):
    token: str


class ValidateBody(BaseModel):
    yaml: str


class CreateTestBody(BaseModel):
    yaml: str


class LaunchBody(BaseModel):
    tests: list[str]
    models: list[str]
    options: dict[str, Any] = {}


class ReviewBody(BaseModel):
    result_id: int
    score: float
    note: str | None = None


class PullBody(BaseModel):
    name: str


class NoteBody(BaseModel):
    note: str
    run_id: str | None = None


class JudgeBody(BaseModel):
    model: str
    result_ids: list[int] | None = None
    run_id: str | None = None
    for_model: str | None = None   # benchmarked model — judge only its pending cases


class RelinkBody(BaseModel):
    old: str
    new: str


class _Inbox:
    """One browser tab's events. Runs publish from their own threads; a tab
    sleeps until something arrives, and a burst of tokens for one case is
    joined into a single event."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._ready = asyncio.Event()
        self._events: list[dict] = []
        self._lock = threading.Lock()

    def put_nowait(self, ev: dict) -> None:
        with self._lock:
            last = self._events[-1] if self._events else None
            if (ev.get("type") == "delta" and last and last.get("type") == "delta"
                    and all(last[k] == ev[k] for k in ("run_id", "test_id", "case_id"))):
                self._events[-1] = {**last, "delta": last["delta"] + ev["delta"],
                                    "n": last.get("n", 1) + 1}
            else:
                self._events.append(ev)
        with contextlib.suppress(RuntimeError):      # the loop is already closed
            self._loop.call_soon_threadsafe(self._ready.set)

    async def take(self) -> list[dict]:
        await self._ready.wait()
        self._ready.clear()
        with self._lock:
            events, self._events = self._events, []
        return events


class AppState:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db = DB(cfg.db_path)
        self.bus = EventBus()
        self.tests, self.test_errors = load_all(cfg.test_dirs())
        self.runner = Runner(cfg, self.db, self.tests, self.bus)
        self.engines = self.runner.engines
        self.ollama = self.engines.ollama
        self.pulls: dict[str, dict] = {}
        self.judge: dict[str, Any] = {"running": False}
        self.judge_abort: threading.Event | None = None
        self._conf_seen = config_stamp()
        self.sweep_dead_runs()

    def reload_servers(self) -> None:
        """Follow [[servers]] in config.toml; the CLI or the user may edit it."""
        now = config_stamp()
        if now == self._conf_seen:
            return
        self._conf_seen = now
        try:
            self.cfg.servers = load_config().servers
        except ConfigError:
            return                    # half-edited: go on with what we have
        self.engines.set_servers(self.cfg.servers)

    def sweep_dead_runs(self) -> None:
        """Runs die with their process — mark rows abandoned by a crashed
        process 'aborted'. Probe the run lock: if another process (CLI or
        another server) is actively running, leave statuses alone."""
        probe = RunLock(self.cfg.home / "run.lock")
        try:
            probe.acquire({"via": "sweep"})
        except RunLockError as e:
            live = e.holder.get("run_id")
            if live:        # that one is running; everything else is left over
                self.db.mark_dead_runs_aborted(keep=live)
            return
        try:
            self.db.mark_dead_runs_aborted()
        finally:
            probe.release()

    def reload_tests(self) -> None:
        self.tests, self.test_errors = load_all(self.cfg.test_dirs())
        self.runner.tests = self.tests


def _clean_pull_err(e: Exception) -> str:
    """'pull model manifest: 412: X\n\nY' -> 'X Y' — strip the op:code prefix,
    collapse the daemon's scattered whitespace into one line."""
    msg = re.sub(r"\s+", " ", str(e)).strip()
    m = re.match(r"^[\w ./()-]+:\s*\d{3}:\s*(.+)$", msg)
    return (m.group(1) if m else msg).strip()


def _pull_worker(state: "AppState", name: str) -> None:
    """Stream `ollama pull` progress through the daemon's /api/pull endpoint."""
    st = state.pulls[name]
    layers: dict[str, tuple[int, int]] = {}
    try:
        with httpx.Client(timeout=None) as cli:
            with cli.stream("POST", state.cfg.ollama_url + "/api/pull",
                            json={"name": name, "stream": True}) as r:
                if r.status_code != 200:
                    try:
                        raise RuntimeError(json.loads(r.read())["error"])
                    except (json.JSONDecodeError, KeyError, TypeError):
                        raise RuntimeError(f"daemon returned HTTP {r.status_code}")
                for line in r.iter_lines():
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if "error" in msg:
                        raise RuntimeError(msg["error"])
                    st["status"] = msg.get("status", "pulling")
                    if msg.get("total"):
                        layers[msg.get("digest", "?")] = (msg.get("completed", 0), msg["total"])
                        tot = sum(t for _, t in layers.values())
                        done = sum(c for c, _ in layers.values())
                        st["pct"] = round(done / tot * 100, 1) if tot else None
                    state.bus.publish({"type": "pull_progress", "model": name,
                                       "status": st["status"], "pct": st["pct"]})
                    if msg.get("status") == "success":
                        break
        st.update(status="done", pct=100)
        state.bus.publish({"type": "pull_done", "model": name, "ok": True})
    except Exception as e:
        st.update(status="error", error=_clean_pull_err(e))
        state.bus.publish({"type": "pull_done", "model": name, "ok": False,
                           "error": st["error"]})


def _spec_summary(t: TestSpec, cfg: Config) -> dict[str, Any]:
    return {
        "id": t.id,
        "name": t.name,
        "description": t.description,
        "version": t.version,
        "category": t.category,
        "tags": t.tags,
        "labels": t.labels,
        "runner": t.runner,
        "n_cases": len(t.cases),
        "path": str(t.path),
        "user_test": cfg.user_tests_dir in t.path.parents or t.path.parent == cfg.user_tests_dir,
    }


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or get_config()
    state = AppState(cfg)
    token_file = cfg.conf_dir / "token"
    _token_cache = {"val": ensure_token(cfg.conf_dir), "mtime": -1}

    def current_token() -> str:
        # Re-read only when the file changed — `qsieve token --rotate`
        # applies to a running daemon on the next request.
        try:
            mtime = token_file.stat().st_mtime_ns
        except FileNotFoundError:
            mtime = -1
        if mtime != _token_cache["mtime"]:
            _token_cache.update(val=ensure_token(cfg.conf_dir), mtime=mtime)
        return _token_cache["val"]

    app = FastAPI(title="QuantSieve", version=__version__)
    app.state.bus = state.bus
    app.state.runner = state.runner
    app.state.db = state.db

    # ------------------------------------------------------------ auth
    # Token auth + host/origin guards. Localhost-only doesn't stop drive-by
    # browser POSTs to 127.0.0.1 — the token does; the Host/Origin checks
    # stop DNS-rebinding and cross-site form posts before that.
    # Public: the login flow itself + the static assets index.html needs
    # before the ?token= bootstrap can trade the URL token for the cookie.
    OPEN_PATHS = {"/login", "/api/login", "/api/health",
                  "/style.css", "/app.js", "/sieve.js", "/logo.svg",
                  "/favicon.svg", "/favicon.ico", "/apple-touch-icon.png"}
    LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

    def _same(a: str, b: str) -> bool:
        # as bytes: compare_digest raises on non-ASCII text
        return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode())

    def _harden(r, path: str):
        h = r.headers
        h["X-Content-Type-Options"] = "nosniff"
        h["X-Frame-Options"] = "DENY"            # no clickjacking a delete button
        h["Referrer-Policy"] = "no-referrer"     # login links carry the token
        h["Cache-Control"] = ("public, max-age=31536000, immutable"
                              if path.startswith("/v-") and r.status_code == 200
                              else "no-cache" if not path.startswith("/api/") else "no-store")
        return r

    @app.middleware("http")
    async def auth(req: Request, call_next):
        path = req.url.path
        host = (req.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in LOCAL_HOSTS:
            return JSONResponse({"detail": "forbidden host"}, 403)
        if req.method in ("POST", "PUT", "DELETE", "PATCH"):
            origin = req.headers.get("origin")
            if origin is not None:
                oh = (origin.split("://", 1)[-1]
                      .rsplit(":", 1)[0].strip("[]"))
                if oh not in LOCAL_HOSTS:
                    return JSONResponse({"detail": "forbidden origin"}, 403)
        if re.sub(r"^/v-[0-9a-f]{8}(?=/)", "", path) in OPEN_PATHS:
            return _harden(await call_next(req), path)
        tok = ((req.headers.get("authorization") or "")
               .removeprefix("Bearer ").strip()
               or req.cookies.get("qsieve_token")
               or req.query_params.get("token"))
        if not tok or not _same(tok, current_token()):
            if path.startswith("/api/") or req.method != "GET":
                return JSONResponse({"detail": "unauthorized — run "
                                            "`qsieve token` for the API token"}, 401)
            # keep ?token= through the redirect — login.html trades it
            return RedirectResponse(
                "/login" + (f"?{req.url.query}" if req.url.query else ""))
        return _harden(await call_next(req), path)

    @app.get("/api/health")
    def health():
        return {"ok": True, "version": __version__}

    @app.post("/api/login")
    def login(body: LoginBody):
        if not _same(body.token.strip(), current_token()):
            return JSONResponse({"ok": False}, 401)
        r = JSONResponse({"ok": True})
        r.set_cookie("qsieve_token", current_token(), httponly=True,
                     samesite="strict", max_age=365 * 86400)
        return r

    @app.get("/login", include_in_schema=False)
    def login_page():
        return page("login.html")

    _MAX_YAML = 512 * 1024  # test specs are small; refuse blobs (yaml-parse memory bomb guard)
    _MODEL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$")

    def _model_ok(name: str) -> bool:
        return bool(_MODEL_RE.match(name)) and len(name) <= 128

    def _check_yaml_size(text: str) -> None:
        if len(text.encode("utf-8", "ignore")) > _MAX_YAML:
            raise HTTPException(413, "yaml too large")

    # ------------------------------------------------------------ meta

    @app.get("/api/config")
    def get_cfg():
        return {
            "ollama_url": cfg.ollama_url,
            "home": str(cfg.home),
            "version": __version__,
            "test_errors": state.test_errors,
        }

    @app.get("/api/agent")
    def agent_manifest():
        """Self-describing manifest for autonomous agents — everything needed to
        drive QuantSieve without reading source. See AGENTS.md in the repo for
        the narrative version; /docs for the full OpenAPI UI."""
        return {
            "name": "QuantSieve",
            "purpose": "Benchmark harness for local LLMs: ollama models and any OpenAI-compatible server (llama.cpp, Basalt, vLLM), plus OpenCode agentic runs.",
            "auth": "all endpoints need Authorization: Bearer <token> — `qsieve token` prints it (qsieve_token cookie or ?token= also accepted)",
            "ui": "/",
            "openapi": "/openapi.json",
            "docs": "/docs",
            "concepts": {
                "test": "YAML spec of N cases; filter by ?labels=domain:code&lang=pl or ?q=term",
                "model": "an ollama tag, or the name of a [[servers]] entry in config.toml; GET /api/models lists both, 'engine' tells them apart, 'state' says whether a server is up",
                "run": "{tests × one model} job; cases execute sequentially; runs queue on a GPU lock (one at a time)",
                "case_result": "prompt/response/metrics/grader score per case; statuses: pending|running|scored|needs_review|error|timeout",
                "review": "needs_review cases wait for a score — human (POST /api/review) or LLM judge (POST /api/review/judge)",
                "score_final": "COALESCE(score_human, score_auto) — any review verdict overrides the auto-grader",
            },
            "workflows": {
                "run_benchmark": [
                    "GET /api/tests?labels=domain:code — pick test ids",
                    "GET /api/models — pick models (a server with can_start is started for the run and stopped after it; shared_with shows weight-blob sharing; 'missing' lists names with results that are gone from ollama)",
                    "POST /api/launch {tests:[ids], models:[names], options:{seed,temperature,num_ctx,cases:{test:[case_ids]}}} → {run_ids}",
                    "GET /api/runs/{id} — poll until active=false (or subscribe GET /api/events SSE)",
                    "GET /api/leaderboard — aggregated scores (cells carry time_ms — Speedtest lap segments)",
                    "GET /api/pacer — median case durations, the expected-time model for live progress",
                ],
                "model_renamed": [
                    "A tag renamed/deleted in ollama leaves results under the old name — visible in GET /api/models 'missing'",
                    "POST /api/models/relink {old:'<old name>', new:'<existing tag>'} — moves all runs onto the new tag",
                    "or DELETE /api/models/<old name> — deletes the orphaned results (saved to <home>/exports first unless ?export=false)",
                    "GET /api/models/<name>/notes — the model's remarks feed: free notes + human/judge case notes (each with run_id + test/case)",
                    "GET /api/models/<name>/profile — everything about one model: latest result per case with the other models' mean on it (field_mean), speeds, thinking size, and what its runs cost (telemetry: VRAM, watts and Wh of the GPUs, and of the processor if it can be read)",
                    "POST /api/models/<name>/notes {note, run_id?} — attach a general or run-anchored note",
                    "rerun note: a human verdict carries onto a rerun when the new response is identical (tests pin temp 0 + seed); a diverged response goes back to needs_review",
                ],
                "delete_model": [
                    "Only when the user asks for it: this removes the model from ollama or config.toml, its files from disk, and all its results",
                    "GET /api/models/<name>/removal — exactly what would go and what stays; changes nothing",
                    "GET /api/models/<name>/export — all results of the model as a zip (report.md, answers.md, results.csv, results.json)",
                    "DELETE /api/models/<name>?export=true|false&files=true|false — export=true (default) saves that zip to <home>/exports first; files=false keeps the model files of a [[servers]] entry",
                ],
                "judge_pending": [
                    "GET /api/review — list needs_review cases from the latest run per model+test+case (a re-run supersedes older pending; rubric+reference attached)",
                    "POST /api/review/judge {model:'qwen4-256k:35b-a3b-q4_K_M'} — empty body fields = whole queue; or scope: {result_ids:[..]} / {run_id:'..'} / {for_model:'<benchmarked model>'}",
                    "GET /api/review/count — {n} pending, without the payload",
                    "GET /api/review/judge — poll job {running,done,total,judged,errors,aborted}; POST /api/review/judge/abort cancels (queued, between cases, or mid-generation)",
                    "verdicts land in score_human with note '[judge <model>] …' — humans can still override via POST /api/review",
                ],
                "manual_score": ["POST /api/review {result_id, score:0-100, note}"],
                "author_test": "qsieve agent-prompt prints the YAML authoring spec; validate via POST /api/tests/validate or `qsieve validate <file>`",
            },
            "gpu_etiquette": "Runs and judge jobs serialize on a flock — safe to launch batches, they queue. A run owns the GPUs: it unloads other ollama models and stops other configured local servers. Do NOT use local models while a run is active: concurrent load pollutes timings.",
            "cli_equivalents": {
                "run": "qsieve run -t <test-glob> -m <model>",
                "judge": "qsieve judge -m <model> [--run <id>|--result <id>...]",
                "results": "qsieve results -r <run_id>",
                "leaderboard": "qsieve leaderboard",
                "relink": "qsieve relink <old name> <existing tag>",
            },
        }

    # ------------------------------------------------------------ tests

    def _match(t: TestSpec, labels: str | None, q: str | None) -> bool:
        if not matches_labels(t.labels, parse_label_selector(labels)):
            return False
        terms = [s.strip().lower() for s in (q or "").split(",") if s.strip()]
        if terms:
            hay = f"{t.id} {t.name} {t.category}".lower()
            return any(term in hay for term in terms)
        return True

    @app.get("/api/tests")
    def list_tests(labels: str | None = None, q: str | None = None):
        state.reload_tests()
        return {"tests": [_spec_summary(t, cfg) for t in state.tests.values()
                          if _match(t, labels, q)],
                "errors": state.test_errors}

    @app.get("/api/labels")
    def label_facets():
        """Label vocabulary: {key: {value: count}} across all loaded tests."""
        state.reload_tests()
        facets: dict[str, dict[str, int]] = {}
        none_counts: dict[str, int] = {}
        all_keys: set[str] = set()
        for t in state.tests.values():
            all_keys.update(t.labels)
            for k, vals in t.labels.items():
                for v in vals:
                    facets.setdefault(k, {})[v] = facets.setdefault(k, {}).get(v, 0) + 1
        for k in all_keys:
            n = sum(1 for t in state.tests.values() if k not in t.labels)
            if n:
                none_counts[k] = n
        return {"labels": facets, "unlabeled": none_counts, "n_tests": len(state.tests)}

    @app.get("/api/tests/{test_id}")
    def test_detail(test_id: str):
        state.reload_tests()
        t = state.tests.get(test_id)
        if not t:
            raise HTTPException(404, f"test '{test_id}' not found")
        cases = []
        for c in t.cases:
            cases.append({
                "id": c.id,
                "prompt": c.prompt,
                "system": c.system,
                "params": [{"name": p.name, "type": p.type, "min": p.min, "max": p.max,
                            "options": p.options} for p in c.params],
                "grader": {"kind": c.grader.kind, "options": c.grader.options,
                           "graders": [{"kind": g.kind, "options": g.options}
                                       for g in c.grader.graders]},
                "weight": c.weight,
                "timeout_s": c.timeout_s,
            })
        return {"summary": _spec_summary(t, cfg), "cases": cases,
                "defaults": t.defaults, "weight": t.weight,
                "yaml": t.path.read_text(encoding="utf-8")}

    @app.post("/api/tests/validate")
    def validate_test(body: ValidateBody):
        _check_yaml_size(body.yaml)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as f:
            f.write(body.yaml)
            tmp = Path(f.name)
        try:
            _, errors = load_test_file(tmp)
        finally:
            tmp.unlink(missing_ok=True)
        return {"ok": not errors, "errors": errors}

    @app.get("/api/agent-instructions")
    def agent_instructions():
        p = Path(__file__).parent / "agent_instructions.md"
        return {"text": p.read_text(encoding="utf-8")}

    @app.post("/api/tests/parse")
    def parse_test(body: ValidateBody):
        """Validate YAML AND return the normalized spec + raw doc so the
        wizard can hydrate its form fields from agent-produced YAML."""
        _check_yaml_size(body.yaml)
        try:
            doc = yaml.safe_load(body.yaml)
        except yaml.YAMLError as e:
            return {"ok": False, "errors": [f"YAML parse error: {e}"]}
        if not isinstance(doc, dict):
            return {"ok": False, "errors": ["top level must be a mapping"]}
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as f:
            f.write(body.yaml)
            tmp = Path(f.name)
        try:
            spec, errors = load_test_file(tmp)
        finally:
            tmp.unlink(missing_ok=True)
        if not spec:
            return {"ok": False, "errors": errors, "doc": doc}
        cases = []
        for c in spec.cases:
            cases.append({
                "id": c.id,
                "prompt": c.prompt,
                "system": c.system,
                "params": [{"name": p.name, "type": p.type, "min": p.min, "max": p.max,
                            "options": p.options} for p in c.params],
                "grader": {"kind": c.grader.kind, "options": c.grader.options,
                           "graders": [{"kind": g.kind, "options": g.options}
                                       for g in c.grader.graders]},
                "weight": c.weight,
                "timeout_s": c.timeout_s,
                "workspace": c.workspace_files,
            })
        return {"ok": not errors, "errors": errors, "doc": doc, "spec": {
            "id": spec.id, "name": spec.name, "description": spec.description,
            "version": spec.version, "category": spec.category, "tags": spec.tags,
            "labels": spec.labels,
            "runner": spec.runner, "defaults": spec.defaults, "weight": spec.weight,
            "cases": cases,
        }}

    def _save_yaml(dest: Path, text: str) -> list[str]:
        """Write in one step, so a crash or a full disk can't leave half a test."""
        tmp = dest.with_name(f".{dest.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, dest)
        return load_test_file(dest)[1]

    @app.post("/api/tests")
    def create_test(body: CreateTestBody):
        _check_yaml_size(body.yaml)
        try:
            doc = yaml.safe_load(body.yaml)
        except yaml.YAMLError as e:
            raise HTTPException(400, f"YAML parse error: {e}")
        if not isinstance(doc, dict) or not doc.get("id"):
            raise HTTPException(400, "test YAML must define an 'id'")
        tid = str(doc["id"])
        if not re.match(r"^[a-z0-9][a-z0-9\-_.]{0,63}$", tid):
            raise HTTPException(400, f"invalid test id '{tid}'")
        dest = cfg.user_tests_dir / f"{tid}.yaml"
        if dest.exists():
            raise HTTPException(409, f"test '{tid}' already exists at {dest}")
        errors = _save_yaml(dest, body.yaml)
        state.reload_tests()
        return {"ok": not errors, "errors": errors, "path": str(dest)}

    @app.put("/api/tests/{test_id}")
    def update_test(test_id: str, body: CreateTestBody):
        """Overwrite a user test in place. Builtins are protected — fork them
        by saving a copy with a new id via POST /api/tests."""
        state.reload_tests()
        t = state.tests.get(test_id)
        if not t:
            raise HTTPException(404, f"test '{test_id}' not found")
        if cfg.user_tests_dir not in t.path.parents and t.path.parent != cfg.user_tests_dir:
            raise HTTPException(403, "only user tests can be edited via UI")
        _check_yaml_size(body.yaml)
        try:
            doc = yaml.safe_load(body.yaml)
        except yaml.YAMLError as e:
            raise HTTPException(400, f"YAML parse error: {e}")
        if not isinstance(doc, dict) or not doc.get("id"):
            raise HTTPException(400, "test YAML must define an 'id'")
        new_id = str(doc["id"])
        if not re.match(r"^[a-z0-9][a-z0-9\-_.]{0,63}$", new_id):
            raise HTTPException(400, f"invalid test id '{new_id}'")
        # A directory test keeps its folder, where its workspace and verify
        # script are; only a single-file test is named after its id.
        renames = new_id != test_id and t.path.name != "test.yaml"
        dest = cfg.user_tests_dir / f"{new_id}.yaml" if renames else t.path
        if new_id != test_id and (new_id in state.tests or (renames and dest.exists())):
            raise HTTPException(409, f"test '{new_id}' already exists")
        errors = _save_yaml(dest, body.yaml)
        if renames:
            t.path.unlink(missing_ok=True)
        state.reload_tests()
        return {"ok": not errors, "errors": errors, "path": str(dest), "id": new_id}

    @app.delete("/api/tests/{test_id}")
    def delete_test(test_id: str):
        state.reload_tests()
        t = state.tests.get(test_id)
        if not t:
            raise HTTPException(404, "not found")
        if cfg.user_tests_dir not in t.path.parents and t.path.parent != cfg.user_tests_dir:
            raise HTTPException(403, "only user tests can be deleted via UI")
        # Moved, not erased: a directory test holds scripts someone wrote.
        what = t.path.parent if (t.path.name == "test.yaml"
                                 and t.path.parent != cfg.user_tests_dir) else t.path
        trash = cfg.home / "trash" / f"{time.strftime('%Y%m%d-%H%M%S')}-{what.name}"
        trash.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(what, trash)
        state.reload_tests()
        return {"ok": True, "moved_to": str(trash)}

    # ------------------------------------------------------------ models

    _BLOB_RE = re.compile(r"^FROM\s+\S*?/blobs/(sha256-\w+)", re.M)

    _blobs_cache: dict = {"key": None, "val": {}}

    def _model_blobs(models):
        """model name -> set of blob digests backing it (from its Modelfile
        FROM lines). Alias/variant entries share the same weight blobs —
        deleting one frees disk only when it's the last entry using them.
        Cached by the model-name set — one /api/show per model otherwise,
        which is the slowest nav fetch while ollama is benchmarking."""
        key = frozenset((m.get("name"), m.get("digest")) for m in models)
        if _blobs_cache["key"] == key:
            return _blobs_cache["val"]
        out = {}
        for m in models:
            name = m.get("name")
            if not name:
                continue
            try:
                r = httpx.post(state.cfg.ollama_url + "/api/show",
                               json={"name": name}, timeout=10)
                mf = r.json().get("modelfile", "") if r.status_code == 200 else ""
            except httpx.HTTPError:
                mf = ""
            out[name] = set(_BLOB_RE.findall(mf))
        _blobs_cache.update(key=key, val=out)
        return out

    def _shared_with(blobs):
        """model name -> sorted list of other entries sharing ≥1 blob."""
        return {
            name: sorted(o for o, d in blobs.items()
                         if o != name and d & digs)
            for name, digs in blobs.items()
        }

    def _suggest_relink(old_name, meta, models):
        """Guess which live tag an orphaned name was renamed to, by comparing
        the stored run snapshot (family/params/quant/format) against live
        model details. Ties broken by longest common name prefix. Needs ≥3
        field matches; returns (name, reason) or (None, "")."""
        keys = ("family", "parameter_size", "quantization_level", "format")
        best, best_score, best_pre, best_fields = None, 0, -1, []
        for m in models:
            d = m.get("details") or {}
            name = m.get("name") or ""
            matched = [k for k in keys if meta.get(k) and meta[k] == d.get(k)]
            pre = next((i for i in range(min(len(old_name), len(name)))
                        if old_name[i] != name[i]), min(len(old_name), len(name)))
            if (len(matched), pre) > (best_score, best_pre):
                best, best_score, best_pre, best_fields = name, len(matched), pre, matched
        if best_score >= 3:
            return best, ", ".join(f.replace("_level", "").replace("_size", "")
                                   for f in best_fields) + " match"
        return None, ""

    @app.get("/api/models")
    def list_models():
        state.reload_servers()
        servers = state.engines.server_rows()
        ollama = {"name": "ollama", "url": cfg.ollama_url, "up": True, "error": "", "loaded": []}
        try:
            models = state.ollama.list_models()
            # agentic runs load a variant of the model; show the name people know
            ollama["loaded"] = sorted({registry_name(re.sub(r"-qs\d+k:", ":", m)) for m in state.ollama.ps()})
        except Exception as e:
            ollama.update(up=False, error=str(e) or type(e).__name__)
            models = []
        # runner-internal ctx variants (see OllamaClient.agent_endpoint)
        models = [m for m in models
                  if not re.search(r"-qs\d+k:", m.get("name") or "")]
        shared = _shared_with(_model_blobs(models))
        live_norm = {registry_name(m.get("name") or "") for m in models} | {s["name"] for s in servers}
        missing = []
        have_results = {registry_name(r["model"])
                        for r in state.db.models_with_results()}
        for r in state.db.models_with_results():
            # with ollama off nobody knows which of its models are gone
            if registry_name(r["model"]) in live_norm or not ollama["up"]:
                continue
            sug, why = _suggest_relink(r["model"], state.db.latest_model_meta(r["model"]), models)
            missing.append({"name": r["model"], "n_runs": r["n_runs"],
                            "last_run": r["last_run"],
                            "suggested": sug, "suggest_reason": why})
        # one row per weight-blob set, named in registry form — same-weights
        # tags are one benchmark model; raw tags ride along as 'aliases'
        blobs = _model_blobs(models)
        groups: dict[Any, list[dict]] = {}
        for m in models:
            key = frozenset(blobs.get(m.get("name") or "", ()))
            groups.setdefault(key or ("_solo", m.get("name")), []).append(m)
        rows = []
        for members in groups.values():
            members.sort(key=lambda m: (
                registry_name(m.get("name") or "") not in have_results,
                len(m.get("name") or ""), m.get("name") or ""))
            rep = members[0]
            rows.append({
                "name": registry_name(rep.get("name") or ""),
                "aliases": [a.get("name") for a in members],
                "size_gb": round((rep.get("size") or 0) / 1e9, 1),
                "parameter_size": (rep.get("details") or {}).get("parameter_size", ""),
                "quant": (rep.get("details") or {}).get("quantization_level", ""),
                "family": (rep.get("details") or {}).get("family", ""),
                "modified_at": rep.get("modified_at", ""),
                "shared_with": shared.get(rep.get("name"), []),
                "engine": "ollama",
                "state": "ready",
                "can_start": True,
            })
        names = {r["name"] for r in rows}
        for s in servers:
            s["runnable"] = runnable(s)
            s["hidden_by"] = "ollama has a model with this name" if s["name"] in names else ""
        return {"models": rows + servers, "missing": missing, "ollama": ollama}

    @app.get("/api/now")
    def now():
        """What this machine is doing: the running case, the GPUs, what ollama holds."""
        out: dict[str, Any] = {"run": None, "gpus": gpu.cards(), "cpu_watts": gpu.cpu_watts(), "loaded": [], "ollama_version": ""}
        with contextlib.suppress(Exception):
            out["loaded"] = [{
                "name": registry_name(re.sub(r"-qs\d+k:", ":", m.get("name") or "")),
                "vram_gb": round((m.get("size_vram") or 0) / 1e9, 1),
                "size_gb": round((m.get("size") or 0) / 1e9, 1),
                "context_length": m.get("context_length"),
            } for m in state.ollama.ps_detail()]
            out["ollama_version"] = state.ollama.version()
        run = next((r for r in state.db.list_runs(50) if r["status"] == "running"), None)
        if run:
            cases = state.db.get_cases(run["id"])
            c = next((c for c in cases if c["status"] == "running"), None)
            out["run"] = {
                "id": run["id"], "model": registry_name(run["model"]), "started_at": run["started_at"],
                "n_done": run["n_done"], "n_cases": run["n_cases"],
                "case_started_at": c["started_at"] if c else None,
                # for a run that an older version started: the finished cases tell
                "done_s": sum(x["duration_ms"] or 0 for x in cases) / 1000,
                "test_id": c["test_id"] if c else None, "case_id": c["case_id"] if c else None,
                "limit_s": None,
            }
            spec = state.tests.get(c["test_id"]) if c else None
            case = next((x for x in spec.cases if x.id == c["case_id"]), None) if spec else None
            if case:
                opts = {**spec.defaults, **{k: v for k, v in json.loads(run["options_json"] or "{}").items()
                                            if v is not None}}
                out["run"]["limit_s"] = case.timeout_s or int(opts.get("timeout_s") or (
                    cfg.opencode_timeout_s if spec.runner == "opencode" else cfg.default_timeout_s))
        return out

    # ---- model notes: free remarks + the gathered human-review feed

    @app.get("/api/models/{name:path}/notes")
    def model_notes(name: str):
        return {"notes": state.db.model_notes(registry_name(name))}

    @app.post("/api/models/{name:path}/notes")
    def add_model_note(name: str, body: NoteBody):
        note = body.note.strip()
        if not note:
            raise HTTPException(400, "note required")
        nid = state.db.add_model_note(registry_name(name), note, body.run_id)
        return {"id": nid}

    @app.get("/api/models/{name:path}/profile")
    def model_profile(name: str):
        p = state.db.profile(registry_name(name))
        if not p["cases"] and not p["runs"]:
            raise HTTPException(404, f"no results for '{name}'")
        for c in p["cases"]:
            t = state.tests.get(c["test_id"])
            c["category"] = t.category if t else "?"
        return JSONResponse(p)

    # ---- registry browse + pull

    @app.get("/api/registry/search")
    def registry_search(q: str):
        """Search ollama.com for models by name — returns download counts,
        sizes, context, capabilities per match."""
        q = q.strip()
        if not q or len(q) > 200:
            raise HTTPException(400, "q required (max 200 chars)")
        try:
            r = httpx.get("https://ollama.com/search", params={"q": q}, timeout=20,
                          headers={"User-Agent": "Mozilla/5.0"})
        except httpx.HTTPError as e:
            raise HTTPException(502, f"registry unreachable: {e}")
        if r.status_code != 200:
            raise HTTPException(502, f"ollama.com answered {r.status_code}")
        out = []
        for li in re.findall(r'<li[^>]*>(.*?)</li>', r.text, re.S):
            a = re.search(r'<a href="/([^"]+)" class="group grid', li)
            if not a:
                continue
            href = a.group(1)
            name = href[len("library/"):] if href.startswith("library/") else href
            desc = re.search(r'line-clamp-2[^>]*>(.*?)</p>', li, re.S)
            dl = re.search(r'title="([\d,]+) downloads"', li)
            ntags = re.search(r'<span\s*>(\d+)\s*tags?</span>', li)
            ctx = re.search(r'title="Context window".*?<span[^>]*>\s*([^<]+?)\s*</span>', li, re.S)
            caps = re.findall(r'bg-indigo-50[^>]*>\s*([a-z]+)\s*</span>', li)
            sizes = re.findall(r'bg-\[#ddf4ff\][^>]*>\s*([a-z0-9.]+)\s*</span>', li)
            updated = re.search(r'title="Updated ([^"]+)"', li)
            dl_disp = re.search(r'downloads"[^>]*>.*?<span\s*>([^<]+?)\s*</span>', li, re.S)
            out.append({
                "name": name,
                "description": desc.group(1).strip() if desc else "",
                "downloads": dl_disp.group(1).strip() if dl_disp else (dl.group(1) if dl else ""),
                "n_tags": int(ntags.group(1)) if ntags else 0,
                "ctx": ctx.group(1) if ctx else "",
                "capabilities": caps,
                "sizes": sizes,
                "updated": updated.group(1) if updated else "",
            })
        return {"models": out}

    _TAG_LINK = r'([A-Za-z0-9][A-Za-z0-9._-]*)"'
    _TAG_META = re.compile(
        r'font-mono">\s*([0-9a-f]{8,})</span>\s*•\s*'
        r'([\d.]+\s*[GMK]B)\s*•\s*([^<]*context window)?')

    @app.get("/api/registry/tags")
    def registry_tags(name: str):
        """List available tags for a model — scraped from ollama.com (the OCI
        registry has no tag-listing endpoint)."""
        ns_name = name.strip().lower()
        if not _model_ok(ns_name) or ".." in ns_name.split("/"):
            raise HTTPException(400, "invalid model name")
        path = ns_name if "/" in ns_name else f"library/{ns_name}"
        try:
            r = httpx.get(f"https://ollama.com/{path}/tags", timeout=20,
                          follow_redirects=True,
                          headers={"User-Agent": "Mozilla/5.0"})
        except httpx.HTTPError as e:
            raise HTTPException(502, f"registry unreachable: {e}")
        if r.status_code == 404:
            raise HTTPException(404, f"'{name}' not found in the ollama registry")
        if r.status_code != 200:
            raise HTTPException(502, f"ollama.com answered {r.status_code}")
        html = r.text
        rows: dict[str, dict] = {}
        for m in re.finditer(rf'/{re.escape(path)}:{_TAG_LINK}', html, re.I):
            tag = m.group(1)
            if tag in rows or tag.lower() in ("null", "undefined", "none"):
                continue   # registry pages sometimes render :null aliases
            seg = html[m.end():m.end() + 2000]
            meta = _TAG_META.search(seg)
            rows[tag] = {
                "tag": tag,
                "digest": meta.group(1) if meta else "",
                "size": meta.group(2) if meta else "",
                "ctx": meta.group(3) if meta else "",
            }
        def _tagkey(row):
            t = row["tag"]
            if t == "latest":
                return (0, 0, "")
            sm = re.match(r"([\d.]+)([bBmM])", t)
            size = float(sm.group(1)) * (1000 if sm.group(2).lower() == "b" else 1) if sm else 0
            return (1, size, t)
        return {"name": name, "tags": sorted(rows.values(), key=_tagkey)}

    @app.post("/api/models/pull")
    def pull_model(body: PullBody):
        name = body.name.strip()
        if not _model_ok(name):
            raise HTTPException(400, "invalid model name")
        cur = state.pulls.get(name)
        if cur and cur["status"] not in ("done", "error"):
            return {"ok": True, "already_pulling": True}
        state.pulls[name] = {"status": "starting", "pct": None}
        threading.Thread(target=_pull_worker, args=(state, name), daemon=True).start()
        return {"ok": True}

    @app.get("/api/models/pulls")
    def list_pulls():
        return {"pulls": state.pulls}

    @app.delete("/api/models/pulls/{name:path}")
    def dismiss_pull(name: str):
        if not _model_ok(name):
            raise HTTPException(400, "invalid model name")
        st = state.pulls.get(name)
        if not st:
            raise HTTPException(404, f"no pull '{name}'")
        if st.get("status") not in ("done", "error"):
            raise HTTPException(409, "pull still in progress")
        del state.pulls[name]
        return {"ok": True}

    def _removal_plan(name: str) -> removal.Plan:
        if not _model_ok(name):
            raise HTTPException(400, "invalid model name")
        state.reload_servers()
        try:
            p = removal.plan(state.engines, state.db, name)
        except KeyError:
            raise HTTPException(404, f"no model and no results named '{name}'")
        except removal.CannotRemove as e:
            raise HTTPException(502, str(e))
        if state.judge.get("running") and state.judge.get("model") in {p.name, *p.tags}:
            p.busy = "it is judging answers right now; stop that first"
        return p

    @app.get("/api/models/{name:path}/export")
    def export_results(name: str):
        """All results of one model as a zip: report.md, answers.md, results.csv, results.json."""
        if not _model_ok(name):
            raise HTTPException(400, "invalid model name")
        want = registry_name(name)
        names = sorted(n for n in state.db.names_kept() if registry_name(n) == want)
        if not names:
            raise HTTPException(404, f"no results for '{name}'")
        state.reload_tests()
        file, data = export_model(state.db, state.tests, want, names)
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{file}"'})

    @app.get("/api/models/{name:path}/removal")
    def removal_preview(name: str):
        """What DELETE /api/models/<name> would remove. Changes nothing."""
        return _removal_plan(name).as_dict()

    @app.delete("/api/models/{name:path}")
    def delete_model(name: str, export: bool = True, files: bool = True):
        """Delete a model for good: all its ollama tags or its [[servers]]
        entry with the model files, and all its results. The results are saved
        to <home>/exports first unless export=false; files=false keeps the
        files of a server's model."""
        p = _removal_plan(name)
        if p.busy:
            raise HTTPException(409, f"cannot delete {p.name}: {p.busy}")
        saved = None
        if export and p.stored_as:
            state.reload_tests()
            try:
                saved = save_export(cfg.home / "exports",
                                    *export_model(state.db, state.tests, p.name, p.stored_as))
            except OSError as e:
                raise HTTPException(500, f"nothing deleted, the export failed: {e}")
        try:
            left = removal.remove(state.engines, state.db, p, files)
        except (removal.CannotRemove, EngineError, httpx.HTTPError) as e:
            raise HTTPException(502, f"{p.name} was not deleted completely, its results are kept: {e}")
        cfg.servers = [c.spec for c in state.engines.servers.values()]
        for t in {p.name, *p.tags}:
            state.pulls.pop(t, None)
        return {"ok": True, **p.as_dict(), "export": str(saved) if saved else None, "not_deleted": left}

    @app.post("/api/models/relink")
    def relink_model(body: RelinkBody):
        """A model was renamed in ollama: point the old name's results at the
        new tag so the history follows the weights."""
        old, new = body.old.strip(), body.new.strip()
        if not old or not new:
            raise HTTPException(400, "old and new required")
        if not (_model_ok(old) and _model_ok(new)):
            raise HTTPException(400, "invalid model name")
        if old == new:
            raise HTTPException(400, "old and new are the same")
        try:
            live = {m.get("name") for m in state.ollama.list_models()}
        except Exception as e:
            if not state.engines.server(new):
                raise HTTPException(502, f"ollama unreachable: {e}")
            live = set()
        if new not in live | {registry_name(t) for t in live} | set(state.engines.servers):
            raise HTTPException(400, f"'{new}' is neither a model in ollama nor a configured "
                                     "server — relink onto an existing name")
        n = state.db.relink_model(old, new)
        if not n:
            raise HTTPException(404, f"no results under '{old}'")
        return {"ok": True, "moved_runs": n}

    # ------------------------------------------------------------ runs

    @app.post("/api/launch")
    def launch(body: LaunchBody):
        state.reload_tests()
        if not body.tests or not body.models:
            raise HTTPException(400, "select at least one test and one model")
        if len(body.tests) > 200 or len(body.models) > 100:
            raise HTTPException(413, "too many tests/models in one launch")
        bad = [m for m in body.models if not _model_ok(m)]
        if bad:
            raise HTTPException(400, f"invalid model names: {bad}")
        if "seed" in body.options:
            try:
                int(body.options["seed"])
            except (TypeError, ValueError):
                raise HTTPException(400, "options.seed must be an integer")
        missing = [t for t in body.tests if t not in state.tests]
        if missing:
            raise HTTPException(404, f"unknown tests: {missing}")
        cases_opt = body.options.get("cases")
        if cases_opt is not None and (
            not isinstance(cases_opt, dict)
            or not all(isinstance(v, list) and all(isinstance(c, str) for c in v)
                       for v in cases_opt.values())
        ):
            raise HTTPException(400, "options.cases must be {test_id: [case_id, ...]}")
        run_ids = []
        for model in body.models:
            try:
                rid = state.runner.launch(
                    RunJob(test_ids=body.tests, model=model, options=body.options)
                )
            except ValueError as e:
                raise HTTPException(400, str(e))
            run_ids.append(rid)
        return {"run_ids": run_ids}

    @app.get("/api/runs")
    def list_runs(limit: int = 100, offset: int = 0):
        runs = state.db.list_runs(max(1, min(limit, 5000)), max(0, offset))
        for r in runs:
            r["model"] = registry_name(r["model"])
        return {"runs": runs}

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str):
        run = state.db.get_run(run_id)
        if not run:
            raise HTTPException(404, "run not found")
        run["model"] = registry_name(run["model"])
        return {"run": run, "cases": state.db.get_cases(run_id),
                "active": state.runner.active(run_id)}

    @app.get("/api/pacer")
    def pacer():
        return {"pacer": state.db.pacer()}

    @app.post("/api/runs/{run_id}/abort")
    def abort_run(run_id: str):
        run = state.db.get_run(run_id)
        if state.runner.abort(run_id):
            return {"ok": True}
        if not run:
            raise HTTPException(404, "run not found")
        # not owned by this process — a 'running' row that doesn't hold the
        # run lock is a zombie left by a dead process (SIGKILL, crash): reap
        # it. Queued rows are left alone — a queued run parked in another
        # process is indistinguishable from a zombie.
        if run["status"] == "running":
            try:
                holder = json.loads((state.cfg.home / "run.lock").read_text())
            except Exception:
                holder = {}
            if holder.get("run_id") != run_id:
                state.db.set_run_status(run_id, "aborted", finished=True)
                state.db.abort_open_cases(run_id)
                return {"ok": True, "zombie": True}
        if run["status"] in ("running", "queued"):
            raise HTTPException(409, "this run belongs to `qsieve run` in a terminal: press Ctrl+C there")
        return {"ok": False}

    # ------------------------------------------------------------ review

    @app.get("/api/review")
    def review_queue():
        items = state.db.review_queue()
        # attach rubric/reference from the current test spec if present
        state.reload_tests()
        for it in items:
            rubric, reference, _ = grading_context(state.tests, it)
            detail = json.loads(it.get("grader_detail_json") or "{}")
            # the test as it is now, like the judge; the stored copy may be an old one
            detail["rubric"] = rubric or detail.get("rubric", "")
            detail["reference"] = reference or detail.get("reference", "")
            it["grader_detail_json"] = json.dumps(detail)
        return {"items": items}

    @app.get("/api/review/count")
    def review_count():
        return {"n": state.db.review_count()}

    @app.post("/api/review")
    def submit_review(body: ReviewBody):
        if not math.isfinite(body.score):
            raise HTTPException(400, "score must be a number from 0 to 100")
        if not state.db.get_case(body.result_id):
            raise HTTPException(404, "case result not found")
        state.db.set_human_score(body.result_id, body.score, body.note)
        return {"ok": True}

    # ---- LLM-as-judge: a strong model resolves needs_review cases

    def _judge_worker(job: dict, cases: list[dict], abort_ev: threading.Event) -> None:
        lock = RunLock(state.cfg.home / "run.lock")
        tag = state.engines.resolve(job["model"], set())[1]
        # judging is GPU work — queue behind / hold the same lock as runs
        got = lock.acquire_blocking({"via": "judge", "model": job["model"]},
                                    abort=abort_ev)
        try:
            if not got:
                job["aborted"] = True
                return
            state.engines.acquire(tag, abort_ev.is_set)
            for it in cases:
                if abort_ev.is_set():
                    job["aborted"] = True
                    break
                rubric, reference, tname = grading_context(state.tests, it)
                v = judge_case(state.engines.client(tag), tag, it,
                               rubric=rubric, reference=reference,
                               test_name=tname, abort=abort_ev.is_set)
                if abort_ev.is_set():
                    job["aborted"] = True
                    break
                job["done"] += 1
                if v.error or v.score is None:
                    job["errors"].append(
                        {"id": it["id"], "error": v.error or "no score"})
                else:
                    note = f"[judge {job['model']}] {v.rationale}"
                    state.db.set_human_score(it["id"], v.score, note)
                    job["judged"] += 1
                state.bus.publish({"type": "judge_progress", **{
                    "done": job["done"], "total": job["total"]}})
        except EngineError as e:
            job["aborted"] = str(e) == "aborted"
            if not job["aborted"]:
                job["errors"].append({"id": None, "error": str(e)})
        finally:
            if got:                               # leave the GPU as we found it
                with contextlib.suppress(EngineError):
                    state.engines.release(tag)
            lock.release()
            job["running"] = False
            state.judge_abort = None
            state.bus.publish({"type": "judge_done",
                               "judged": job["judged"], "total": job["total"],
                               "aborted": bool(job.get("aborted"))})

    @app.post("/api/review/judge")
    def start_judge(body: JudgeBody):
        if state.judge.get("running"):
            raise HTTPException(409, "a judge job is already running")
        if not _model_ok(body.model):
            raise HTTPException(400, "invalid model name")
        if body.result_ids and len(body.result_ids) > 2000:
            raise HTTPException(413, "too many result_ids")
        state.reload_tests()
        if body.result_ids:
            cases = [c for rid in body.result_ids
                     if (c := state.db.get_case(rid))]
        elif body.run_id:
            cases = [c for c in state.db.get_cases(body.run_id)
                     if c["status"] == "needs_review"]
        else:
            cases = state.db.review_queue()
        if body.for_model:
            def _case_model(c):
                return (c.get("model")
                        or (state.db.get_run(c["run_id"]) or {}).get("model"))
            cases = [c for c in cases if _case_model(c) == body.for_model]
        if not cases:
            return {"ok": True, "job": {"running": False, "total": 0}}
        state.judge_abort = threading.Event()
        state.judge = {"running": True, "model": body.model,
                       "for_model": body.for_model,
                       "total": len(cases), "done": 0, "judged": 0,
                       "errors": []}
        th = threading.Thread(target=_judge_worker,
                              args=(state.judge, cases, state.judge_abort),
                              daemon=True)
        th.start()
        return {"ok": True, "job": {k: v for k, v in state.judge.items()
                                    if k != "errors"}}

    @app.get("/api/review/judge")
    def judge_status():
        return {"job": state.judge}

    @app.post("/api/review/judge/abort")
    def abort_judge():
        """Stop a running judge job — while it waits on the GPU lock, between
        cases, or mid-generation. Scores already written stay written."""
        ev = state.judge_abort
        if ev is None or not state.judge.get("running"):
            raise HTTPException(409, "no judge job is running")
        ev.set()
        return {"ok": True}

    # ------------------------------------------------------------ leaderboard

    @app.get("/api/cell")
    def cell_cases(model: str, test: str):
        """Latest result per case for one leaderboard cell — the same merge
        the cell score uses, so the popup shows every case, not one run's."""
        return {"cases": state.db.cell_cases(registry_name(model), test)}

    @app.get("/api/leaderboard")
    def leaderboard(labels: str | None = None, q: str | None = None):
        state.reload_tests()
        sel = parse_label_selector(labels)
        qterms = [s.strip().lower() for s in (q or "").split(",") if s.strip()]

        def test_visible(tid: str) -> bool:
            t = state.tests.get(tid)
            if t is None:  # test was deleted since the run
                return not sel and not qterms
            if not matches_labels(t.labels, sel):
                return False
            if qterms:
                hay = f"{t.id} {t.name} {t.category}".lower()
                return any(term in hay for term in qterms)
            return True

        rows = state.db.leaderboard(case_weights(state.tests))
        categories = {tid: t.category for tid, t in state.tests.items()}
        ncounts = state.db.note_counts()
        models: dict[str, dict] = {}
        for r in rows:
            m = models.setdefault(r["model"], {
                "model": r["model"],
                "meta": json.loads(r.get("model_meta_json") or "{}"),
                "n_notes": ncounts.get(r["model"], 0),
                "tests": {},
                "_tps": [], "_ttft": [], "_timeouts": 0, "_cases": 0,
            })
            if not test_visible(r["test_id"]):
                continue
            m["tests"][r["test_id"]] = {
                "score": round(r["score"], 2) if r["score"] is not None else None,
                "pending": r["pending"],
                "n_human": r["n_human"],
                "n_failed": r["n_failed"],
                "n": r["n"],
                "category": categories.get(r["test_id"], "?"),
                "weight": state.tests[r["test_id"]].weight if r["test_id"] in state.tests else 1.0,
                "time_ms": r.get("time_ms"),
                "run_id": r["run_id"],
                "run_at": r["run_at"],
            }
            if r.get("avg_tps") is not None and r.get("n"):
                m["_tps"].append(r["avg_tps"])
            if r.get("avg_ttft") is not None and r.get("n"):
                m["_ttft"].append(r["avg_ttft"])
            m["_timeouts"] += r.get("n_failed") or 0
            m["_cases"] += r.get("n") or 0
        for m in models.values():
            m["perf"] = {
                "avg_tps": round(sum(m["_tps"]) / len(m["_tps"]), 1) if m["_tps"] else None,
                "avg_ttft_s": round(sum(m["_ttft"]) / len(m["_ttft"]) / 1000, 1) if m["_ttft"] else None,
                "timeouts": m["_timeouts"],
                "cases": m["_cases"],
            }
            for k in ("_tps", "_ttft", "_timeouts", "_cases"):
                del m[k]
        # plain data already: FastAPI's encoder would walk every cell again
        return JSONResponse({"models": list(models.values())})

    # ------------------------------------------------------------ SSE

    @app.get("/api/events")
    async def events():
        inbox = _Inbox(asyncio.get_running_loop())
        state.bus.subscribe(inbox)

        async def gen():
            try:
                yield "retry: 2000\n\n"
                while True:
                    try:
                        batch = await asyncio.wait_for(inbox.take(), timeout=20)
                    except asyncio.TimeoutError:
                        yield ": still here\n\n"
                        continue
                    for ev in batch:
                        if ev is EventBus.SHUTDOWN:
                            return
                        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    await asyncio.sleep(0.05)     # let tokens gather: 20 frames/s is plenty
            finally:
                state.bus.unsubscribe(inbox)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})

    # ------------------------------------------------------------ static UI

    @app.get("/", include_in_schema=False)
    def index():
        return page("index.html")

    app.mount("/", Assets(), name="web")
    return app


def claim(db_path: Path):
    """One daemon per database. A second one would take the first one's queued
    runs for leftovers of a crash and mark them aborted. Returns the open lock
    (keep it; the kernel frees it when the process dies) or None if taken."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(db_path.with_name("daemon.lock"), "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


def serve(port: int | None = None, host: str = "127.0.0.1") -> None:
    import socket

    import uvicorn

    cfg = get_config()
    port = port or cfg.port
    with socket.socket() as probe:
        probe.settimeout(0.5)
        if probe.connect_ex((host, port)) == 0:
            raise SystemExit(f"Port {port} is already in use. Is QuantSieve running? "
                             f"Open http://{host}:{port} or pick another: qsieve serve -p 8398")
    lock = claim(cfg.db_path)
    if lock is None:
        raise SystemExit(f"Another QuantSieve daemon is already using {cfg.db_path}.")
    app = create_app(cfg)
    app.state.db.drop_archive()
    tok = ensure_token(cfg.conf_dir)
    print(f"QuantSieve → http://{host}:{port}", flush=True)
    print(f"login → http://{host}:{port}/?token={tok}", flush=True)

    # open SSE connections hold the shutdown otherwise → zombie daemon;
    # closing the bus lets their tasks end before the graceful timeout
    class _Server(uvicorn.Server):
        async def shutdown(self, sockets=None) -> None:
            await asyncio.to_thread(app.state.runner.shutdown)
            app.state.bus.close()
            await super().shutdown(sockets)

    _Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                           timeout_graceful_shutdown=3)).run()
    lock.close()
