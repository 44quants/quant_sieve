# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Inference servers with an OpenAI-compatible API: llama.cpp, Basalt, vLLM, ...

Unlike ollama, such a server holds one model from its start to its end, so an
entry in config.toml describes one model and, if you like, the commands that
start and stop it:

    [[servers]]
    name  = "deepseek-v4.1-flash:1.75bit"      # the model's name in QuantSieve
    url   = "http://127.0.0.1:8080"
    start = "deepseek-fast-basalt start"       # optional
    stop  = "deepseek-fast-basalt stop"        # optional

`start` may return once the server is up, or stay in the foreground like a
plain `llama-server -m ...`; then QuantSieve ends it itself and needs no `stop`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from .stream import Answer, ChatResult, EngineError, stream

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
# what /v1/models calls the owner -> the name people know
_OWNERS = {"llamacpp": "llama.cpp", "llama.cpp": "llama.cpp", "basalt": "basalt",
           "vllm": "vllm", "sglang": "sglang"}


@dataclass
class ServerSpec:
    name: str
    url: str
    start: str = ""
    stop: str = ""
    start_timeout_s: int = 600
    engine: str = ""             # shown in the UI; detected when empty
    model: str = ""              # id on the server; needed if it can serve several
    quant: str = ""
    params: str = ""             # e.g. "748B"
    family: str = ""
    size_gb: float = 0.0
    num_ctx: int = 0             # detected when the server tells
    api_key_env: str = ""        # name of the variable that holds the key
    request: dict[str, Any] = field(default_factory=dict)   # added to every request
    files: list[str] = field(default_factory=list)   # the model on disk; deleted with it

    @property
    def local(self) -> bool:
        """On this machine, so it competes for the same GPUs."""
        return (urlsplit(self.url).hostname or "") in LOCAL_HOSTS


def _proc_start(pid: int) -> str:
    """Start time of a process: tells it apart from a later one with its pid."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


class ServerClient:
    """Talks to one server, with the same methods as OllamaClient."""

    def __init__(self, spec: ServerSpec, run_dir: Path, timeout_s: int = 300):
        self.spec = spec
        self.timeout_s = timeout_s
        self.base_url = spec.url.rstrip("/").removesuffix("/v1")
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", spec.name)
        self._pid_file = run_dir / f"{slug}.pid"
        self.log_file = run_dir / f"{slug}.log"
        key = os.environ.get(spec.api_key_env, "") if spec.api_key_env else ""
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._http = httpx.Client(base_url=self.base_url, headers=self._headers,
                                  timeout=httpx.Timeout(10.0, connect=1.0))

    # ------------------------------------------------------------ looking

    def _get(self, path: str) -> tuple[int, Any]:
        """(status, JSON). Status 0: nobody is there. 503: there, but not ready."""
        try:
            r = self._http.get(path)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return 0, None
        except httpx.HTTPError:
            return 503, None
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None

    def _rows(self) -> list[dict[str, Any]]:
        _, data = self._get("/v1/models")
        rows = data.get("data") if isinstance(data, dict) else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def _row(self, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
        """This entry's model among those the server offers."""
        if not self.spec.model:
            return rows[0] if rows else None
        return next((r for r in rows if r.get("id") == self.spec.model), None)

    def state(self) -> str:
        """down | loading | ready | other (up, but with another model)"""
        code, health = self._get("/health")
        if code == 0:
            return "down"
        if code == 503 or (isinstance(health, dict) and health.get("loaded") is False):
            return "loading"
        rows = self._rows()
        if not rows:
            return "loading"
        return "ready" if self._row(rows) is not None else "other"

    @property
    def engine(self) -> str:
        return self.spec.engine or "openai"

    def show(self, model: str = "") -> dict[str, Any]:
        """Snapshot for reproducibility. What the config says wins over what
        the server says, which is often a file name or nothing."""
        s = self.spec
        row = self._row(self._rows()) or {}
        code, props = self._get("/props")
        if code != 200 or not isinstance(props, dict):
            props = {}
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        ctx = (((props.get("default_generation_settings") or {}).get("n_ctx"))
               or row.get("context_length") or meta.get("n_ctx")
               or row.get("max_model_len") or s.num_ctx)
        n = meta.get("n_params") or 0
        size = meta.get("size") or 0
        return {
            "name": s.name,
            "server_model": row.get("id") or s.model,
            "model_path": props.get("model_path") or "",
            "parameter_size": s.params or (f"{n / 1e9:.1f}B" if n else ""),
            "quantization_level": s.quant or meta.get("ftype") or props.get("model_ftype") or "",
            "family": s.family,
            "size_gb": s.size_gb or (round(size / 1e9, 1) if size else 0),
            "context_length": ctx or "",
            "engine": s.engine or _OWNERS.get(str(row.get("owned_by") or "").lower(), "openai"),
            "engine_version": self.version(props),
            "url": self.base_url,
            "request": s.request,
        }

    def version(self, props: dict[str, Any] | None = None) -> str:
        if props is None:
            props = self._get("/props")[1]
        build = str((props or {}).get("build_info") or "") if isinstance(props, dict) else ""
        if build:
            return re.sub(r"^(basalt|llama\.cpp)\s+", "", build)
        _, v = self._get("/version")
        return str(v.get("version") or "") if isinstance(v, dict) else ""

    # ------------------------------------------------------------ asking

    def chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        options: dict[str, Any] | None = None,
        keep_alive: str | None = None,       # ollama's; the server decides here
        timeout_s: int | None = None,
        think: bool | None = None,
        on_delta: Callable[[str], None] | None = None,
        abort: Callable[[], bool] | None = None,
    ) -> ChatResult:
        opts = options or {}
        row = None if self.spec.model else self._row(self._rows())
        body: dict[str, Any] = {
            "model": self.spec.model or (row or {}).get("id") or model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        # num_ctx is missing on purpose: the server fixed its window at start
        for ours, theirs in (("temperature", "temperature"), ("seed", "seed"),
                             ("top_p", "top_p"), ("top_k", "top_k"), ("stop", "stop"),
                             ("repeat_penalty", "repeat_penalty"),
                             ("num_predict", "max_tokens")):
            if opts.get(ours) is not None:
                body[theirs] = opts[ours]
        body.update(self.spec.request)
        if think is not None:
            body["chat_template_kwargs"] = {
                **(body.get("chat_template_kwargs") or {}), "enable_thinking": think}

        answer = Answer(on_delta)
        result = answer.result
        timings: dict[str, Any] = {}

        def on_line(line: str) -> bool:
            if not line.startswith("data:"):
                return False
            data = line[5:].strip()
            if data == "[DONE]":
                return True
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                return False
            err = obj.get("error")
            if err:
                raise EngineError(f"server error: {err.get('message') if isinstance(err, dict) else err}")
            for ch in obj.get("choices") or []:
                d = ch.get("delta") or {}
                answer.think(d.get("reasoning_content") or d.get("reasoning"))
                answer.say(d.get("content"))
                if ch.get("finish_reason"):
                    result.done_reason = ch["finish_reason"]
            usage = obj.get("usage") or {}
            result.prompt_tokens = usage.get("prompt_tokens", result.prompt_tokens)
            result.eval_tokens = usage.get("completion_tokens", result.eval_tokens)
            timings.update(obj.get("timings") or {})
            return False

        stream(self.base_url, "/v1/chat/completions", body, answer, on_line,
               engine="server", timeout_s=timeout_s or self.timeout_s,
               headers=self._headers, abort=abort)
        if result.done_reason and result.error and "closed the stream" in result.error:
            result.error = None          # complete; this server just skips [DONE]
        if timings.get("predicted_per_second"):
            result.tps = round(timings["predicted_per_second"], 2)
        elif (result.eval_tokens or 0) > 1 and answer.last_at and answer.last_at > answer.first_at:
            result.tps = round((result.eval_tokens - 1) / (answer.last_at - answer.first_at), 2)
        if timings.get("prompt_per_second"):
            result.prompt_tps = round(timings["prompt_per_second"], 1)
        return result

    def agent_endpoint(self, model: str, num_ctx: int) -> dict[str, Any]:
        """Where a coding agent finds this model. The window is the server's."""
        meta = self.show()
        return {"base_url": f"{self.base_url}/v1", "model": meta["server_model"] or model,
                "num_ctx": int(meta["context_length"] or 0),
                "api_key": self._headers.get("Authorization", "").removeprefix("Bearer ")}

    def release_agent(self) -> None:
        pass

    # ------------------------------------------------------------ running it

    def _ours(self) -> int:
        """Pid of the foreground server we started, 0 when it is gone."""
        try:
            pid, born = self._pid_file.read_text().split()
        except (OSError, ValueError):
            return 0
        return int(pid) if born and _proc_start(int(pid)) == born else 0

    @property
    def can_start(self) -> bool:
        return bool(self.spec.start)

    @property
    def can_stop(self) -> bool:
        return bool(self.spec.stop or self._ours())

    def _tail(self) -> str:
        try:
            text = self.log_file.read_text(errors="replace")
        except OSError:
            return ""
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        return " · ".join(lines[-3:])[-400:]

    def start(self, abort: Callable[[], bool] | None = None) -> None:
        """Start the server and wait until it answers with this model."""
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        with open(self.log_file, "wb") as log:
            try:
                proc = subprocess.Popen(shlex.split(self.spec.start), stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=subprocess.STDOUT,
                                        start_new_session=True, cwd=Path.home())
            except (OSError, ValueError) as e:
                raise EngineError(f"cannot start {self.spec.name}: {e}") from None
        self._pid_file.write_text(f"{proc.pid} {_proc_start(proc.pid)}")
        while True:
            if abort and abort():
                self.stop()
                raise EngineError("aborted")
            code = proc.poll()
            if code:                     # 0 means: it left the server running
                raise EngineError(f"{self.spec.name} did not start (exit {code}): {self._tail()}")
            if self.state() == "ready":
                return
            if time.monotonic() - t0 > self.spec.start_timeout_s:
                self.stop()
                raise EngineError(f"{self.spec.name} was not ready after "
                                  f"{self.spec.start_timeout_s}s: {self._tail()}")
            time.sleep(0.5)

    def stop(self) -> None:
        """Stop the server and wait until it is gone. No error if it is not up."""
        if self.spec.stop:
            try:
                subprocess.run(shlex.split(self.spec.stop), stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=120, cwd=Path.home())
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                raise EngineError(f"cannot stop {self.spec.name}: {e}") from None
        for sig in (signal.SIGTERM, signal.SIGKILL):
            pid = self._ours()
            if not pid:
                break
            try:
                os.killpg(pid, sig)
            except ProcessLookupError:
                break
            end = time.monotonic() + 20
            while self._ours() and time.monotonic() < end:
                try:                       # our own child stays a zombie until reaped
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass
                time.sleep(0.1)
        self._pid_file.unlink(missing_ok=True)

    def clean(self) -> None:
        self._pid_file.unlink(missing_ok=True)
        self.log_file.unlink(missing_ok=True)


def detect(url: str) -> dict[str, Any] | None:
    """What answers at `url`, as values for a [[servers]] entry."""
    c = ServerClient(ServerSpec(name="?", url=url), Path("/nonexistent"))
    if not c._rows():
        return None
    m = c.show()
    path = m["model_path"] or m["server_model"]
    m["suggested_name"] = re.sub(r"[^a-z0-9._:/-]+", "-", re.sub(
        r"\.(gguf|basalt|safetensors)$", "", Path(path).name.lower())).strip("-")
    return m
