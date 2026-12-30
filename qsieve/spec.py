# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Test specification: loading, validation and rendering of YAML test definitions.

Tests are plain YAML — the filesystem is the source of truth, never the DB.

Two on-disk forms are supported:

  tests/<id>.yaml              single-file test (prompt-based)
  tests/<id>/test.yaml         test with assets (workspace/, verify scripts, docs)

Grader kinds (all deterministic except 'manual', which creates a human
review task in the UI):

  exact, last_line, contains, regex, json, numeric, verify_script,
  manual, multi

Cases may declare `params` — seeded template variables rendered into the
prompt at run time (anti-contamination: fresh numbers every run). Rendered
prompts and params are stored with results for reproducibility.
"""

from __future__ import annotations

import ast
import re
import string
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

GRADER_KINDS = {"exact", "last_line", "contains", "regex", "json", "numeric", "verify_script", "manual", "multi"}
RUNNERS = {"chat", "opencode"}
_RUNNER_ALIASES = {"ollama": "chat"}     # its name when ollama was the only engine
ID_RE = re.compile(r"^[a-z0-9][a-z0-9\-_.]{0,63}$")

DEFAULTS = {
    "temperature": 0.0,
    "seed": 42,
    "num_ctx": 8192,
    "timeout_s": 900,
    "keep_alive": "10m",
}


class SpecError(Exception):
    pass


@dataclass
class ParamSpec:
    name: str
    type: str  # "int" | "float" | "choice"
    min: float | None = None
    max: float | None = None
    options: list[Any] = field(default_factory=list)


@dataclass
class GraderSpec:
    kind: str
    options: dict[str, Any] = field(default_factory=dict)
    graders: list["GraderSpec"] = field(default_factory=list)  # for kind=multi


@dataclass
class CaseSpec:
    id: str
    prompt: str
    system: str | None
    params: list[ParamSpec]
    grader: GraderSpec
    weight: float
    timeout_s: int | None = None
    workspace_files: dict[str, str] = field(default_factory=dict)  # inline files for opencode


@dataclass
class TestSpec:
    id: str
    name: str
    description: str
    version: int
    category: str
    tags: list[str]
    labels: dict[str, list[str]]
    runner: str
    defaults: dict[str, Any]
    cases: list[CaseSpec]
    weight: float
    path: Path          # file the spec was loaded from
    base_dir: Path      # dir for resolving assets (test dir, or file's parent)

    @property
    def workspace_dir(self) -> Path | None:
        """Shared workspace assets — only for directory-form tests."""
        if self.path.name == "test.yaml":
            d = self.base_dir / "workspace"
            if d.is_dir():
                return d
        return None


# ---------------------------------------------------------------- loading

def _err(errors: list[str], where: str, msg: str) -> None:
    errors.append(f"{where}: {msg}")


def _parse_params(raw: Any, errors: list[str], where: str) -> list[ParamSpec]:
    out: list[ParamSpec] = []
    if raw is None:
        return out
    if not isinstance(raw, dict):
        _err(errors, where, "params must be a mapping of name -> spec")
        return out
    for name, spec in raw.items():
        if not isinstance(spec, dict) or "type" not in spec:
            _err(errors, where, f"param '{name}' must define type: int|float|choice")
            continue
        t = spec["type"]
        if t in ("int", "float"):
            if "min" not in spec or "max" not in spec:
                _err(errors, where, f"param '{name}' ({t}) needs min and max")
                continue
            out.append(ParamSpec(name=name, type=t, min=spec["min"], max=spec["max"]))
        elif t == "choice":
            opts = spec.get("options")
            if not opts:
                _err(errors, where, f"param '{name}' (choice) needs non-empty options")
                continue
            out.append(ParamSpec(name=name, type=t, options=list(opts)))
        else:
            _err(errors, where, f"param '{name}': unknown type '{t}'")
    return out


# Option keys each grader kind actually reads — anything else is a typo
# that would silently no-op. `weight` is valid in every kind (multi reads it).
_GRADER_KNOWN_OPTS: dict[str, set[str]] = {
    "exact": {"expected", "ignore_case", "strip", "normalize_ws", "weight"},
    "last_line": {"ends", "expected", "pattern", "ignore_case", "normalize_ws", "weight"},
    "contains": {"terms", "ignore_case", "require_all", "forbidden",
                 "forbidden_zero", "weight"},
    "regex": {"pattern", "ignore_case", "dotall", "multiline", "full", "weight"},
    "json": {"required", "fields", "type", "weight"},
    "numeric": {"expected", "expr", "abs_tolerance", "rel_tolerance",
                "strip_parens", "weight"},
    "verify_script": {"script", "command", "timeout_s", "diagnose_timeout", "weight"},
    "manual": {"rubric", "reference", "weight"},
    "multi": {"weight"},
}


def _check_grader_opts(kind: str, opts: dict[str, Any],
                       errors: list[str], where: str) -> None:
    """Catch grader specs that would silently free-pass or never grade."""
    for key in opts:
        if key not in _GRADER_KNOWN_OPTS.get(kind, set()):
            _err(errors, where, f"unknown {kind} grader option '{key}'")
    if kind == "exact" and "expected" not in opts:
        _err(errors, where, "exact grader requires 'expected'")
    elif kind == "last_line" and "expected" not in opts and "pattern" not in opts:
        _err(errors, where, "last_line grader requires 'expected' or 'pattern'")
    elif kind == "contains":
        if "terms" in opts and not isinstance(opts["terms"], list):
            _err(errors, where, "contains 'terms' must be a list — a bare string matches letters")
        if "forbidden" in opts and not isinstance(opts["forbidden"], list):
            _err(errors, where, "contains 'forbidden' must be a list")
        if not opts.get("terms") and not opts.get("forbidden"):
            _err(errors, where, "contains grader needs 'terms' or 'forbidden' — empty scores 1.0")
    elif kind == "regex" and "pattern" not in opts:
        _err(errors, where, "regex grader requires 'pattern' — default '.*' matches everything")
    elif kind == "json":
        if "required" in opts and not isinstance(opts["required"], list):
            _err(errors, where, "json 'required' must be a list of keys")
        if "fields" in opts and not isinstance(opts["fields"], dict):
            _err(errors, where, "json 'fields' must be a mapping")
    elif kind == "numeric" and "expected" not in opts and "expr" not in opts:
        _err(errors, where, "numeric grader requires 'expected' or 'expr'")
    elif kind == "verify_script":
        if not opts.get("script") and not opts.get("command"):
            _err(errors, where, "verify_script grader requires 'script' or 'command'")
        if not isinstance(opts.get("diagnose_timeout", False), bool):
            _err(errors, where, "diagnose_timeout must be a boolean")
    if kind in ("regex", "last_line") and "pattern" in opts:
        try:
            re.compile(str(opts["pattern"]))
        except re.error as e:
            _err(errors, where, f"'pattern' is not a valid regular expression: {e}")


def _parse_grader(raw: Any, errors: list[str], where: str) -> GraderSpec | None:
    if not isinstance(raw, dict) or "kind" not in raw:
        _err(errors, where, "grader must be a mapping with 'kind'")
        return None
    kind = raw["kind"]
    if kind not in GRADER_KINDS:
        _err(errors, where, f"unknown grader kind '{kind}' (known: {sorted(GRADER_KINDS)})")
        return None
    opts = {k: v for k, v in raw.items() if k not in ("kind", "graders")}
    _check_grader_opts(kind, opts, errors, where)
    subs: list[GraderSpec] = []
    if kind == "multi":
        raw_subs = raw.get("graders")
        if not isinstance(raw_subs, list) or not raw_subs:
            _err(errors, where, "multi grader needs non-empty 'graders' list")
            return None
        for i, sub in enumerate(raw_subs):
            g = _parse_grader(sub, errors, f"{where}.graders[{i}]")
            if g is not None:
                subs.append(g)
    if kind == "manual" and not opts.get("rubric"):
        _err(errors, where, "manual grader requires 'rubric' text for the reviewer")
    return GraderSpec(kind=kind, options=opts, graders=subs)


LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
NONE_LABEL = "_none"  # pseudo-value: matches tests lacking the key


def _parse_labels(raw: Any, errors: list[str]) -> dict[str, list[str]]:
    """labels: {key: value | [values]} → {key: [values]}, normalized lowercase."""
    out: dict[str, list[str]] = {}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        _err(errors, "labels", "must be a mapping of key -> value or list")
        return out
    for k, v in raw.items():
        key = str(k).strip().lower()
        if not LABEL_RE.match(key):
            _err(errors, "labels", f"key '{k}' must match {LABEL_RE.pattern}")
            continue
        vals = v if isinstance(v, list) else [v]
        seen: list[str] = []
        for x in vals:
            s = str(x).strip().lower()
            if not s:
                continue
            if not LABEL_RE.match(s):
                _err(errors, "labels", f"value '{x}' for '{key}' must match {LABEL_RE.pattern}")
                continue
            if s not in seen:
                seen.append(s)
        if seen:
            out[key] = seen
    return out


def parse_label_selector(raw: str | None) -> dict[str, set[str]]:
    """'origin:ai,domain:linguistics' → {origin: {ai}, domain: {linguistics}}.

    Bare 'key' means "has this key" (any value); 'key:_none' means "lacks it".
    """
    sel: dict[str, set[str]] = {}
    for term in (raw or "").split(","):
        term = term.strip().lower()
        if not term:
            continue
        key, _, val = term.partition(":")
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        sel.setdefault(key, set()).add(val if val else "*")
    return sel


def matches_labels(labels: dict[str, list[str]], sel: dict[str, set[str]]) -> bool:
    """AND across keys, OR within a key's values. '*' = key present."""
    for key, vals in sel.items():
        have = set(labels.get(key) or [])
        ok = any(v == "*" and have or v == NONE_LABEL and not have or v in have
                 for v in vals)
        if not ok:
            return False
    return True


def load_test_file(path: Path) -> tuple[TestSpec | None, list[str]]:
    """Load and validate a single YAML test file. Returns (spec, errors)."""
    errors: list[str] = []
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as e:
        return None, [f"{path.name}: YAML parse error: {e}"]
    if not isinstance(doc, dict):
        return None, [f"{path.name}: top level must be a mapping"]

    tid = doc.get("id") or path.stem
    if not ID_RE.match(str(tid)):
        _err(errors, "id", f"'{tid}' must match {ID_RE.pattern}")
    runner = doc.get("runner", "chat")
    runner = _RUNNER_ALIASES.get(runner, runner) if isinstance(runner, str) else runner
    if runner not in RUNNERS:
        _err(errors, "runner", f"must be one of {sorted(RUNNERS)}")

    defaults = dict(DEFAULTS)
    raw_defaults = doc.get("defaults") or {}
    if not isinstance(raw_defaults, dict):
        _err(errors, "defaults", "must be a mapping")
        raw_defaults = {}
    defaults.update(raw_defaults)

    base_dir = path.parent

    def num(raw: Any, default: Any, kind: type, where: str) -> Any:
        """A bad number is an error in this file, not a crash of every page."""
        if raw is None:
            return default
        try:
            if isinstance(raw, bool):
                raise ValueError
            return kind(raw)
        except (TypeError, ValueError):
            _err(errors, where, f"expected a number, got {raw!r}")
            return default

    for key, kind in (("temperature", float), ("seed", int), ("num_ctx", int),
                      ("timeout_s", int)):
        defaults[key] = num(defaults.get(key), DEFAULTS[key], kind, f"defaults.{key}")
    cases: list[CaseSpec] = []
    raw_cases = doc.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        _err(errors, "cases", "test needs at least one case")
        raw_cases = []

    seen_case_ids: set[str] = set()
    for i, rc in enumerate(raw_cases):
        where = f"cases[{i}]"
        if not isinstance(rc, dict):
            _err(errors, where, "case must be a mapping")
            continue
        cid = str(rc.get("id") or f"case-{i + 1}")
        if cid in seen_case_ids:
            _err(errors, where, f"duplicate case id '{cid}'")
        seen_case_ids.add(cid)

        prompt = rc.get("prompt")
        prompt_file = rc.get("prompt_file")
        if prompt is None and prompt_file:
            pf = (base_dir / prompt_file).resolve()
            if not pf.is_relative_to(base_dir.resolve()):
                _err(errors, where, f"prompt_file '{prompt_file}' escapes the test directory")
            elif pf.is_file():
                prompt = pf.read_text(encoding="utf-8")
            else:
                _err(errors, where, f"prompt_file '{prompt_file}' not found")
        if not prompt:
            _err(errors, where, "case needs 'prompt' or 'prompt_file'")
            prompt = ""

        params = _parse_params(rc.get("params"), errors, where)
        grader = _parse_grader(rc.get("grader"), errors, where)

        # inline workspace files for opencode tests
        ws_files: dict[str, str] = {}
        raw_ws = rc.get("workspace")
        if isinstance(raw_ws, dict):
            for fname, content in raw_ws.items():
                fname = str(fname)
                fp = Path(fname)
                if fp.is_absolute() or ".." in fp.parts:
                    _err(errors, where, f"workspace file '{fname}' must be a relative path inside the workspace")
                    continue
                ws_files[fname] = str(content)

        if grader is None:
            grader = GraderSpec(kind="manual", options={"rubric": "Review manually."})
        cases.append(
            CaseSpec(
                id=cid,
                prompt=str(prompt),
                system=rc.get("system"),
                params=params,
                grader=grader,
                weight=num(rc.get("weight"), 1.0, float, f"{where}.weight"),
                timeout_s=num(rc.get("timeout_s"), None, int, f"{where}.timeout_s"),
                workspace_files=ws_files,
            )
        )

    raw_tags = doc.get("tags") or []
    if not isinstance(raw_tags, list):
        _err(errors, "tags", "must be a list")
        raw_tags = []
    scoring = doc.get("scoring") or {}
    if not isinstance(scoring, dict):
        _err(errors, "scoring", "must be a mapping")
        scoring = {}
    spec = TestSpec(
        id=str(tid),
        name=str(doc.get("name") or tid),
        description=str(doc.get("description") or ""),
        version=num(doc.get("version"), 1, int, "version"),
        category=str(doc.get("category") or "general"),
        tags=[str(t) for t in raw_tags],
        labels=_parse_labels(doc.get("labels"), errors),
        runner=runner,
        defaults=defaults,
        cases=cases,
        weight=num(scoring.get("weight"), 1.0, float, "scoring.weight"),
        path=path.resolve(),
        base_dir=path.parent.resolve(),
    )
    return spec, errors


def case_weights(tests: dict[str, TestSpec]) -> dict[tuple[str, str], float]:
    """What each case counts for in its test's score."""
    return {(t.id, c.id): c.weight for t in tests.values() for c in t.cases}


def discover_test_files(dirs: list[Path]) -> list[Path]:
    files: list[Path] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*.yaml")) + sorted(d.rglob("*.yml")):
            if p.name.startswith("_"):
                continue
            # a directory test owns its folder: YAML in its workspace is
            # material for the agent, not another test
            if any((a / "test.yaml").is_file() for a in p.parents
                   if a != p.parent and a.is_relative_to(d) and a != d):
                continue
            if p.name != "test.yaml" and p.parent != d and (p.parent / "test.yaml").is_file():
                continue
            files.append(p)
    return files


_cache: dict[Path, tuple[tuple, tuple[TestSpec | None, list[str]]]] = {}


def _load_cached(path: Path) -> tuple[TestSpec | None, list[str]]:
    """load_test_file, but parse again only when the file has changed: every
    page load lists all tests, and YAML parsing is the slow part."""
    try:
        st = path.stat()
    except OSError as e:
        return None, [f"{path.name}: {e.strerror}"]
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    result = load_test_file(path)
    # A prompt_file can change without its YAML changing, so don't keep those.
    if "prompt_file" not in path.read_text(encoding="utf-8", errors="replace"):
        _cache[path] = (key, result)
    return result


def load_all(dirs: list[Path]) -> tuple[dict[str, TestSpec], list[str]]:
    """Load all tests; first directory wins on id conflict. Returns (tests, errors)."""
    tests: dict[str, TestSpec] = {}
    errors: list[str] = []
    for path in discover_test_files(dirs):
        spec, errs = _load_cached(path)
        errors.extend(errs)
        if spec is None:
            continue
        if spec.id in tests:
            continue  # earlier dir has priority
        tests[spec.id] = spec
    return tests, errors


def match_tests(tests: dict[str, TestSpec], patterns: list[str]) -> list[TestSpec]:
    """Match test ids against glob patterns (or exact ids)."""
    import fnmatch

    if not patterns:
        return list(tests.values())
    out: list[TestSpec] = []
    for pat in patterns:
        hit = [t for tid, t in tests.items() if fnmatch.fnmatch(tid, pat)]
        if not hit and pat in tests:
            hit = [tests[pat]]
        out.extend(t for t in hit if t not in out)
    return out


# ---------------------------------------------------------------- rendering

class _StrictFormatter(string.Formatter):
    def get_value(self, key, args, kwargs):
        if isinstance(key, str):
            return kwargs[key]
        return super().get_value(key, args, kwargs)


def sample_params(params: list[ParamSpec], rng) -> dict[str, Any]:
    vals: dict[str, Any] = {}
    for p in params:
        if p.type == "int":
            vals[p.name] = rng.randint(int(p.min), int(p.max))
        elif p.type == "float":
            vals[p.name] = round(rng.uniform(p.min, p.max), 2)
        elif p.type == "choice":
            vals[p.name] = rng.choice(p.options)
    return vals


def render_prompt(template: str, params: dict[str, Any]) -> str:
    if not params:
        return template
    try:
        return _StrictFormatter().format(template, **params)
    except (KeyError, IndexError):
        return template


def safe_eval_expr(expr: str, params: dict[str, Any]) -> float:
    """Evaluate a numeric expression over case params (for numeric graders)."""
    allowed = {k: v for k, v in params.items() if isinstance(v, (int, float))}
    tree = ast.parse(expr, mode="eval")

    def walk(node):
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in allowed:
                raise SpecError(f"unknown name '{node.id}' in expr '{expr}'")
            return float(allowed[node.id])
        if isinstance(node, ast.BinOp):
            l, r = walk(node.left), walk(node.right)
            op = {
                ast.Add: lambda a, b: a + b,
                ast.Sub: lambda a, b: a - b,
                ast.Mult: lambda a, b: a * b,
                ast.Div: lambda a, b: a / b,
                ast.FloorDiv: lambda a, b: a // b,
                ast.Mod: lambda a, b: a % b,
                ast.Pow: lambda a, b: a**b,
            }.get(type(node.op))
            if op is None:
                raise SpecError(f"unsupported operator in expr '{expr}'")
            return op(l, r)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            v = walk(node.operand)
            return v if isinstance(node.op, ast.UAdd) else -v
        raise SpecError(f"unsupported expression: '{expr}'")

    return float(walk(tree))
