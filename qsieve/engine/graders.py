# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deterministic graders + manual-review routing.

Every grader returns a GradeResult:
  score in [0,1]  -> auto-scored
  score None      -> needs human review (kind=manual, or multi containing manual)

verify_script runs an external script inside the case workspace — it is the
primary grader for OpenCode agentic tests (pytest exits 0, output matches...).
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..spec import GraderSpec, safe_eval_expr
from . import sandbox

# numbers: integers/decimals, optional thousand separators ("1 000", "1,000",
# and the no-break spaces Polish typography uses).
# `\s` must NOT appear inside — it would merge "2\n\n2" into one bad token.
_NUM_RE = re.compile(
    r"[-\u2212]?\d{1,3}(?:[ \u00a0\u202f,]\d{3})+(?!\d)(?:[.,]\d+)?|[-\u2212]?\d+(?:[.,]\d+)?")
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)
_JSON_ARR_RE = re.compile(r"\[.*\]", re.DOTALL)


@dataclass
class GradeContext:
    workspace: Path | None = None          # dir the verify_script runs in
    test_dir: Path | None = None           # for resolving script paths
    case_id: str = ""
    timeout_s: int = 120
    allow_unsandboxed: bool = False
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class GradeResult:
    score: float | None
    needs_review: bool = False
    detail: dict[str, Any] = field(default_factory=dict)


def grader_needs_review(grader: GraderSpec) -> bool:
    if grader.kind == "manual":
        return True
    return any(grader_needs_review(g) for g in grader.graders)


def grade(grader: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    fn = _GRADERS.get(grader.kind)
    if fn is None:
        return GradeResult(score=None, needs_review=True, detail={"error": f"unknown grader {grader.kind}"})
    try:
        return fn(grader, response, ctx)
    except Exception as e:
        return GradeResult(score=None, needs_review=True, detail={"error": f"grader crashed: {e}"})


# ---------------------------------------------------------------- helpers

def _norm(s: str, ignore_case: bool, strip: bool, norm_ws: bool) -> str:
    if strip:
        s = s.strip()
    if norm_ws:
        s = re.sub(r"\s+", " ", s)
    if ignore_case:
        s = s.casefold()
    return s


def _readings(token: str) -> list[float]:
    """What a number token can mean, likeliest first. "1,234" is 1.234 to a
    Pole and 1234 to an American; the prompt's language does not say which, so
    the grader accepts either."""
    t = re.sub(r"[ \u00a0\u202f]", "", token).replace("\u2212", "-")
    if "," not in t:
        forms = [t]
    elif t.count(",") > 1 or "." in t:
        forms = [t.replace(",", "")]           # only thousands can repeat
    elif re.fullmatch(r"-?[1-9]\d{0,2},\d{3}", t):
        forms = [t.replace(",", "."), t.replace(",", "")]
    else:
        forms = [t.replace(",", ".")]
    out = []
    for f in forms:
        try:
            out.append(float(f))
        except ValueError:
            pass
    return out


def _extract_numbers(text: str) -> list[list[float]]:
    """Every number in the text, each as its possible readings."""
    return [r for m in _NUM_RE.finditer(text) if (r := _readings(m.group(0)))]


def _extract_json(text: str) -> Any | None:
    text = text.strip()
    # code fence first
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    candidates = [fence.group(1)] if fence else []
    candidates.append(text)
    mobj = _JSON_OBJ_RE.search(text)
    marr = _JSON_ARR_RE.search(text)
    if mobj:
        candidates.append(mobj.group(0))
    if marr:
        candidates.append(marr.group(0))
    for c in candidates:
        try:
            return json.loads(c)
        except (json.JSONDecodeError, TypeError):
            continue
    return None


# ---------------------------------------------------------------- graders

def _g_exact(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    o = g.options
    ic, st, nw = bool(o.get("ignore_case", True)), bool(o.get("strip", True)), bool(o.get("normalize_ws", True))
    expected = str(o.get("expected", ""))
    got_n, exp_n = _norm(response, ic, st, nw), _norm(expected, ic, st, nw)
    ok = got_n == exp_n
    return GradeResult(score=1.0 if ok else 0.0, detail={"expected": expected, "match": ok})


_ANSWER_PREFIX_RE = re.compile(r"^(answer|odpowiedź|wynik)\s*[:.\-–]\s*", re.IGNORECASE)


def _last_significant_line(response: str) -> str:
    lines = [l.strip() for l in response.strip().splitlines() if l.strip()]
    if not lines:
        return ""
    # bold/italic/code marks are formatting, not part of the answer
    last = re.sub(r"\*+|`+|(?<!\w)_+|_+(?!\w)", "", lines[-1]).strip()
    last = _ANSWER_PREFIX_RE.sub("", last)
    return last.strip().rstrip(".!?,;:»”’'\"").strip()


def _g_last_line(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    """Grade the last non-empty line — models may reason first, but the
    final line must be the answer (word or regex pattern)."""
    o = g.options
    got = _last_significant_line(response)
    # `ends`: the line may lead up to the answer ("The plural is: cats").
    # For tests of knowledge, where the wrapping is not what is measured.
    lead = r"(?:.*[^\w])?" if o.get("ends") else ""
    if "pattern" in o:
        flags = re.IGNORECASE if o.get("ignore_case", True) else 0
        ok = bool(re.fullmatch(f"{lead}(?:{o['pattern']})", got, flags))
        return GradeResult(score=1.0 if ok else 0.0,
                           detail={"expected_pattern": o["pattern"], "last_line": got, "match": ok})
    ic, st, nw = bool(o.get("ignore_case", True)), True, bool(o.get("normalize_ws", True))
    expected = str(o.get("expected", ""))
    ok = bool(re.fullmatch(lead + re.escape(_norm(expected, ic, st, nw)), _norm(got, ic, st, nw)))
    return GradeResult(score=1.0 if ok else 0.0,
                       detail={"expected": expected, "last_line": got, "match": ok})


def _g_contains(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    o = g.options
    terms = [str(t) for t in o.get("terms", [])]
    ic = bool(o.get("ignore_case", True))
    require_all = bool(o.get("require_all", False))
    banned = [str(t) for t in o.get("forbidden", [])]
    hay = response.casefold() if ic else response
    hits = [t for t in terms if (t.casefold() if ic else t) in hay]
    bad = [t for t in banned if (t.casefold() if ic else t) in hay]
    frac = len(hits) / len(terms) if terms else 1.0
    score = frac
    if require_all:
        score = 1.0 if len(hits) == len(terms) else 0.0
    if bad:
        score *= 0.0 if bool(o.get("forbidden_zero", True)) else 1.0
    return GradeResult(score=round(score, 4), detail={"terms": terms, "found": hits, "forbidden_hit": bad})


def _g_regex(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    o = g.options
    pattern = str(o.get("pattern", ".*"))
    flags = re.IGNORECASE if o.get("ignore_case", True) else 0
    flags |= re.DOTALL if o.get("dotall", False) else 0
    flags |= re.MULTILINE if o.get("multiline", False) else 0
    rx = re.compile(pattern, flags)
    ok = bool(rx.fullmatch(response.strip()) if o.get("full") else rx.search(response))
    return GradeResult(score=1.0 if ok else 0.0, detail={"pattern": pattern, "match": ok})


def _g_json(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    o = g.options
    data = _extract_json(response)
    if data is None:
        return GradeResult(score=0.0, detail={"error": "no JSON found in response"})
    checks: list[bool] = []
    required = [str(k) for k in o.get("required", [])]
    if required:
        if isinstance(data, dict):
            checks.extend(k in data for k in required)
        else:
            checks = [False] * len(required)
    fields = o.get("fields", {}) or {}
    if isinstance(fields, dict):
        for k, want in fields.items():
            got = data.get(k) if isinstance(data, dict) else None
            checks.append(got == want)
    is_type = o.get("type")
    if is_type == "object":
        checks.append(isinstance(data, dict))
    elif is_type == "array":
        checks.append(isinstance(data, list))
    score = sum(checks) / len(checks) if checks else 1.0
    return GradeResult(score=round(score, 4), detail={"parsed": data, "checks_passed": sum(checks), "checks_total": len(checks)})


_PAREN_RE = re.compile(r"\([^()]*\)")


def _g_numeric(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    o = g.options
    if "expr" in o:
        expected = safe_eval_expr(str(o["expr"]), ctx.params)
    elif "expected" in o:
        expected = float(o["expected"])
    else:
        return GradeResult(score=None, needs_review=True, detail={"error": "numeric grader needs 'expected' or 'expr'"})
    text = _PAREN_RE.sub(" ", response) if o.get("strip_parens", True) else response
    nums = _extract_numbers(text)
    if not nums:
        return GradeResult(score=0.0, detail={"expected": expected, "found": None})
    readings = nums[-1]  # last number in the response is the answer
    abs_tol = o.get("abs_tolerance")
    rel_tol = float(o.get("rel_tolerance", 0.01))
    tol = abs_tol if abs_tol is not None else abs(expected) * rel_tol
    got = min(readings, key=lambda v: abs(v - expected))
    ok = abs(got - expected) <= max(float(tol), 1e-9)
    return GradeResult(score=1.0 if ok else 0.0, detail={"expected": expected, "found": got, "tolerance": tol})


def _g_verify_script(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    o = g.options
    if ctx.workspace is None:
        with tempfile.TemporaryDirectory(prefix="qsieve-verify-") as tmp:
            return _g_verify_script(g, response, replace(ctx, workspace=Path(tmp).resolve()))
    workdir = ctx.workspace
    env = sandbox.clean_env()
    env["QSIEVE_WORKSPACE"] = str(workdir)
    env["QSIEVE_CASE_ID"] = ctx.case_id
    env["QSIEVE_PARAMS_JSON"] = json.dumps(ctx.params)
    if ctx.test_dir:
        env["QSIEVE_TEST_DIR"] = str(ctx.test_dir)
    resp_file = Path(workdir) / ".qsieve_response.txt"
    resp_file.write_text(response, encoding="utf-8")
    env["QSIEVE_RESPONSE_FILE"] = str(resp_file)

    script = o.get("script")
    command = o.get("command")
    if script:
        sp = (ctx.test_dir or Path(".")) / str(script)
        if not sp.is_file():
            return GradeResult(score=None, needs_review=True, detail={"error": f"verify script '{script}' not found"})
        cmd = ["bash", str(sp)]
    elif command:
        cmd = ["bash", "-c", str(command)]
    else:
        return GradeResult(score=None, needs_review=True, detail={"error": "verify_script needs 'script' or 'command'"})

    # The script runs what the model wrote, so it gets the agent's sandbox too,
    # minus the network.
    if sandbox.available():
        cmd = sandbox.wrap(cmd, workdir, network=False,
                           readable=[ctx.test_dir] if ctx.test_dir else [])
    elif not ctx.allow_unsandboxed:
        return GradeResult(score=None, needs_review=True, detail={"error": sandbox.MISSING})
    try:
        proc = subprocess.run(
            cmd, cwd=workdir, env=env, capture_output=True, text=True,
            errors="replace", stdin=subprocess.DEVNULL,
            timeout=int(o.get("timeout_s", ctx.timeout_s)),
        )
    except subprocess.TimeoutExpired:
        return GradeResult(score=0.0, detail={"error": "verify script timed out"})

    detail = {"exit_code": proc.returncode, "stdout": proc.stdout[-4000:], "stderr": proc.stderr[-4000:]}
    m = re.search(r"SCORE\s*=\s*([0-9]*\.?[0-9]+)", proc.stdout)
    if m:
        score = max(0.0, min(1.0, float(m.group(1))))
        detail["score_source"] = "SCORE= line"
        return GradeResult(score=score, detail=detail)
    return GradeResult(score=1.0 if proc.returncode == 0 else 0.0, detail=detail)


def _g_manual(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    return GradeResult(
        score=None,
        needs_review=True,
        detail={"rubric": g.options.get("rubric", ""), "reference": g.options.get("reference", "")},
    )


def _g_multi(g: GraderSpec, response: str, ctx: GradeContext) -> GradeResult:
    results: list[GradeResult] = []
    weights: list[float] = []
    for sub in g.graders:
        results.append(grade(sub, response, ctx))
        weights.append(float(sub.options.get("weight", 1.0)))
    needs = any(r.needs_review for r in results)
    total_w = sum(w for w, r in zip(weights, results) if r.score is not None)
    auto = None
    if total_w > 0:
        auto = sum((r.score or 0.0) * w for w, r in zip(weights, results) if r.score is not None) / total_w
    return GradeResult(
        score=round(auto, 4) if auto is not None else None,
        needs_review=needs,
        detail={"subresults": [r.detail for r in results], "weights": weights},
    )


_GRADERS = {
    "exact": _g_exact,
    "last_line": _g_last_line,
    "contains": _g_contains,
    "regex": _g_regex,
    "json": _g_json,
    "numeric": _g_numeric,
    "verify_script": _g_verify_script,
    "manual": _g_manual,
    "multi": _g_multi,
}
