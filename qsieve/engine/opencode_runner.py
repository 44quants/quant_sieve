"""OpenCode headless runner for agentic tests.

Each case: materialize a temp workspace (test's workspace/ + inline files),
inject an opencode.json pinning the Ollama provider to the model under test,
run `opencode run --standalone --auto --format json`, stream JSONL events,
then hand the workspace to the verify_script grader. Temp dir is deleted
after grading.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .ollama import ChatResult


@dataclass
class AgenticResult:
    chat: ChatResult = field(default_factory=ChatResult)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    workspace: Path | None = None          # caller cleans up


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
    }
    (workdir / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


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


def run_agentic_case(
    model: str,
    prompt: str,
    workdir: Path,
    ollama_url: str,
    timeout_s: int,
    on_delta: Callable[[str], None] | None = None,
    abort: Callable[[], bool] | None = None,
) -> AgenticResult:
    _write_opencode_config(workdir, model, ollama_url)
    result = AgenticResult(workspace=workdir)
    t0 = time.monotonic()
    first_token_at: float | None = None
    text_parts: list[str] = []

    cmd = [
        "opencode", "run",
        "--standalone",
        "--auto",
        "--format", "json",
        "--model", f"ollama/{model}",
        "--title", "qsieve-agentic",
        prompt,
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        result.chat.error = "opencode binary not found on PATH"
        return result

    assert proc.stdout is not None
    deadline = t0 + timeout_s
    try:
        while True:
            if abort and abort():
                proc.kill()
                result.chat.error = "aborted"
                break
            if time.monotonic() > deadline:
                proc.kill()
                result.chat.timed_out = True
                result.chat.error = f"timeout after {timeout_s}s"
                break
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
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
            except Exception:
                proc.kill()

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
