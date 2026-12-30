# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Score stored answers again with the graders the tests have now.

A corrected grader would otherwise apply only to later runs and make old and
new scores of the same answer differ. No model runs. Left alone: agentic cases
(their workspace is gone), cases whose question changed since, and every
verdict given by a human or a judge.
"""

from __future__ import annotations

import json
from typing import Any

from ..db import DB
from ..spec import GraderSpec, TestSpec, render_prompt
from .graders import GradeContext, grade


def _needs_workspace(g: GraderSpec) -> bool:
    return g.kind == "verify_script" or any(_needs_workspace(s) for s in g.graders)


def regrade(db: DB, tests: dict[str, TestSpec], only: set[str] | None = None,
            write: bool = False) -> tuple[list[dict[str, Any]], int]:
    """-> (cases whose automatic score changes, cases skipped because their
    question is not the current one). Saves only with write=True."""
    changed: list[dict[str, Any]] = []
    skipped = 0
    for row in db.answered_cases():
        spec = tests.get(row["test_id"])
        if not spec or (only and spec.id not in only):
            continue
        case = next((c for c in spec.cases if c.id == row["case_id"]), None)
        if case is None or _needs_workspace(case.grader):
            continue
        params = json.loads(row["params_json"] or "{}")
        if render_prompt(case.prompt, params) != row["prompt_rendered"]:
            skipped += 1
            continue
        res = grade(case.grader, row["response"] or "",
                    GradeContext(test_dir=spec.base_dir, case_id=case.id, params=params))
        if res.score is None:
            continue
        new = round(res.score * 100, 2)
        if new == row["score_auto"]:
            continue
        changed.append({**row, "new_score": new})
        if write:
            db.update_case(row["run_id"], row["test_id"], row["case_id"],
                           score_auto=new, grader_detail_json=res.detail)
    return changed, skipped
