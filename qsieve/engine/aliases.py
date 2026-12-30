# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Canonical model identity.

Tags that share the exact same weight blobs (e.g. `qwen4-1m` vs a `qwen4-256k`
variant differing only in baked `num_ctx`) are one model for benchmarking —
results group under a single canonical name so history doesn't fragment.
The tag a launch picked is still used for inference and recorded in
run options as `launched_tag`.
"""

from __future__ import annotations

import re
from functools import lru_cache

import httpx

_BLOB_RE = re.compile(r"^FROM\s+\S*?/blobs/(sha256-\w+)", re.M)
_CTX_VARIANT_RE = re.compile(r"-qs\d+k:")   # runner-internal tags — never canonical
# context-window suffixes on the NAME part: qwen4-1m, qwen4-256k, foo-8k —
# NOT '-11b' (param count) or '-it' (variant flavor)
_CTX_NAME_SUFFIX = re.compile(r"(?:-\d+[kKmM])+(?=-|:|$)")


@lru_cache(maxsize=4096)
def registry_name(tag: str) -> str:
    """Registry-style identity: strip local context variants from the name
    part. 'qwen4-1m:35b-a3b-q4_K_M' -> 'qwen4:35b-a3b-q4_K_M'."""
    name, sep, t = tag.partition(":")
    name = _CTX_NAME_SUFFIX.sub("", name)
    return name + (sep + t if sep else "")


def tag_blob_sets(ollama_url: str) -> dict[str, frozenset[str]]:
    """Live ollama tag -> set of blob digests its Modelfile FROMs."""
    base = ollama_url.rstrip("/")
    try:
        tags = httpx.get(f"{base}/api/tags", timeout=15).json().get("models", [])
    except Exception:
        return {}
    out: dict[str, frozenset[str]] = {}
    for m in tags:
        name = m.get("name") or ""
        if not name or _CTX_VARIANT_RE.search(name):
            continue
        try:
            r = httpx.post(f"{base}/api/show", json={"name": name}, timeout=15)
            mf = r.json().get("modelfile", "") if r.status_code == 200 else ""
        except Exception:
            mf = ""
        out[name] = frozenset(_BLOB_RE.findall(mf))
    return out


def canonical_model(
    ollama_url: str,
    requested: str,
    models_with_results: set[str],
) -> str:
    """Display/canonical name for results — kept for old callers."""
    return resolve_model(ollama_url, requested, models_with_results)[0]


def resolve_model(
    ollama_url: str,
    requested: str,
    models_with_results: set[str],
) -> tuple[str, str]:
    """-> (canonical_display_name, real_tag_to_run).

    `requested` may be a real tag or a normalized/virtual registry name.
    Inference uses the real tag; results record the canonical name. An
    explicit real tag is honored for inference (its baked params may differ);
    a virtual name resolves to the best member (results > shortest)."""
    blobs = tag_blob_sets(ollama_url)
    if requested in blobs and blobs[requested]:
        mine = blobs[requested]
        run_tag = requested                      # user's concrete pick
    else:
        # virtual name or unreadable tag — find the group by normalized form
        cands = [n for n, b in blobs.items()
                 if b and registry_name(n) == requested]
        if not cands:
            return requested, requested
        cands.sort(key=lambda n: (n not in models_with_results, len(n), n))
        run_tag = cands[0]
        mine = blobs[run_tag]
    group = [n for n, b in blobs.items() if b and b == mine]
    if not group:
        return requested, run_tag
    group.sort(key=lambda n: (n not in models_with_results, len(n), n))
    return registry_name(group[0]), run_tag
