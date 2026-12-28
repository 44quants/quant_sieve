"""Solver-verifier for en-logic-crucible.

Recomputes the ground-truth answer for the case identified by
QSIEVE_CASE_ID from the same sampled params (QSIEVE_PARAMS_JSON) that
were rendered into the prompt, then checks the model's last line.
"""
import json
import os
import re
import sys
from collections import deque
from functools import lru_cache

# ---------------------------------------------------------------- solvers

def solve_pebble_ring(p):
    size = 6
    st = [0] * size
    st[p["a"]] = p["t"]
    for _ in range(p["n"]):
        movers = [i for i, v in enumerate(st) if v >= 2]
        if not movers:
            break
        for i in movers:
            st[i] -= 2
        for i in movers:
            st[(i - 1) % size] += 1
            st[(i + 1) % size] += 1
    return st[p["k"]]


def solve_registers(p):
    a, b, c = p["a"], p["b"], 0
    for _ in range(p["n"]):
        if a % 2 == 0:
            a //= 2
            c += b
        else:
            a = 3 * a + 1
            b = (2 * b + 1) % p["m"]
    return a + b + c


def solve_josephus(p):
    coins = list(range(1, p["n"] + 1))
    i = 0
    while len(coins) > 1:
        i = (i + p["k"] - 1) % len(coins)
        del coins[i]
        i %= len(coins)
    return coins[0]


def solve_jugs(p):
    A, B, t = p["a"], p["b"], p["t"]
    seen = {(0, 0)}
    q = deque([((0, 0), 0)])
    while q:
        (x, y), d = q.popleft()
        if x == t or y == t:
            return d
        nxt = {
            (A, y), (x, B), (0, y), (x, 0),
            (max(0, x - (B - y)), min(B, y + x)),
            (min(A, x + y), max(0, y - (A - x))),
        }
        for s in nxt - seen:
            seen.add(s)
            q.append((s, d + 1))
    return "impossible"


def solve_token_strip(p):
    L, step_f, step_b = 12, p["p"], p["q"]
    seen = {0}
    q = deque([0])
    while q:
        s = q.popleft()
        if s == p["t"]:
            return "yes"
        for s2 in (s + step_f, s - step_b):
            if 0 <= s2 < L and s2 not in seen:
                seen.add(s2)
                q.append(s2)
    return "no"


@lru_cache(maxsize=None)
def _win(x, y):
    if x == 0 or y == 0:
        return False
    hi, lo = max(x, y), min(x, y)
    for m in range(1, hi // lo + 1):
        r = hi - m * lo
        if not _win(max(r, lo), min(r, lo)):
            return True
    return False


def solve_two_heaps(p):
    return "first" if _win(p["a"], p["b"]) else "second"


def solve_pebble_ring_deep(p):
    size = 8
    st = [0] * size
    st[p["a"]] = p["t"]
    for _ in range(p["n"]):
        movers = [i for i, v in enumerate(st) if v >= 2]
        if not movers:
            break
        for i in movers:
            st[i] -= 2
        for i in movers:
            st[(i - 1) % size] += 1
            st[(i + 1) % size] += 1
    return st[p["k"]]


def solve_registers_carry(p):
    a, b, c = p["a"], p["b"], 0
    for _ in range(p["n"]):
        a += b
        if a >= p["m"]:
            a -= p["m"]
            c += 1
        b += c
    return a + b + c


def solve_jugs3(p):
    caps = (p["a"], p["b"], p["c"])
    seen = {(0, 0, 0)}
    q = deque([((0, 0, 0), 0)])
    while q:
        st, d = q.popleft()
        if p["t"] in st:
            return d
        nxt = set()
        for i in range(3):
            fill, empty = list(st), list(st)
            fill[i], empty[i] = caps[i], 0
            nxt.add(tuple(fill))
            nxt.add(tuple(empty))
            for j in range(3):
                if i == j:
                    continue
                amt = min(st[i], caps[j] - st[j])
                pour = list(st)
                pour[i] -= amt
                pour[j] += amt
                nxt.add(tuple(pour))
        for s in nxt - seen:
            seen.add(s)
            q.append((s, d + 1))
    return "impossible"


def solve_orbit(p):
    x = p["x"]
    seen = set()
    while x not in seen:
        seen.add(x)
        x = (x * p["p"] + p["c"]) % p["m"]
    return x


def solve_heaps_opening(p):
    a, b = max(p["a"], p["b"]), min(p["a"], p["b"])
    for m in range(1, a // b + 1):
        r = a - m * b
        if not _win(max(r, b), min(r, b)):
            return r
    return "lost"


SOLVERS = {
    "pebble-ring": solve_pebble_ring,
    "registers": solve_registers,
    "josephus": solve_josephus,
    "jugs": solve_jugs,
    "token-strip": solve_token_strip,
    "two-heaps": solve_two_heaps,
    "pebble-ring-deep": solve_pebble_ring_deep,
    "registers-carry": solve_registers_carry,
    "jugs-3": solve_jugs3,
    "orbit": solve_orbit,
    "heaps-opening": solve_heaps_opening,
}

# ---------------------------------------------------------------- checking

_PREFIX_RE = re.compile(r"^\s*(final\s+answer|answer|odpowiedz)\s*[:.]?\s*", re.I)
_NUM_RE = re.compile(r"-?\d+")


def last_line(text):
    for line in reversed(text.splitlines()):
        line = _PREFIX_RE.sub("", line).strip().rstrip(".")
        if line:
            return line
    return ""


def check_numeric(line, expected):
    nums = _NUM_RE.findall(line)
    return bool(nums) and int(nums[-1]) == expected


def check_word(line, expected):
    words = set(re.findall(r"[a-z]+", line.lower()))
    if expected == "impossible":
        return "impossible" in words
    opposites = {"yes": "no", "no": "yes", "first": "second", "second": "first"}
    return expected in words and opposites.get(expected) not in words


def main():
    case_id = os.environ.get("QSIEVE_CASE_ID", "")
    params = json.loads(os.environ.get("QSIEVE_PARAMS_JSON", "{}"))
    response = open(os.environ["QSIEVE_RESPONSE_FILE"], encoding="utf-8").read()

    solver = SOLVERS.get(case_id)
    if solver is None:
        print(f"unknown case id '{case_id}'", file=sys.stderr)
        print("SCORE=0")
        return

    expected = solver(params)
    line = last_line(response)
    print(f"expected={expected!r} last_line={line!r}", file=sys.stderr)

    if isinstance(expected, int):
        ok = check_numeric(line, expected)
    else:
        ok = check_word(line, expected)
    print(f"SCORE={1.0 if ok else 0.0}")


if __name__ == "__main__":
    main()
