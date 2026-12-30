# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""All model sources behind one door, and one owner for the GPUs.

A model name leads to a client: a configured inference server, or ollama for
everything else. Both kinds want the same video memory and neither knows about
the other, so every run and every judge job goes through acquire()/release():
nothing else is loaded while a model is being measured.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..config import Config
from . import gpu
from .aliases import registry_name, resolve_model
from .ollama import OllamaClient
from .servers import ServerClient, ServerSpec
from .stream import EngineError

Client = OllamaClient | ServerClient
_FREE_WAIT_S = 45


class Engines:
    def __init__(self, cfg: Config):
        self.ollama = OllamaClient(cfg.ollama_url, cfg.default_timeout_s)
        self._dir, self._timeout_s = cfg.home / "servers", cfg.default_timeout_s
        self._mark = self._dir / "started.json"
        self._states: tuple[float, dict[str, str]] = (0.0, {})
        self._lock = threading.Lock()
        self.servers: dict[str, ServerClient] = {}
        self.set_servers(cfg.servers)

    def set_servers(self, specs: list[ServerSpec]) -> None:
        """Take over a changed config. Entries that stayed the same keep their
        client, which a run may be using."""
        old = self.servers
        self.servers = {s.name: old[s.name] if s.name in old and old[s.name].spec == s
                        else ServerClient(s, self._dir, self._timeout_s) for s in specs}
        self._states = (0.0, {})

    def forget(self, name: str) -> None:
        """Drop a server and the files kept about it."""
        c = self.servers[name]
        self.set_servers([x.spec for n, x in self.servers.items() if n != name])
        if name in self._started():
            self._started(lambda s: s.discard(name))
        c.clean()

    # ------------------------------------------------------------ who

    def server(self, model: str) -> ServerClient | None:
        return self.servers.get(model)

    def client(self, model: str) -> Client:
        return self.servers.get(model) or self.ollama

    def resolve(self, requested: str, have_results: set[str]) -> tuple[str, str]:
        """-> (name for the results, name to run)"""
        if requested in self.servers:
            return requested, requested
        return resolve_model(self.ollama.base_url, requested, have_results)

    def states(self, max_age: float = 3.0) -> dict[str, str]:
        """down | loading | ready | other, per server; asked at the same time."""
        with self._lock:
            if time.monotonic() - self._states[0] < max_age:
                return self._states[1]
        out: dict[str, str] = {}
        ts = [threading.Thread(target=lambda n=n, c=c: out.__setitem__(n, c.state()), daemon=True)
              for n, c in self.servers.items()]
        for t in ts:
            t.start()
        for t in ts:
            t.join(12)
        res = {n: out.get(n, "down") for n in self.servers}
        with self._lock:
            self._states = (time.monotonic(), res)
        return res

    # ------------------------------------------------------------ the GPUs

    def _started(self, change: Callable[[set[str]], Any] | None = None) -> set[str]:
        """Servers QuantSieve started, on disk: another process may end them."""
        try:
            names = set(json.loads(self._mark.read_text()))
        except (OSError, ValueError):
            names = set()
        if change:
            change(names)
            self._mark.parent.mkdir(parents=True, exist_ok=True)
            self._mark.write_text(json.dumps(sorted(names)))
        return names

    def _evict_ollama(self, keep: str = "") -> None:
        try:
            for m in self.ollama.ps():
                if m and m != keep:
                    self.ollama.unload(m)
        except Exception:
            pass                      # ollama may be off; then it holds nothing

    def _evict_servers(self, keep: str = "") -> list[str]:
        """Stop local servers. Returns those that only their owner can stop."""
        stuck = []
        states = self.states(max_age=0)
        ready_urls = {self.servers[n].base_url for n, s in states.items() if s == "ready"}
        # Servers may share an address. The one that is ready is the one that
        # is really there; stopping it changes what its neighbours answer.
        for name in sorted(states, key=lambda n: states[n] != "ready"):
            c = self.servers[name]
            if name == keep or not c.spec.local:
                continue
            state = c.state()
            if state == "down":
                continue
            if state == "other":
                # Something else has this address. If it is one of ours, it
                # gets its own turn; a stranger is not ours to stop.
                if c.base_url not in ready_urls:
                    stuck.append(c.base_url)
                continue
            if c.can_stop:
                c.stop()
                self._started(lambda s, n=name: s.discard(n))
            else:
                stuck.append(name)
        return stuck

    def _wait_free(self, mine: Callable[[dict], bool]) -> list[dict]:
        """Memory is given back a moment after a program ends. -> who stays"""
        end = time.monotonic() + _FREE_WAIT_S
        while True:
            left = [h for h in gpu.holders() if not mine(h)]
            if not left or time.monotonic() > end:
                return left
            time.sleep(0.5)

    def acquire(self, model: str, abort: Callable[[], bool] | None = None,
                on_free: Callable[[], None] = lambda: None) -> list[str]:
        """Give the GPUs to `model`, starting its server when needed. Calls
        `on_free` once the others are gone. Returns remarks on what makes
        timings less reliable. Raises EngineError."""
        want = self.servers.get(model)
        self._states = (0.0, {})
        if want is None:
            stuck = self._evict_servers()
            self._evict_ollama(keep=model)
            left = self._wait_free(gpu.is_ollama)
            on_free()
        elif not want.spec.local:
            stuck, left = [], []      # it computes elsewhere
            if want.state() != "ready":
                self._start(want, abort)
        else:
            self._evict_ollama()
            stuck = self._evict_servers(keep=model)
            up = want.state()
            if up == "ready":
                left = []             # its own process is among the holders
            else:
                if up == "loading":
                    self._wait_ready(want, abort)
                    left = []
                else:
                    left = self._wait_free(lambda h: False)
                    on_free()
                    self._start(want, abort)
        notes = []
        if left or stuck:
            who = gpu.describe(left) or ", ".join(stuck)
            notes.append(f"the GPUs were shared with {who}")
        return notes

    def _wait_ready(self, c: ServerClient, abort: Callable[[], bool] | None) -> None:
        end = time.monotonic() + c.spec.start_timeout_s
        while c.state() == "loading":
            if abort and abort():
                raise EngineError("aborted")
            if time.monotonic() > end:
                raise EngineError(f"{c.spec.name} is still loading after {c.spec.start_timeout_s}s")
            time.sleep(1)
        if c.state() != "ready":
            raise EngineError(f"{c.spec.name} went away while loading")

    def _start(self, c: ServerClient, abort: Callable[[], bool] | None) -> None:
        if c.state() == "other":
            raise EngineError(f"{c.base_url} serves another model than '{c.spec.model}', "
                              "and there is no command to stop it")
        if not c.can_start:
            raise EngineError(f"{c.spec.name} is not running at {c.base_url} and its "
                              "entry in config.toml has no 'start' command")
        c.start(abort)
        self._started(lambda s: s.add(c.spec.name))

    def release(self, model: str, next_model: str | None = None) -> None:
        """Free the GPUs, unless the next job wants the same model. A server
        that was already up when we came stays up."""
        self._states = (0.0, {})
        if next_model == model:
            return
        c = self.servers.get(model)
        if c is None:
            self.ollama.unload(model)
        elif model in self._started() and c.can_stop:
            c.stop()
            self._started(lambda s: s.discard(model))

    def gone(self, model: str) -> bool:
        """Has the model's server disappeared? (ollama restarts its own)"""
        c = self.servers.get(model)
        return c is not None and c.state() == "down"

    # ------------------------------------------------------------ lists

    def server_rows(self) -> list[dict[str, Any]]:
        """The servers' models, shaped like the ollama rows of /api/models."""
        states = self.states()
        rows = []
        for name, c in self.servers.items():
            s = c.spec
            live = c.show() if states[name] == "ready" else {}
            engine = live.get("engine") or c.engine
            rows.append({
                "name": name, "aliases": [name], "shared_with": [], "modified_at": "",
                "size_gb": live.get("size_gb") or s.size_gb,
                "parameter_size": live.get("parameter_size") or s.params,
                "quant": live.get("quantization_level") or s.quant,
                "family": s.family,
                "engine": engine,
                "engine_version": live.get("engine_version") or "",
                "context_length": live.get("context_length") or s.num_ctx or None,
                "state": states[name],
                "can_start": c.can_start,
                "url": c.base_url,
            })
        return rows


def runnable(row: dict[str, Any]) -> bool:
    return row.get("engine") == "ollama" or row["state"] == "ready" or row["can_start"]


__all__ = ["Client", "EngineError", "Engines", "registry_name", "runnable"]
