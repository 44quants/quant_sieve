# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Delete a model: from its engine, from the disk and from all results.

plan() says what would go and what stays; nothing is changed. remove() does it,
the results last, so that a failure on the way leaves them in place.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .. import config
from ..db import DB
from .aliases import registry_name, tag_blob_sets
from .engines import Engines
from .servers import ServerClient
from .stream import EngineError

_MODEL_FILE = re.compile(r"\.(gguf|basalt|safetensors)$", re.I)
_PART = re.compile(r"-\d{5}-of-(\d{5})(?=\.gguf$)", re.I)
_RUN_TAG = re.compile(r"-qs\d+k(?=:)")          # OllamaClient.agent_endpoint's


class CannotRemove(Exception):
    """With a reason to show; nothing has been deleted."""


@dataclass
class Plan:
    name: str                       # what the results are listed under
    engine: str = ""                # "" when only results are left
    tags: list[str] = field(default_factory=list)            # in ollama
    size_gb: float = 0.0            # of the ollama weights
    weights_kept_for: list[str] = field(default_factory=list)
    config_entry: bool = False
    files: list[dict[str, Any]] = field(default_factory=list)   # path, size_gb, used_by
    stored_as: list[str] = field(default_factory=list)       # names in the database
    results: dict[str, int] = field(default_factory=dict)    # runs, cases, notes
    busy: str = ""                  # why it cannot be deleted now

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _files_of(c: ServerClient, db: DB) -> list[Path]:
    """The model files of a server: those its entry lists, those in its start
    command, and the one it reported when it ran."""
    found = [Path(f).expanduser() for f in c.spec.files]
    try:
        words = shlex.split(c.spec.start)
    except ValueError:
        words = []
    guesses = [w.rpartition("=")[2] if w.startswith("-") else w for w in words]
    guesses.append(db.latest_model_meta(c.spec.name).get("model_path") or "")
    found += [Path(g).expanduser() for g in guesses if _MODEL_FILE.search(g)]
    out: list[Path] = []
    for p in found:
        if not p.is_absolute() or not p.is_file():
            continue
        parts = [p]
        if m := _PART.search(p.name):
            head, tail = p.name[:m.start()], p.name[m.end():]
            parts = [q for q in sorted(p.parent.iterdir())
                     if (n := _PART.search(q.name)) and n[1] == m[1]
                     and (q.name[:n.start()], q.name[n.end():]) == (head, tail)]
        out += [q for q in parts if q not in out]
    return out


def _tags_of(name: str, models: list[dict], url: str) -> tuple[set[str], set[str], dict[str, frozenset[str]]]:
    """-> (tags of this model, names of its results, blobs of every tag).
    Tags with the same weights are one model here, whatever they are called."""
    blobs = tag_blob_sets(url)
    names, tags = {registry_name(name)}, {name} & set(blobs)
    while True:
        more = {t for t, b in blobs.items()
                if registry_name(t) in names or (b and any(b == blobs[x] for x in tags))}
        if more <= tags:
            break
        tags |= more
        names |= {registry_name(t) for t in tags}
    tags |= {m["name"] for m in models if _RUN_TAG.search(m["name"])
             and _RUN_TAG.sub("", m["name"]) in tags}
    return tags, names, blobs


def plan(engines: Engines, db: DB, name: str) -> Plan:
    server = engines.server(name)
    kept = db.names_kept()
    if server is None and ":" not in name and name not in kept:
        name += ":latest"                       # as ollama reads it
    p = Plan(name=name)
    names = {name}
    if server is not None:
        p.engine, p.config_entry = server.engine, True
        if server.spec.local:
            users = {n: {f.resolve() for f in _files_of(c, db)}
                     for n, c in engines.servers.items() if n != name}
            p.files = [{"path": str(f), "size_gb": round(f.stat().st_size / 1e9, 1),
                        "used_by": sorted(n for n, fs in users.items() if f.resolve() in fs)}
                       for f in _files_of(server, db)]
            if server.state() in ("ready", "loading") and not server.can_stop:
                p.busy = f"its server is running at {server.base_url}; stop it first"
    else:
        try:
            models = engines.ollama.list_models()
        except Exception as e:
            raise CannotRemove(f"ollama does not answer, so nobody knows whether it has this model: {e}")
        tags, names, blobs = _tags_of(name, models, engines.ollama.base_url)
        if tags:
            p.engine, p.tags = "ollama", sorted(tags)
            p.size_gb = round(max(m.get("size") or 0 for m in models if m["name"] in tags) / 1e9, 1)
            mine = frozenset().union(*(blobs.get(t, frozenset()) for t in tags))
            p.weights_kept_for = sorted(t for t, b in blobs.items() if t not in tags and b & mine)
        names -= set(engines.servers)            # a server of that name keeps its results
        p.name = registry_name(name)
    p.stored_as = sorted(k for k in kept if registry_name(k) in names or k in names)
    p.results = db.count_about(p.stored_as)
    if not p.engine and not p.stored_as:
        raise KeyError(name)
    if db.open_runs(p.stored_as):
        p.busy = "a run of this model is queued or running; stop it first"
    return p


def remove(engines: Engines, db: DB, p: Plan, files: bool = True) -> list[str]:
    """Carry out a plan. -> what could not be deleted, usually nothing"""
    if p.busy:
        raise CannotRemove(p.busy)
    left: list[str] = []
    if p.tags:
        loaded = set(engines.ollama.ps())
        for t in p.tags:
            if t in loaded:
                engines.ollama.unload(t)
            engines.ollama.delete(t)
        still = {m["name"] for m in engines.ollama.list_models()} & set(p.tags)
        if still:
            raise CannotRemove(f"ollama did not delete {', '.join(sorted(still))}")
    if p.config_entry:
        c = engines.servers[p.name]
        if c.spec.local and c.state() in ("ready", "loading"):
            c.stop()
            if c.state() in ("ready", "loading"):
                raise CannotRemove(f"the server at {c.base_url} did not stop")
        try:
            config.remove_server(p.name)
        except config.ConfigError as e:
            raise CannotRemove(str(e))
        engines.forget(p.name)
        for f in p.files if files else []:
            if f["used_by"]:
                continue
            path = Path(f["path"])
            try:
                real = path.resolve()            # a link into a download cache
                path.unlink()
                real.unlink(missing_ok=True)
            except OSError as e:
                left.append(f"{path}: {e.strerror}")
    if p.stored_as:
        db.delete_results(p.stored_as)
    return left


__all__ = ["CannotRemove", "EngineError", "Plan", "plan", "remove"]
