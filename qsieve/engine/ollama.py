# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ollama client: model listing, metadata snapshots, streaming chat with metrics."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections import Counter
from typing import Any, Callable

import httpx

from .stream import Answer, ChatResult, EngineError, stream

__all__ = ["ChatResult", "OllamaClient", "OllamaError", "hardware_string"]

OllamaError = EngineError


class OllamaClient:
    engine = "ollama"

    def __init__(self, base_url: str, timeout_s: int = 300):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._variants: set[str] = set()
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
            "engine": "ollama",
            "engine_version": self.version(),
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

        answer = Answer(on_delta)
        result = answer.result

        def on_line(line: str) -> bool:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return False
            if "repeat limit" in str(obj.get("error")):
                # ollama's own guard against loops: the model's fault, so what
                # it wrote is graded like any other answer
                result.done_reason = "loop"
                return True
            if obj.get("error"):      # ollama reports mid-stream failures in-band
                raise EngineError(f"ollama error: {obj['error']}")
            msg = obj.get("message") or {}
            answer.think(msg.get("thinking"))
            answer.say(msg.get("content"))
            if not obj.get("done"):
                return False
            result.done_reason = obj.get("done_reason")
            result.prompt_tokens = obj.get("prompt_eval_count")
            result.eval_tokens = obj.get("eval_count")
            result.load_ms = int((obj.get("load_duration") or 0) / 1e6)
            eval_dur = obj.get("eval_duration") or 0
            if result.eval_tokens and eval_dur:
                result.tps = round(result.eval_tokens / (eval_dur / 1e9), 2)
            read_dur = obj.get("prompt_eval_duration") or 0
            if result.prompt_tokens and read_dur:
                result.prompt_tps = round(result.prompt_tokens / (read_dur / 1e9), 1)
            return True

        return stream(self.base_url, "/api/chat", body, answer, on_line,
                      engine="ollama", timeout_s=timeout_s or self.timeout_s, abort=abort)

    def agent_endpoint(self, model: str, num_ctx: int) -> dict[str, Any]:
        """Where a coding agent finds this model.

        Agents use ollama's OpenAI-compatible /v1, which cannot set num_ctx per
        request: the model's baked value applies (e.g. 1M on qwen4-1m), inflating
        the KV cache and forcing CPU offload. So make a tag that is identical but
        has num_ctx baked in. It shares all blobs, which makes it cheap, and
        release_agent() removes it. Falls back to the plain tag on any failure.
        """
        name, _, tag = model.partition(":")
        variant = f"{name}-qs{num_ctx // 1024}k:{tag or 'latest'}"
        try:
            self._client.post("/api/create", json={
                "model": variant, "from": model, "parameters": {"num_ctx": num_ctx},
            }, timeout=60).raise_for_status()
            self._variants.add(variant)
        except Exception:
            variant = model
        return {"base_url": f"{self.base_url}/v1", "model": variant,
                "num_ctx": num_ctx, "api_key": ""}

    def release_agent(self) -> None:
        """Remove what agent_endpoint() made."""
        for tag in list(self._variants):
            self.unload(tag)
            self.delete(tag)
            self._variants.discard(tag)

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
