"""OpenCode headless runner for agentic tests.

Each case: materialize a temp workspace (test's workspace/ + inline files),
inject an opencode.json pinning the Ollama provider to the model under test,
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

import httpx

from .ollama import ChatResult


@dataclass
class AgenticResult:
    chat: ChatResult = field(default_factory=ChatResult)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    workspace: Path | None = None          # caller cleans up
    used_model: str = ""                   # actual tag opencode ran against


def _write_opencode_config(workdir: Path, model: str, ollama_url: str) -> None:
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "ollama": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Ollama (local)",
                "options": {"baseURL": f"{ollama_url.rstrip('/')}/v1"},
                "models": {model: {"name": model}},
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
    """Wrap the agent process in bubblewrap when available: read-only host
    filesystem, fresh /tmp and $HOME, only the workspace writable. Network
    stays — opencode still needs the local ollama API."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return cmd
    home = Path.home()
    args = [
        bwrap,
        "--die-with-parent", "--unshare-pid", "--new-session",
        "--ro-bind", "/", "/",
        "--tmpfs", "/tmp",
        "--bind", str(workdir), str(workdir),
        "--tmpfs", str(home),
    ]
    # toolchains installed under $HOME (mise etc.) must stay reachable
    installs = home / ".local" / "share" / "mise" / "installs"
    if installs.is_dir():
        args += ["--ro-bind", str(installs), str(installs)]
    args += [
        "--dev", "/dev", "--proc", "/proc",
        "--chdir", str(workdir),
        "--",
        *cmd,
    ]
    return args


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


def _ctx_variant_tag(model: str, num_ctx: int) -> str:
    name, _, tag = model.partition(":")
    return f"{name}-qs{num_ctx // 1024}k:{tag or 'latest'}"


def _ensure_ctx_variant(ollama_url: str, model: str, num_ctx: int) -> str:
    """Return a tag identical to `model` but with PARAMETER num_ctx baked in.

    opencode talks to ollama's OpenAI-compat /v1 endpoint, which cannot set
    num_ctx per request — the model's baked value applies (e.g. 1M on
    qwen4-1m), inflating the KV cache and forcing CPU offload. `ollama
    create` here is manifest-only (blobs are shared), so it's cheap and
    idempotent. Falls back to the raw tag on any failure.
    """
    tag = _ctx_variant_tag(model, num_ctx)
    try:
        r = httpx.post(
            f"{ollama_url.rstrip('/')}/api/create",
            json={"model": tag, "from": model,
                  "parameters": {"num_ctx": num_ctx}},
            timeout=60,
        )
        r.raise_for_status()
        return tag
    except Exception:
        return model


def run_agentic_case(
    model: str,
    prompt: str,
    workdir: Path,
    ollama_url: str,
    timeout_s: int,
    num_ctx: int | None = None,
    on_delta: Callable[[str], None] | None = None,
    abort: Callable[[], bool] | None = None,
) -> AgenticResult:
    use_model = (_ensure_ctx_variant(ollama_url, model, num_ctx)
                 if num_ctx else model)
    _write_opencode_config(workdir, use_model, ollama_url)
    result = AgenticResult(workspace=workdir, used_model=use_model)
    if use_model != model:
        result.transcript.append(
            {"type": "qsieve_meta", "ctx_model": use_model, "num_ctx": num_ctx})
    t0 = time.monotonic()
    first_token_at: float | None = None
    text_parts: list[str] = []

    cmd = [
        "opencode", "run",
        "--standalone",
        "--auto",
        "--format", "json",
        "--model", f"ollama/{use_model}",
        "--title", "qsieve-agentic",
        prompt,
    ]
    try:
        proc = subprocess.Popen(
            _sandbox_cmd(cmd, workdir),
            cwd=workdir,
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
            if ev.get("type") == "text" or part.get("type") == "text":
                delta = part.get("text") or ev.get("text") or ""
                if delta:
                    if first_token_at is None:
                        first_token_at = time.monotonic()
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
    if first_token_at is not None:
        result.chat.ttft_ms = int((first_token_at - t0) * 1000)
    if proc.returncode not in (0, None) and not result.chat.error:
        tail = "\n".join(
            str(e.get("text") or e)[:200] for e in result.transcript[-5:]
        )
        result.chat.error = f"opencode exited {proc.returncode}: {tail[:500]}"
    return result
