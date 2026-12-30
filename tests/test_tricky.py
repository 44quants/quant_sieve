# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The answers of en-opus-tricky, worked out again by brute force. A wrong
answer key would punish exactly the models that got it right."""
import contextlib
import io
import itertools
import re
import sqlite3
from fractions import Fraction
from math import factorial
from pathlib import Path

import pytest

from qsieve.engine.graders import GradeContext, grade
from qsieve.spec import load_test_file

SPEC = load_test_file(Path(__file__).parents[1] / "qsieve/builtin_tests/en-opus-tricky.yaml")
SPEC = SPEC[0] if isinstance(SPEC, tuple) else SPEC
CASES = {c.id: c for c in SPEC.cases}


def monty_blind():
    games = [(car, pick) for car, pick, opened in itertools.product(range(3), repeat=3)
             if opened not in (pick, car)]       # opened at random, showed a goat
    return Fraction(sum(car != pick for car, pick in games), len(games))


def boy_you_met():
    met = [(kids, i) for kids in itertools.product("BG", repeat=2) for i in (0, 1) if kids[i] == "B"]
    return Fraction(sum(kids[1 - i] == "B" for kids, i in met), len(met))


def islanders():
    said = lambda a, b, c: (not c, a + b + c < 3, a + b + c == 2)
    fits = [k for k in itertools.product((True, False), repeat=3) if said(*k) == k]
    assert len(fits) == 1                         # exactly one solution
    return ", ".join(n for n, knight in zip(("Ann", "Bob", "Cid"), fits[0]) if knight)


def zeros_base_12():
    n, zeros = factorial(1000), 0
    while n % 12 == 0:
        n, zeros = n // 12, zeros + 1
    return zeros


def doors():
    return sum(sum(d % k == 0 for k in range(1, 101) if k != 2) % 2 for d in range(1, 101))


def printed(case_id):
    """Run the program from the question itself."""
    code = CASES[case_id].prompt.split("print?\n")[1].split("End your reply")[0]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(code, {})
    return out.getvalue().strip()


def sql():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t (x)")
    db.executemany("INSERT INTO t VALUES (?)", [(1,), (2,), (3,), (None,)])
    return db.execute(re.search(r"SELECT .*;", CASES["sql-not-in-null"].prompt)[0]).fetchone()[0]


# case -> (right answer, the answer the trap invites)
ANSWERS = {
    "monty-blind": (monty_blind, "2/3"),
    "surgeon-father": ("father", "mother"),
    "big-boat": (1, 7),
    "eight-lilies": (lambda: next(d for d in range(99) if 8 * 2**d == 2**48), 6),
    "bat-and-ball": ("impossible", "0.05"),
    "average-speed": ("impossible", 90),
    "dead-cat": (0, 50),
    "boy-you-met": (boy_you_met, "1/3"),
    "newer-release": ("9.11", "9.9"),
    "count-r": (lambda: "strawberrry".count("r"), 3),
    "three-islanders": (islanders, "Ann, Bob, Cid"),
    "zeros-base-12": (zeros_base_12, 498),
    "doors-one-skipped": (doors, 10),
    "late-binding": (lambda: printed("late-binding"), 33),
    "remove-while-looping": (lambda: printed("remove-while-looping"), "[7, 1]"),
    "default-argument": (lambda: printed("default-argument"), 10),
    "sql-not-in-null": (sql, 2),
    "log-overboard": ("unchanged", "falls"),
    "stone-in-ice": ("falls", "unchanged"),
    "balloon-braking": ("backward", "forward"),
}


def test_every_case_has_a_checked_answer():
    assert set(ANSWERS) == set(CASES)


@pytest.mark.parametrize("cid", ANSWERS)
def test_answer_key(cid):
    right, trap = ANSWERS[cid]
    right = right() if callable(right) else right
    score = lambda line: grade(CASES[cid].grader, f"Let me think.\n\n{line}", GradeContext()).score
    assert score(right) == score(f"**{right}**") == score(f"Answer: {right}") == 1
    assert score(trap) == score("") == 0


@pytest.mark.parametrize("line", ["Bob,Cid", "Bob, Cid", "Cid and Bob"])
def test_a_list_may_be_written_in_several_ways(line):
    assert grade(CASES["three-islanders"].grader, line, GradeContext()).score == 1
