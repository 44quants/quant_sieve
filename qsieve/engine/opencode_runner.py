# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""OpenCode headless runner for agentic tests.

Each case: materialize a temp workspace (test's workspace/ + inline files),
inject an opencode.json that knows only the model under test and its engine,
run `opencode run --standalone --auto --format json`, stream JSONL events,
then hand the workspace to the verify_script grader. Temp dir is deleted
after grading.
"""

from __future__ import annotations

import json
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import sandbox
from .stream import ChatResult


@dataclass
class AgenticResult:
    chat: ChatResult = field(default_factory=ChatResult)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    workspace: Path | None = None          # caller cleans up


PROVIDER = "qsieve"


def _write_opencode_config(workdir: Path, endpoint: dict[str, Any]) -> None:
    model, ctx = endpoint["model"], endpoint.get("num_ctx") or 0
    entry: dict[str, Any] = {"name": model}
    if ctx >= 32768:
        # opencode shortens a long session before it hits this window. Its own
        # instructions need 11k tokens; told of a smaller one it only shortens.
        # The output limit also counts thinking: at 32k, Qwen was cut mid-thought.
        entry["limit"] = {"context": ctx, "output": min(65536, ctx // 4)}
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            PROVIDER: {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Model under test",
                "options": {"baseURL": endpoint["base_url"],
                            **({"apiKey": endpoint["api_key"]} if endpoint.get("api_key") else {})},
                "models": {model: entry},
            }
        },
        # The model under test must work inside its workspace only: no web
        # lookups (anti-contamination) and no file tools outside the dir.
        "permissions": [
            {"action": "webfetch", "resource": "*", "effect": "deny"},
            {"action": "websearch", "resource": "*", "effect": "deny"},
            {"action": "external_directory", "resource": "*", "effect": "deny"},
            {"action": "read", "resource": "*.env", "effect": "deny"},
            {"action": "read", "resource": "*.pem", "effect": "deny"},
            {"action": "read", "resource": "*id_rsa*", "effect": "deny"},
        ],
    }
    (workdir / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _sandbox_cmd(cmd: list[str], workdir: Path) -> list[str]:
    """The agent keeps the network: it has to reach the model."""
    return sandbox.wrap(cmd, workdir, network=True) if sandbox.available() else cmd


def materialize_workspace(
    workspace_src: Path | None,
    inline_files: dict[str, str],
) -> Path:
    workdir = Path(tempfile.mkdtemp(prefix="qsieve-agent-")).resolve()
    if workspace_src and workspace_src.is_dir():
        shutil.copytree(workspace_src, workdir, dirs_exist_ok=True)
    for rel, content in inline_files.items():
        p = (workdir / rel).resolve()
        if not p.is_relative_to(workdir):
            raise ValueError(f"workspace file '{rel}' escapes the workspace")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return workdir


def _count(chat: ChatResult, tokens: dict[str, Any]) -> None:
    """Add one step's tokens. Reading includes what the engine had cached."""
    cache = tokens.get("cache") or {}
    chat.prompt_tokens = ((chat.prompt_tokens or 0) + (tokens.get("input") or 0)
                          + (cache.get("read") or 0))
    chat.eval_tokens = ((chat.eval_tokens or 0) + (tokens.get("output") or 0)
                        + (tokens.get("reasoning") or 0))


def time_note(seconds: int) -> str:
    """What an agent is told about its time. Without it, a model with a working
    solution keeps testing until the limit and scores 0. No clock time in here:
    the same task must stay the same text in every run."""
    limit = f"{seconds // 60} minutes" if seconds >= 120 else f"{seconds} seconds"
    return (f"\n\nTime limit: {limit} in total, starting now, including your thinking and every "
            "command you run. The shell command `date` shows the time. If you are still working "
            "at the limit, the result is 0, even if your files are correct. Finish as soon as "
            "the task is solved and checked; faster is better.\n")


def run_agentic_case(
    endpoint: dict[str, Any],
    prompt: str,
    workdir: Path,
    timeout_s: int,
    on_delta: Callable[[str], None] | None = None,
    abort: Callable[[], bool] | None = None,
) -> AgenticResult:
    _write_opencode_config(workdir, endpoint)
    result = AgenticResult(workspace=workdir)
    result.transcript.append({"type": "qsieve_meta", "ctx_model": endpoint["model"],
                              "num_ctx": endpoint.get("num_ctx")})
    t0 = time.monotonic()
    text_parts: list[str] = []

    cmd = [
        "opencode", "run",
        "--standalone",
        "--auto",
        "--format", "json",
        "--model", f"{PROVIDER}/{endpoint['model']}",
        "--title", "qsieve-agentic",
        prompt,
    ]
    try:
        proc = subprocess.Popen(
            _sandbox_cmd(cmd, workdir),
            cwd=workdir,
            env=sandbox.clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
        )
    except FileNotFoundError:
        result.chat.error = "opencode binary not found on PATH"
        return result

    assert proc.stdout is not None
    # readline can stall indefinitely during inference, even mid-event.
    # Keep timeout and cancellation checks independent of JSONL delivery.
    lines: queue.Queue[str] = queue.Queue()

    def read_events():
        try:
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put("")

    reader = threading.Thread(target=read_events, daemon=True)
    reader.start()
    deadline = t0 + timeout_s
    try:
        while True:
            if abort and abort():
                proc.kill()
                result.chat.error = "aborted"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                result.chat.timed_out = True
                result.chat.error = f"timeout after {timeout_s}s"
                break
            try:
                line = lines.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if not line:
                try:
                    proc.wait(timeout=min(remaining, 0.25))
                    break
                except subprocess.TimeoutExpired:
                    lines.put("")
                    continue
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                result.transcript.append({"type": "raw", "text": line})
                continue
            result.transcript.append(ev)
            # opencode --format json emits {type, part:{type,text,...}} events
            part = ev.get("part") or {}
            if ev.get("type") == "step_finish":
                _count(result.chat, part.get("tokens") or {})
            if ev.get("type") == "text" or part.get("type") == "text":
                delta = part.get("text") or ev.get("text") or ""
                if delta:
                    text_parts.append(delta)
                    if on_delta:
                        on_delta(delta)
    finally:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        reader.join(timeout=1)
        if not reader.is_alive():
            proc.stdout.close()

    end = time.monotonic()
    result.chat.text = "".join(text_parts)
    result.chat.duration_ms = int((end - t0) * 1000)
    if proc.returncode not in (0, None) and not result.chat.error:
        # what opencode itself calls the error, else the end of its output
        said = [str(e["error"].get("message") or e["error"].get("data") or "")
                for e in result.transcript if isinstance(e.get("error"), dict)]
        tail = next((m for m in reversed(said) if m), None) or "\n".join(
            str(e.get("text") or e)[:200] for e in result.transcript[-5:]
        )
        result.chat.error = f"opencode exited {proc.returncode}: {tail[:500]}"
    return result
