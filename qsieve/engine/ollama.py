"""Ollama client: model listing, metadata snapshots, streaming chat with metrics."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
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

    def show(self, model: str) -> dict[str, Any]:
        """Snapshot model metadata for reproducibility (quant, params, ctx)."""
        r = self._client.post("/api/show", json={"model": model})
        r.raise_for_status()
        data = r.json()
        details = data.get("details", {})
        return {
            "name": model,
            "digest": (data.get("model_info") or {}).get("general.digest") or details.get("digest") or "",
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

        result = ChatResult()
        t0 = time.monotonic()
        first_token_at: float | None = None
        chunks: list[str] = []
        think_chunks: list[str] = []
        timeout = timeout_s or self.timeout_s

        try:
            with self._client.stream(
                "POST", "/api/chat", json=body, timeout=httpx.Timeout(timeout, connect=30.0)
            ) as resp:
                if resp.status_code != 200:
                    result.error = f"ollama HTTP {resp.status_code}: {resp.read().decode(errors='replace')[:500]}"
                    return result
                for line in resp.iter_lines():
                    if abort and abort():
                        result.error = "aborted"
                        return result
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = obj.get("message") or {}
                    if first_token_at is None and (msg.get("content") or msg.get("thinking")):
                        first_token_at = time.monotonic()
                    think_delta = msg.get("thinking") or ""
                    if think_delta:
                        think_chunks.append(think_delta)
                    delta = msg.get("content") or ""
                    if delta:
                        chunks.append(delta)
                        if on_delta:
                            on_delta(delta)
                    if obj.get("done"):
                        result.done_reason = obj.get("done_reason")
                        result.prompt_tokens = obj.get("prompt_eval_count")
                        result.eval_tokens = obj.get("eval_count")
                        eval_dur = obj.get("eval_duration") or 0
                        if result.eval_tokens and eval_dur:
                            result.tps = round(result.eval_tokens / (eval_dur / 1e9), 2)
                        break
        except httpx.ReadTimeout:
            result.timed_out = True
            result.error = f"timeout after {timeout}s"
            result.text = "".join(chunks)
            return result
        except httpx.HTTPError as e:
            result.error = f"ollama error: {e}"
            return result

        result.text = "".join(chunks)
        result.thinking = "".join(think_chunks)
        end = time.monotonic()
        result.duration_ms = int((end - t0) * 1000)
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
            gpus = [l.strip() for l in out.stdout.strip().splitlines()]
            from collections import Counter

            counts = Counter(g.split(",")[0].strip() for g in gpus)
            return ", ".join(f"{n}x {name}" for name, n in counts.items())
    except Exception:
        pass
    if shutil.which("rocm-smi"):
        return "AMD GPU (rocm-smi present)"
    return "CPU"
