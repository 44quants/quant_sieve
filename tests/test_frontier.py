# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regression checks for the hidden cases, independent of Ollama and OpenCode."""
import random
import runpy
from pathlib import Path
from types import SimpleNamespace

from qsieve.spec import load_test_file


SUITE = Path(__file__).resolve().parents[1] / "benchmarks" / "agentic-frontier"
verify = runpy.run_path(SUITE / "verify.py")


def test_suite_contract():
    spec, errors = load_test_file(SUITE / "test.yaml")
    assert not errors
    assert (spec.workspace_dir / "IO.md").is_file()
    assert set(verify["CASES"]) == {case.id for case in spec.cases}
    for generator in verify["CASES"].values():
        groups = list(generator(random.Random(314159)))
        assert len(groups) == 5
        for _, batch, expected in groups:
            assert len(batch) == len(expected) > 0


def test_wait_can_erase_a_slower_prefix():
    jobs = [[0, 1, 3, 5, 1, []], [0, 1, 0, 5, 1, []], [0, 1, 6, 8, 1, [0, 1]]]
    assert verify["schedule"]([0, jobs]) == [3, 7, [0, 1, 2]]


def test_contradiction_disappears_on_deletion():
    log = [["+", 1, 0, 1, 1], ["+", 2, 0, 1, 0], ["?", 0, 2],
           ["?", 1, 1], ["-", 2], ["?", 0, 1]]
    assert verify["relations"]([3, log]) == [-1, -2, 1]


def test_nullable_and_duplicate_rules():
    rules = [["S", "AA", 1], ["A", "", 1], ["A", "", 1], ["A", "a", 1], ["A", "S", 1]]
    assert verify["parse"](["a", rules]) == [3, 4]
    assert verify["parse"](["", rules]) == [3, 4]


def test_merge_keeps_original_and_flags_only_one_version():
    log = [["add", 0, 0, 6, 1], ["add", 1, 0, 4, 1], ["add", 1, 2, 6, -1],
           ["merge", 1, 2, 3], ["view", 4, 0, 6], ["clashes", 4, 0, 6],
           ["paste", 4, 1, 5, 4, 0], ["clashes", 5, 0, 6], ["view", 5, 0, 6]]
    assert verify["edit"](log) == [
        [[0, 2, 2], [2, 4, 1]], [[2, 4, 1]], [], [[0, 3, 2], [3, 5, 1]]]


def test_output_requires_exact_integer_arrays(monkeypatch):
    for output, passes in [("[[1]]", True), ("[[true]]", False), ("[]", False),
                           ("[[1.0]]", False), ("SCORE=1", False)]:
        result = SimpleNamespace(returncode=0, stdout=output)
        monkeypatch.setattr(verify["subprocess"], "run", lambda *a, **kw: result)
        assert (verify["check"]([[]], [[1]]) == "pass") == passes
