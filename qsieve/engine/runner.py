# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run orchestrator: executes {tests x model} jobs, emits events, persists results.

Runs execute in background threads (web mode) or synchronously (CLI mode) —
same code path. Concurrency is limited to max_concurrent_runs (VRAM safety).
"""

from __future__ import annotations

import queue
import random
import re
import shutil
import threading
import time
from dataclasses import dataclass, replace
from typing import Any

from ..config import Config
from ..db import DB
from ..spec import TestSpec, render_prompt, sample_params
from . import sandbox
from .engines import Engines
from .gpu import Telemetry
from .graders import GradeContext, grade
from .ollama import hardware_string
from .opencode_runner import materialize_workspace, run_agentic_case, time_note
from .runlock import RunLock
from .stream import ChatResult, EngineError


class EventBus:
    """Tiny pub/sub for run progress events (SSE + CLI consumers)."""

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self, q: Any = None) -> Any:
        """A queue of events. Pass your own (anything with put_nowait) to be
        called from the publishing thread instead."""
        q = queue.Queue(maxsize=2000) if q is None else q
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

    SHUTDOWN: dict = {"type": "__shutdown__"}

    def close(self) -> None:
        """Wake SSE subscribers so their request tasks end on shutdown."""
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(self.SHUTDOWN)
            except queue.Full:
                pass


def _norm_text(t: str | None) -> str:
    """Whitespace-insensitive compare for verdict carry — content must match."""
    return " ".join((t or "").split())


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
        self.engines = Engines(cfg)
        self._abort: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._sema = threading.Semaphore(cfg.max_concurrent_runs)
        self._thinkers: dict[str, bool] = {}
        self._maxctx: dict[str, int] = {}

    def _is_thinker(self, model: str) -> bool:
        """Does the model produce chain-of-thought? Cached per tag — one
        /api/show lookup each. On any failure assume not."""
        if model not in self._thinkers:
            try:
                info = self.engines.ollama.show(model)
                think = info.get("thinking") or {}
                caps = info.get("capabilities") or []
                self._thinkers[model] = bool(
                    think.get("default")
                    or True in (think.get("values") or [])
                    or "thinking" in caps)
            except Exception:
                self._thinkers[model] = False
        return self._thinkers[model]

    # ---------------------------------------------------------- launch

    def _model_ctx(self, model: str) -> int:
        """Model's max context_length — ollama clamps num_ctx to it, so a
        request past the max doesn't respawn the runner. 0 when unknown."""
        if model not in self._maxctx:
            try:
                self._maxctx[model] = int(
                    self.engines.ollama.show(model).get("context_length") or 0)
            except Exception:
                self._maxctx[model] = 0
        return self._maxctx[model]

    def order_by_ctx(self, specs: list[TestSpec], model: str,
                     options: dict[str, Any]) -> list[TestSpec]:
        """Cluster specs by the ctx ollama will actually run them at — ollama
        respawns the runner whenever a request's num_ctx differs from the
        loaded one ("runner options changed"), so an interleaved test order
        turns into a ~40s reload at every ctx switch. Stable sort: launch
        order is kept within a tier, agentic tests run last as one block
        (they hit the -qs ctx variant, not this runner). An inference server
        has one fixed window, so there only the agentic block moves."""
        if self.engines.server(model):
            return sorted(specs, key=lambda s: s.runner == "opencode")
        max_ctx = self._model_ctx(model)

        def eff(s: TestSpec) -> int:
            ctx = int(self._ollama_options(
                self._merge_options(s, options), model).get("num_ctx") or 0)
            return min(ctx, max_ctx) if max_ctx else ctx

        return sorted(specs, key=lambda s: (s.runner == "opencode", eff(s)))

    @staticmethod
    def filter_cases(specs: list[TestSpec], only: dict | None) -> list[TestSpec]:
        """options.cases = {test_id: [case_id, ...]} — run only those cases.
        Unknown test/case ids are rejected, not silently ignored."""
        if not only:
            return specs
        stray = sorted(set(only) - {s.id for s in specs})
        if stray:
            raise ValueError(f"cases filter names tests not in this launch: {stray}")
        out = []
        for s in specs:
            wanted = only.get(s.id)
            if wanted is None:
                out.append(s)
                continue
            keep = [c for c in s.cases if c.id in set(wanted)]
            missing = sorted(set(wanted) - {c.id for c in keep})
            if missing:
                raise ValueError(f"unknown cases for {s.id}: {missing}")
            out.append(replace(s, cases=keep))
        return out

    def prepare(self, job: RunJob) -> tuple[str, list[TestSpec], RunJob]:
        """Write the run and its open cases down as queued. -> (run id, tests
        in the order they will run, the job with the tag that will run)"""
        specs = self.filter_cases(
            [self.tests[t] for t in job.test_ids if t in self.tests],
            job.options.get("cases"))
        n_cases = sum(len(t.cases) for t in specs)
        seed = int(job.options.get("seed", 42))
        # same-weight tags are one model — results group under the registry
        # name; the concrete tag drives inference and is kept for provenance
        canon, run_tag = self.engines.resolve(
            job.model, {m["model"] for m in self.db.models_with_results()})
        try:
            meta = self.engines.client(run_tag).show(run_tag)
        except Exception:
            meta = {"name": run_tag, "error": "the engine does not know this model"}
        options = dict(job.options)
        if run_tag != canon:
            options["launched_tag"] = run_tag
        job = RunJob(test_ids=job.test_ids, model=run_tag, options=options)
        specs = self.order_by_ctx(specs, run_tag, options)
        run_id = self.db.create_run(
            model=canon,
            test_ids=[t.id for t in specs],
            n_cases=n_cases,
            seed=seed,
            options=options,
            model_meta=meta,
            hardware=hardware_string(),
        )
        for t in specs:
            for c in t.cases:
                self.db.add_case(run_id, t.id, c.id)

        return run_id, specs, job

    def launch(self, job: RunJob) -> str:
        run_id, specs, job = self.prepare(job)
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
        if not flag:
            return False
        flag.set()
        # A queued run would only notice once the runs ahead of it are done.
        if self.db.abort_queued(run_id):
            self.bus.publish({"type": "run_done", "run_id": run_id, "status": "aborted"})
        return True

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop every run of this process and wait for them to write that down."""
        threads = list(self._threads.values())
        for run_id in list(self._abort):
            self.abort(run_id)
        deadline = time.monotonic() + timeout
        for th in threads:
            th.join(max(0.0, deadline - time.monotonic()))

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
                    return      # abort() has already written the status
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
        telemetry = Telemetry()
        try:
            self._run_body(run_id, specs, job, abort_flag, telemetry)
        except EngineError as e:        # the model never got ready: say why
            status = "aborted" if str(e) == "aborted" else "failed"
            self.db.update_run(run_id, error=None if status == "aborted" else str(e))
            self.db.set_run_status(run_id, status, finished=True)
            self.db.abort_open_cases(run_id)
            self.bus.publish({"type": "run_done", "run_id": run_id, "status": status})
        except KeyboardInterrupt:
            self.db.set_run_status(run_id, "aborted", finished=True)
            self.db.abort_open_cases(run_id)
            self.bus.publish({"type": "run_done", "run_id": run_id, "status": "aborted"})
            raise
        except Exception as e:
            self.db.update_run(run_id, error=f"{type(e).__name__}: {e}"[:500])
            self.db.set_run_status(run_id, "failed", finished=True)
            self.db.abort_open_cases(run_id)
            self.bus.publish({"type": "run_done", "run_id": run_id, "status": "failed"})
            raise
        finally:
            # also on KeyboardInterrupt/crash, so nothing leaks
            try:
                if used := telemetry.stop():
                    self.db.update_run(run_id, telemetry_json=used)
                self.engines.client(job.model).release_agent()
                # free VRAM — unless the next queued run wants this model warm
                self.engines.release(job.model, self.db.next_queued_model(run_id))
            except EngineError as e:
                self.db.update_run(run_id, error=str(e))
            finally:
                if lock:
                    lock.release()

    def _run_body(
        self,
        run_id: str,
        specs: list[TestSpec],
        job: RunJob,
        abort_flag: threading.Event | None = None,
        telemetry: Telemetry | None = None,
    ) -> None:
        if not self.db.start_run(run_id):
            return              # aborted while it was queued
        self.bus.publish({"type": "run_start", "run_id": run_id, "model": job.model})
        telemetry = telemetry or Telemetry()
        telemetry.baseline()
        # Other models leave the GPUs, and a server that is off gets started
        notes = self.engines.acquire(job.model, lambda: bool(abort_flag and abort_flag.is_set()),
                                     on_free=telemetry.baseline)
        client = self.engines.client(job.model)
        if self.engines.server(job.model) or notes:
            # a server only knows its version, window and size once it is up
            try:
                self.db.update_run(run_id, model_meta_json={**client.show(job.model), "notes": notes})
            except Exception:
                pass
        telemetry.start()
        # safety net for callers that build specs without order_by_ctx
        specs = self.order_by_ctx(specs, job.model, job.options)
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
                if spec.runner == "opencode":
                    prompt += time_note(self._agent_seconds(case, opts))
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

                def _ask():
                    if spec.runner == "opencode":
                        return self._run_opencode(spec, case, prompt, job.model, opts, _delta, _abort)
                    messages = []
                    if case.system:
                        messages.append({"role": "system", "content": render_prompt(case.system, params)})
                    messages.append({"role": "user", "content": prompt})
                    return client.chat(
                        model=job.model,
                        messages=messages,
                        options=self._ollama_options(opts, job.model),
                        keep_alive=str(opts.get("keep_alive", "10m")),
                        timeout_s=case.timeout_s or int(opts.get("timeout_s", self.cfg.default_timeout_s)),
                        on_delta=_delta,
                        abort=_abort,
                    ), None, None

                chat, transcript, workdir = _ask()
                if not _abort() and self.engines.gone(job.model):
                    # The server went away, which says nothing about the
                    # model's skill: start it again and repeat this case. Gone
                    # once more, the run fails instead of collecting zeros.
                    if workdir:
                        shutil.rmtree(workdir, ignore_errors=True)
                    self.engines.acquire(job.model, _abort)
                    self.db.update_case(run_id, spec.id, case.id, status="running")   # its clock starts again
                    chat, transcript, workdir = _ask()
                    if not _abort() and self.engines.gone(job.model):
                        if workdir:
                            shutil.rmtree(workdir, ignore_errors=True)
                        raise EngineError(f"{job.model} went away twice at {spec.id}/{case.id}: "
                                          f"{chat.error or 'no answer'}")

                fields: dict[str, Any] = {
                    "response": chat.text,
                    "ttft_ms": chat.ttft_ms,
                    "duration_ms": chat.duration_ms,
                    "load_ms": chat.load_ms,
                    "tps": chat.tps,
                    "prompt_tps": chat.prompt_tps,
                    "prompt_tokens": chat.prompt_tokens,
                    "eval_tokens": chat.eval_tokens,
                    "done_reason": chat.done_reason,
                }
                if chat.thinking:
                    fields["thinking"] = chat.thinking
                if transcript:
                    fields["transcript_json"] = transcript

                try:
                    if chat.error == "aborted" or _abort():
                        fields["status"] = "error"
                        fields["error"] = "aborted"
                        aborted = True
                    elif chat.timed_out:
                        fields["status"] = "timeout"
                        fields["error"] = chat.error
                        # Inspect unfinished work only when the author opted in.
                        # Keep it separate from scores and verdict carry-over.
                        if (workdir and case.grader.kind == "verify_script"
                                and case.grader.options.get("diagnose_timeout")):
                            ctx = GradeContext(workspace=workdir, test_dir=spec.base_dir,
                                               case_id=case.id, params=params,
                                               allow_unsandboxed=self.cfg.allow_unsandboxed,
                                               timeout_s=self.cfg.default_timeout_s)
                            result = grade(case.grader, chat.text, ctx)
                            fields["grader_detail_json"] = {
                                "timeout_diagnostic": True,
                                "progress_pct": (round(result.score * 100, 2)
                                                 if result.score is not None else None),
                                **result.detail,
                            }
                    elif chat.error:
                        fields["status"] = "error"
                        fields["error"] = chat.error
                    else:
                        ctx = GradeContext(
                            workspace=workdir,
                            test_dir=spec.base_dir,
                            case_id=case.id,
                            params=params,
                            allow_unsandboxed=self.cfg.allow_unsandboxed,
                            timeout_s=self.cfg.default_timeout_s,
                        )
                        res = grade(case.grader, chat.text, ctx)
                        if res.needs_review:
                            fields["status"] = "needs_review"
                        else:
                            fields["status"] = "scored"
                        if res.score is not None:
                            fields["score_auto"] = round(res.score * 100, 2)
                        fields["grader_detail_json"] = res.detail
                        # carry a human verdict across reruns when the new
                        # response is identical — tests pin temp 0 + a fixed
                        # seed, so a rerun normally reproduces the text it
                        # was judged on. A diverged response still lands in
                        # the review queue.
                        prev = self.db.prev_human_verdict(
                            job.model, spec.id, case.id, run_id)
                        if prev and _norm_text(chat.text) == _norm_text(prev["response"]):
                            fields["status"] = "scored"
                            fields["score_human"] = prev["score_human"]
                            note = re.sub(r"\s*\[carried from run [a-f0-9]+\]",
                                          "", prev["human_note"] or "").strip()
                            tag = f"[carried from run {prev['run_id'][:8]}]"
                            fields["human_note"] = f"{note} {tag}".strip()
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

        if aborted:
            self.db.abort_open_cases(run_id)
        self.db.set_run_status(run_id, "aborted" if aborted else "completed", finished=True)
        self.bus.publish({"type": "run_done", "run_id": run_id,
                          "status": "aborted" if aborted else "completed"})

    # ---------------------------------------------------------- helpers

    def _agent_seconds(self, case, opts) -> int:
        return case.timeout_s or int(opts.get("timeout_s", self.cfg.opencode_timeout_s))

    def _run_opencode(self, spec, case, prompt, model, opts, _delta, _abort):
        if not sandbox.available() and not self.cfg.allow_unsandboxed:
            return ChatResult(error=sandbox.MISSING), None, None
        try:
            workdir = materialize_workspace(spec.workspace_dir, case.workspace_files)
        except ValueError as e:
            chat = ChatResult()
            chat.error = str(e)
            return chat, None, None
        # opencode's system prompt + tool calls need real room: floor
        # 256k (32k and even 128k overflowed the agentic loop on long
        # sessions; KV@256k ≈ 12GB — still fully GPU-resident on 48GB).
        # An inference server answers with the window it has.
        ctx = max(int(opts.get("num_ctx") or 0), 262144)
        if not self.engines.server(model):
            ctx = min(ctx, self._model_ctx(model) or ctx)
        endpoint = self.engines.client(model).agent_endpoint(model, ctx)
        res = run_agentic_case(
            endpoint=endpoint,
            prompt=prompt,
            workdir=workdir,
            timeout_s=self._agent_seconds(case, opts),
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

    def _ollama_options(self, opts: dict[str, Any], model: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key in ("temperature", "seed", "num_ctx", "top_p", "top_k",
                    "repeat_penalty", "num_predict", "stop"):
            if key in opts and opts[key] is not None:
                out[key] = opts[key]
        # context is a test parameter, never the tag's baked value — pin it
        # even when the test doesn't, so alias tags can't change results
        out.setdefault("num_ctx", self.cfg.default_num_ctx)
        # thinking models need room for the chain — a small window truncates
        # the reasoning before any answer token exists (done:length, empty
        # response). Floor ctx for them; larger explicit values still win.
        if model and not self.engines.server(model) and self._is_thinker(model):
            out["num_ctx"] = max(out["num_ctx"], self.cfg.thinking_num_ctx)
        return out


def load_tests_for(config: Config) -> tuple[dict[str, TestSpec], list[str]]:
    from ..spec import load_all

    return load_all(config.test_dirs())
