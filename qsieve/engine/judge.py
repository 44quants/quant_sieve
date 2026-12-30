# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""LLM-as-judge: a strong model scores cases flagged `needs_review`.

The judge's verdict is written through the same `score_human`/`human_note`
override path a human reviewer uses — `score_final = COALESCE(score_human,
score_auto)` — with the note prefixed `[judge <model>]` for provenance.
A human can still override afterwards; judges only resolve the queue.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..spec import TestSpec
from .engines import Client

JUDGE_PROMPT = """\
You are a strict, calibrated evaluator for an LLM benchmark. You are judging
one case where automated grading could not decide.

## Benchmark test
{test_name}

## Task given to the model
{prompt}

## The model's response
{response}
{rubric_block}{reference_block}
## Instructions
Score the response 0-100 against the rubric.
- 100 = fully correct / satisfies the rubric completely
- 50 = partially correct
- 0 = wrong, empty, or non-responsive
- If a reference answer exists, grade closeness to it; the wording may differ.
- Judge the response, not the reasoning length.

Output EXACTLY two lines, nothing else:
SCORE: <integer 0-100>
RATIONALE: <one or two sentences>
"""

_SCORE_RE = re.compile(r"SCORE:\s*(\d+(?:\.\d+)?)", re.I)
_RATIONALE_RE = re.compile(r"RATIONALE:\s*(.*)", re.I | re.S)


@dataclass
class JudgeVerdict:
    score: float | None
    rationale: str
    raw: str
    error: str | None = None


def build_judge_prompt(case: dict[str, Any], rubric: str = "",
                       reference: str = "", test_name: str = "") -> str:
    rubric_block = (f"\n## Scoring rubric\n{rubric}\n" if rubric
                    else "\n## Scoring rubric\nNo rubric provided — judge correctness and completeness.\n")
    reference_block = f"\n## Reference answer\n{reference}\n" if reference else ""
    return JUDGE_PROMPT.format(
        test_name=test_name or case.get("test_id", ""),
        prompt=(case.get("prompt_rendered") or "")[:12000],
        response=(case.get("response") or "")[:12000],
        rubric_block=rubric_block,
        reference_block=reference_block,
    )


def parse_verdict(text: str) -> JudgeVerdict:
    m = _SCORE_RE.search(text)
    r = _RATIONALE_RE.search(text)
    score = max(0.0, min(100.0, float(m.group(1)))) if m else None
    rationale = (r.group(1).strip() if r else text.strip())[:500]
    return JudgeVerdict(score=score, rationale=rationale, raw=text)


def grading_context(tests: dict[str, TestSpec], case: dict[str, Any]) -> tuple[str, str, str]:
    """(rubric, reference, test name) from the current spec: what a human
    reviewer sees, including rubrics nested in a multi grader."""
    t = tests.get(case["test_id"])
    if not t:
        return "", "", case["test_id"]
    rubric = reference = ""
    for c in t.cases:
        if c.id == case["case_id"]:
            for g in (c.grader, *c.grader.graders):
                rubric = rubric or g.options.get("rubric", "")
                reference = reference or g.options.get("reference", "")
    return rubric, reference, t.name


def judge_case(client: Client, model: str, case: dict[str, Any],
               rubric: str = "", reference: str = "", test_name: str = "",
               timeout_s: int = 300,
               abort=None) -> JudgeVerdict:
    """Ask `model` to score one case. Returns a verdict; score None on failure."""
    prompt = build_judge_prompt(case, rubric, reference, test_name)
    chat = client.chat(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        # The default window is smaller than a long prompt plus answer, and
        # ollama would silently cut off the instructions at the top.
        options={"temperature": 0.0, "seed": 42, "num_predict": 400, "num_ctx": 16384},
        think=False,      # a reasoning judge would spend num_predict on thoughts
        keep_alive="10m",
        timeout_s=timeout_s,
        abort=abort,
    )
    if chat.error:
        return JudgeVerdict(score=None, rationale="", raw="", error=chat.error)
    v = parse_verdict(chat.text)
    if v.score is None:
        v.error = "judge produced no SCORE line"
    return v
