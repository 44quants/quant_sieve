"""Run orchestrator: executes {tests x model} jobs, emits events, persists results.

Runs execute in background threads (web mode) or synchronously (CLI mode) —
same code path. Concurrency is limited to max_concurrent_runs (VRAM safety).
"""

from __future__ import annotations

import json
import queue
import random
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import Config
from ..db import DB
from ..spec import TestSpec, render_prompt, sample_params
from .graders import GradeContext, grade
from .ollama import ChatResult, OllamaClient, hardware_string
from .opencode_runner import materialize_workspace, run_agentic_case
from .runlock import RunLock


class EventBus:
    """Tiny pub/sub for run progress events (SSE + CLI consumers)."""

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass


@dataclass
class RunJob:
    test_ids: list[str]
    model: str
    options: dict[str, Any]


class Runner:
    def __init__(self, cfg: Config, db: DB, tests: dict[str, TestSpec], bus: EventBus):
        self.cfg = cfg
        self.db = db
        self.tests = tests
        self.bus = bus
        self.client = OllamaClient(cfg.ollama_url, cfg.default_timeout_s)
        self._abort: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._sema = threading.Semaphore(cfg.max_concurrent_runs)

    # ---------------------------------------------------------- launch

    def launch(self, job: RunJob) -> str:
        specs = [self.tests[t] for t in job.test_ids if t in self.tests]
        n_cases = sum(len(t.cases) for t in specs)
        seed = int(job.options.get("seed", 42))
        try:
            meta = self.client.show(job.model)
        except Exception:
            meta = {"name": job.model, "error": "ollama /api/show failed"}
        run_id = self.db.create_run(
            model=job.model,
            test_ids=[t.id for t in specs],
            n_cases=n_cases,
            seed=seed,
            options=job.options,
            model_meta=meta,
            hardware=hardware_string(),
        )
        for t in specs:
            for c in t.cases:
                self.db.add_case(run_id, t.id, c.id)

        # run threads queue on the cross-process lock — only one run holds
        # the GPU at a time, no matter how many launches happen
        lock = RunLock(self.cfg.home / "run.lock")
        self._abort[run_id] = threading.Event()
        th = threading.Thread(target=self._run_thread, args=(run_id, specs, job, lock), daemon=True)
        self._threads[run_id] = th
        th.start()
        return run_id

    def abort(self, run_id: str) -> bool:
        flag = self._abort.get(run_id)
        if flag:
            flag.set()
            return True
        return False

    def active(self, run_id: str) -> bool:
        th = self._threads.get(run_id)
        return bool(th and th.is_alive())

    # ---------------------------------------------------------- execution

    def _run_thread(self, run_id: str, specs: list[TestSpec], job: RunJob,
                    lock: RunLock | None = None) -> None:
        abort_flag = self._abort[run_id]
        try:
            with self._sema:
                if lock and not lock.acquire_blocking(
                        {"run_id": run_id, "model": job.model,
                         "test_ids": job.test_ids, "via": "server"},
                        abort=abort_flag):
                    self.db.set_run_status(run_id, "aborted", finished=True)
                    self.bus.publish({"type": "run_done", "run_id": run_id,
                                      "status": "aborted"})
                    return
                self.execute(run_id, specs, job, abort_flag=abort_flag, lock=lock)
        finally:
            self._abort.pop(run_id, None)
            self._threads.pop(run_id, None)

    def execute(
        self,
        run_id: str,
        specs: list[TestSpec],
        job: RunJob,
        abort_flag: threading.Event | None = None,
        lock: RunLock | None = None,
    ) -> None:
        """Synchronous execution — used by the thread and directly by the CLI.
        Releases `lock` (cross-process VRAM lock) when done, and marks the
        run failed if the body crashes."""
        try:
            self._run_body(run_id, specs, job, abort_flag)
        except Exception:
            self.db.set_run_status(run_id, "failed", finished=True)
            self.bus.publish({"type": "run_done", "run_id": run_id, "status": "failed"})
            raise
        finally:
            if lock:
                lock.release()

    def _run_body(
        self,
        run_id: str,
        specs: list[TestSpec],
        job: RunJob,
        abort_flag: threading.Event | None = None,
    ) -> None:
        self.db.set_run_status(run_id, "running", started=True)
        self.bus.publish({"type": "run_start", "run_id": run_id, "model": job.model})
        self._ensure_exclusive(job.model)
        aborted = False

        for spec in specs:
            opts = self._merge_options(spec, job.options)
            for i, case in enumerate(spec.cases):
                if abort_flag and abort_flag.is_set():
                    aborted = True
                    break
                rng = random.Random(f"{job.options.get('seed', 42)}:{spec.id}:{case.id}")
                params = sample_params(case.params, rng)
                prompt = render_prompt(case.prompt, params)
                self.bus.publish(
                    {"type": "case_start", "run_id": run_id, "test_id": spec.id,
                     "case_id": case.id, "index": i, "total": len(spec.cases)}
                )
                self.db.update_case(run_id, spec.id, case.id, status="running",
                                    prompt_rendered=prompt, params_json=params)

                def _abort() -> bool:
                    return bool(abort_flag and abort_flag.is_set())

                def _delta(d: str) -> None:
                    self.bus.publish({"type": "delta", "run_id": run_id,
                                      "test_id": spec.id, "case_id": case.id, "delta": d})

                if spec.runner == "opencode":
                    chat, transcript, workdir = self._run_opencode(
                        spec, case, prompt, job.model, opts, _delta, _abort
                    )
                else:
                    messages = []
                    if case.system:
                        messages.append({"role": "system", "content": render_prompt(case.system, params)})
                    messages.append({"role": "user", "content": prompt})
                    chat = self.client.chat(
                        model=job.model,
                        messages=messages,
                        options=self._ollama_options(opts),
                        keep_alive=str(opts.get("keep_alive", "10m")),
                        timeout_s=case.timeout_s or int(opts.get("timeout_s", self.cfg.default_timeout_s)),
                        on_delta=_delta,
                        abort=_abort,
                    )
                    transcript = None
                    workdir = None

                fields: dict[str, Any] = {
                    "response": chat.text,
                    "ttft_ms": chat.ttft_ms,
                    "duration_ms": chat.duration_ms,
                    "tps": chat.tps,
                    "prompt_tokens": chat.prompt_tokens,
                    "eval_tokens": chat.eval_tokens,
                }
                if transcript:
                    fields["transcript_json"] = transcript

                if chat.error == "aborted" or _abort():
                    fields["status"] = "error"
                    fields["error"] = "aborted"
                    aborted = True
                elif chat.timed_out:
                    fields["status"] = "timeout"
                    fields["error"] = chat.error
                elif chat.error:
                    fields["status"] = "error"
                    fields["error"] = chat.error
                else:
                    ctx = GradeContext(
                        workspace=workdir,
                        test_dir=spec.base_dir,
                        params=params,
                        timeout_s=self.cfg.default_timeout_s,
                    )
                    try:
                        res = grade(case.grader, chat.text, ctx)
                        if res.needs_review:
                            fields["status"] = "needs_review"
                        else:
                            fields["status"] = "scored"
                        if res.score is not None:
                            fields["score_auto"] = round(res.score * 100, 2)
                        fields["grader_detail_json"] = res.detail
                    finally:
                        if workdir:
                            shutil.rmtree(workdir, ignore_errors=True)

                self.db.update_case(run_id, spec.id, case.id, **fields)
                self.db.bump_done(run_id)
                self.bus.publish(
                    {"type": "case_done", "run_id": run_id, "test_id": spec.id,
                     "case_id": case.id, "status": fields["status"],
                     "score": fields.get("score_auto"), "index": i,
                     "total": len(spec.cases)}
                )
            if aborted:
                break

        self.db.set_run_status(run_id, "aborted" if aborted else "completed", finished=True)
        # free VRAM — unless the next queued run wants this same model warm
        if self.db.next_queued_model(run_id) != job.model:
            self.client.unload(job.model)
        self.bus.publish({"type": "run_done", "run_id": run_id,
                          "status": "aborted" if aborted else "completed"})

    # ---------------------------------------------------------- helpers

    def _ensure_exclusive(self, model: str) -> None:
        """Evict every resident model except `model` — a benchmark run owns the
        GPUs alone (VRAM headroom + honest timings). Best-effort, never fails a run."""
        try:
            for m in self.client.ps():
                if m and m != model:
                    self.client.unload(m)
        except Exception:
            pass

    def _run_opencode(self, spec, case, prompt, model, opts, _delta, _abort):
        try:
            workdir = materialize_workspace(spec.workspace_dir, case.workspace_files)
        except ValueError as e:
            chat = ChatResult()
            chat.error = str(e)
            return chat, None, None
        res = run_agentic_case(
            model=model,
            prompt=prompt,
            workdir=workdir,
            ollama_url=self.cfg.ollama_url,
            timeout_s=case.timeout_s or self.cfg.opencode_timeout_s,
            on_delta=_delta,
            abort=_abort,
        )
        return res.chat, res.transcript, res.workspace

    def _merge_options(self, spec: TestSpec, run_opts: dict[str, Any]) -> dict[str, Any]:
        merged = dict(spec.defaults)
        for k, v in run_opts.items():
            if v is not None:
                merged[k] = v
        return merged

    @staticmethod
    def _ollama_options(opts: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key in ("temperature", "seed", "num_ctx", "top_p", "top_k",
                    "repeat_penalty", "num_predict", "stop"):
            if key in opts and opts[key] is not None:
                out[key] = opts[key]
        return out


def load_tests_for(config: Config) -> tuple[dict[str, TestSpec], list[str]]:
    from ..spec import load_all

    return load_all(config.test_dirs())
