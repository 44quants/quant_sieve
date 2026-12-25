"""Ollama client: model listing, metadata snapshots, streaming chat with metrics."""

from __future__ import annotations

import json
import queue
import shutil
import socket
import subprocess
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable

import httpx


@dataclass
class ChatResult:
    text: str = ""
    error: str | None = None
    ttft_ms: int | None = None
    duration_ms: int | None = None
    tps: float | None = None
    prompt_tokens: int | None = None
    eval_tokens: int | None = None
    done_reason: str | None = None
    thinking: str = ""
    timed_out: bool = False


class OllamaError(Exception):
    pass


class _Cancel:
    """Hangs up a request from another thread. httpx has no call for that, so
    catch the socket as the connection opens and shut it down."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._cancelled = False
        self._lock = threading.Lock()

    def trace(self, event: str, info: dict[str, Any]) -> None:
        if event == "connection.connect_tcp.complete":
            with self._lock:
                self._sock = info["return_value"].get_extra_info("socket")
                if self._cancelled:
                    self._hang_up()

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._hang_up()

    def _hang_up(self) -> None:
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class OllamaClient:
    def __init__(self, base_url: str, timeout_s: int = 300):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._client = httpx.Client(base_url=self.base_url, timeout=httpx.Timeout(timeout_s, connect=10.0))

    def version(self) -> str:
        try:
            r = self._client.get("/api/version")
            return r.json().get("version", "?")
        except Exception:
            return "?"

    def list_models(self) -> list[dict[str, Any]]:
        r = self._client.get("/api/tags")
        r.raise_for_status()
        return r.json().get("models", [])

    def ps_detail(self) -> list[dict[str, Any]]:
        """Raw /api/ps records: name, size, processor, expires_at, ..."""
        r = self._client.get("/api/ps", timeout=15)
        r.raise_for_status()
        return r.json().get("models", [])

    def ps(self) -> list[str]:
        """Names of models currently resident in VRAM."""
        return [m.get("model") or m.get("name") for m in self.ps_detail()]

    def _digest(self, model: str) -> str:
        """Which exact build this tag names. Only the tag list knows it."""
        want = model if ":" in model.rsplit("/", 1)[-1] else model + ":latest"
        try:
            return next((m.get("digest", "") for m in self.list_models() if m.get("name") == want), "")
        except Exception:
            return ""

    def show(self, model: str) -> dict[str, Any]:
        """Snapshot model metadata for reproducibility (quant, params, ctx)."""
        r = self._client.post("/api/show", json={"model": model})
        r.raise_for_status()
        data = r.json()
        details = data.get("details", {})
        return {
            "name": model,
            "digest": self._digest(model),
            "parameter_size": details.get("parameter_size", ""),
            "quantization_level": details.get("quantization_level", ""),
            "family": details.get("family", ""),
            "format": details.get("format", ""),
            "context_length": (data.get("model_info") or {}).get(
                next((k for k in (data.get("model_info") or {}) if k.endswith(".context_length")), ""),
                "",
            ),
            "thinking": data.get("thinking") or {},
            "capabilities": data.get("capabilities") or [],
            "ollama_version": self.version(),
        }

    def chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        options: dict[str, Any] | None = None,
        keep_alive: str | None = "10m",
        timeout_s: int | None = None,
        think: bool | None = None,
        on_delta: Callable[[str], None] | None = None,
        abort: Callable[[], bool] | None = None,
    ) -> ChatResult:
        """Streaming chat. Measures TTFT, tps; calls on_delta with text chunks."""
        opts = dict(options or {})
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "options": opts,
        }
        if keep_alive is not None:
            body["keep_alive"] = keep_alive
        if think is not None:
            body["think"] = think

        result = ChatResult()
        t0 = time.monotonic()
        first_token_at: float | None = None
        chunks: list[str] = []
        think_chunks: list[str] = []
        timeout = timeout_s or self.timeout_s
        deadline = t0 + timeout

        # A reader thread feeds the queue so that the time limit and an abort
        # apply at any moment: while the model loads, in the middle of a silent
        # prefill, and against a model that never stops talking.
        lines: queue.Queue[str | Exception | None] = queue.Queue()
        conn = _Cancel()

        def read() -> None:
            try:
                with httpx.Client(base_url=self.base_url) as cli, cli.stream(
                    "POST", "/api/chat", json=body,
                    timeout=httpx.Timeout(None, connect=30.0),
                    extensions={"trace": conn.trace},
                ) as resp:
                    if resp.status_code != 200:
                        text = resp.read().decode(errors="replace")[:500]
                        lines.put(OllamaError(f"ollama HTTP {resp.status_code}: {text}"))
                        return
                    for line in resp.iter_lines():
                        lines.put(line)
                lines.put(None)
            except Exception as e:
                lines.put(e)

        threading.Thread(target=read, daemon=True, name="ollama-chat").start()

        done = False
        try:
            while not done:
                if abort and abort():
                    result.error = "aborted"
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    result.timed_out = True
                    result.error = f"timeout after {timeout}s"
                    break
                try:
                    item = lines.get(timeout=min(left, 0.25))
                except queue.Empty:
                    continue
                if item is None:
                    result.error = "ollama closed the stream before the answer was complete"
                    break
                if isinstance(item, Exception):
                    result.error = (str(item) if isinstance(item, OllamaError)
                                    else f"ollama error: {item or type(item).__name__}")
                    break
                if not item:
                    continue
                try:
                    obj = json.loads(item)
                except json.JSONDecodeError:
                    continue
                if obj.get("error"):      # ollama reports mid-stream failures in-band
                    result.error = f"ollama error: {obj['error']}"
                    break
                msg = obj.get("message") or {}
                if first_token_at is None and (msg.get("content") or msg.get("thinking")):
                    first_token_at = time.monotonic()
                if msg.get("thinking"):
                    think_chunks.append(msg["thinking"])
                delta = msg.get("content") or ""
                if delta:
                    chunks.append(delta)
                    if on_delta:
                        on_delta(delta)
                if obj.get("done"):
                    done = True
                    result.done_reason = obj.get("done_reason")
                    result.prompt_tokens = obj.get("prompt_eval_count")
                    result.eval_tokens = obj.get("eval_count")
                    eval_dur = obj.get("eval_duration") or 0
                    if result.eval_tokens and eval_dur:
                        result.tps = round(result.eval_tokens / (eval_dur / 1e9), 2)
        finally:
            if not done:
                conn.cancel()     # ollama stops generating when we hang up

        result.text = "".join(chunks)
        result.thinking = "".join(think_chunks)
        result.duration_ms = int((time.monotonic() - t0) * 1000)
        if first_token_at is not None:
            result.ttft_ms = int((first_token_at - t0) * 1000)
        return result

    def unload(self, model: str) -> None:
        try:
            self._client.post(
                "/api/chat",
                json={"model": model, "messages": [], "keep_alive": 0, "stream": False},
            )
        except Exception:
            pass

    def delete(self, model: str) -> None:
        try:
            self._client.request("DELETE", "/api/delete", json={"model": model})
        except Exception:
            pass


def hardware_string() -> str:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            gpus = [line.strip() for line in out.stdout.strip().splitlines()]
            counts = Counter(g.split(",")[0].strip() for g in gpus)
            return ", ".join(f"{n}x {name}" for name, n in counts.items())
    except Exception:
        pass
    if shutil.which("rocm-smi"):
        return "AMD GPU (rocm-smi present)"
    return "CPU"
