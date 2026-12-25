"""Generate private batches and compare JSON outputs outside the agent workspace."""
import json
import math
import os
import random
import subprocess
from collections import defaultdict
from functools import cache


def schedule(instance):
    switch, jobs = instance
    best = (0, 0, [])

    def visit(path, finish, score, last):
        nonlocal best
        best = min(best, (-score, finish, path))
        for i, (family, duration, release, deadline, reward, requires) in enumerate(jobs):
            if i in path or not all(j in path for j in requires):
                continue
            setup = switch if path and last != family else 0
            end = max(release, finish + setup) + duration
            if end <= deadline:
                visit(path + [i], end, score + reward, family)

    visit([], 0, 0, None)
    return [-best[0], best[1], best[2]]


def kiln(rng):
    basic = [[0, []], [3, [[0, 3, 0, 2, 20, []], [0, 2, 3, 5, 6, []]]],
             [4, [[0, 2, 0, 2, 5, []], [1, 2, 8, 10, 5, []]]]]
    deps = [[2, [[0, 2, 0, 4, -1, []], [1, 1, 3, 5, 8, [0]],
                 [2, 1, 2, 9, 20, [3]], [1, 2, 0, 9, 40, [2]]]],
            [0, [[0, 1, 0, 5, 8, [1, 2]], [1, 1, 0, 3, -3, []],
                 [2, 1, 0, 5, -2, []], [2, 2, 0, 3, 2, []]]]]
    ties = [[1, [[0, 1, 4, 10, 1, []], [0, 1, 0, 10, 1, []],
                 [0, 1, 0, 10, 1, [0, 1]], [1, 1, 12, 14, 5, [2]]]],
            [0, [[0, 1, 0, 4, 0, []], [0, 1, 2, 4, 1, []]]]]
    mixed = []
    for _ in range(40):
        jobs = [[rng.randrange(4), rng.randint(1, 5), rng.randrange(12),
                 rng.randint(8, 30), rng.randint(-3, 8),
                 rng.sample(range(i), rng.randint(0, min(i, 2)))] for i in range(8)]
        mixed.append([rng.randrange(5), jobs])
    for name, batch in zip(("timing", "dependencies", "waiting ties", "mixed"),
                           (basic, deps, ties, mixed)):
        yield name, batch, list(map(schedule, batch))
    # All jobs mandatory for maximum reward. Four families require three setups.
    large = [3, [[i % 4, 1, 0, 24, 1, []] for i in range(15)]]
    yield "scale", [large], [[15, 24, sorted(range(15), key=lambda i: i % 4)]]


def relations(instance):
    _, events = instance
    active = {}
    answers = []
    for op, *args in events:
        if op == "+":
            active[args[0]] = args[1:]
        elif op == "-":
            del active[args[0]]
        else:
            u, v = args
            edges = defaultdict(list)
            for a, b, p in active.values():
                edges[a].append((b, p))
                edges[b].append((a, p))
            color = {u: 0}
            todo = [u]
            bad = False
            for a in todo:
                for b, p in edges[a]:
                    if b not in color:
                        color[b] = color[a] ^ p
                        todo.append(b)
                    bad |= color[b] != color[a] ^ p
            answers.append(-1 if v not in color else -2 if bad else color[v])
    return answers


def wires(rng):
    basic = [["?", 1, 1], ["+", 0, 1, 2, 1], ["+", 1, 2, 3, 0],
             ["?", 1, 3], ["-", 0], ["?", 1, 3], ["+", 0, 1, 3, 0], ["?", 2, 1]]
    loops = [["+", 1, 0, 0, 1], ["?", 0, 1], ["?", 0, 0], ["?", 1, 1],
             ["+", 2, 1, 0, 0], ["?", 0, 1], ["-", 1], ["?", 0, 1]]
    parallel = [["+", 1, 0, 1, 1], ["+", 2, 1, 0, 0], ["+", 3, 1, 0, 0],
                ["?", 1, 0], ["-", 2], ["?", 0, 0], ["-", 1], ["?", 0, 1]]
    for name, events in zip(("reuse", "local conflicts", "parallel"), (basic, loops, parallel)):
        yield name, [[4, events]], [relations([4, events])]
    logs = []
    for _ in range(30):
        events, ids = [], set()
        for i in range(300):
            a, b = rng.choices(range(12), k=2)
            k = rng.randrange(16)
            if rng.random() < 0.4:
                events.append(["?", a, b])
            elif k in ids:
                events.append(["-", k])
                ids.remove(k)
            else:
                ids.add(k)
                events.append(["+", k, a, b, rng.randrange(2)])
        logs.append([12, events])
    yield "mixed", logs, list(map(relations, logs))
    n = 30000
    events = [["+", i, i, i + 1, 1] for i in range(n - 1)]
    expected = []
    parity = 1
    values = [1] * (n - 1)
    for _ in range(n):
        i = rng.randrange(n - 1)
        new = rng.randrange(2)
        parity ^= values[i] ^ new
        values[i] = new
        events.extend([["-", i], ["?", 0, n-1], ["+", i, i, i+1, values[i]], ["?", 0, n-1]])
        expected.extend([-1, parity])
    yield "dynamic scale", [[n, events]], [expected]


def parse(instance):
    word, rules = instance

    # Best trees cannot repeat a (symbol, span) along a branch: costs are
    # positive. Bound the depth, recomputing counts from scratch per level.
    @cache
    def tree(symbol, text, depth):
        inf = math.inf
        best, count = inf, 0
        if not depth:
            return best, count
        for lhs, rhs, cost in rules:
            if lhs != symbol:
                continue
            if len(rhs) == 2:
                options = []
                for i in range(len(text) + 1):
                    a, x = tree(rhs[0], text[:i], depth - 1)
                    b, y = tree(rhs[1], text[i:], depth - 1)
                    options.append((a + b, x * y))
            elif rhs.isupper():
                options = [tree(rhs, text, depth - 1)]
            else:
                options = [(0, 1)] if text == rhs else []
            for sub, ways in options:
                if cost + sub < best:
                    best, count = cost + sub, 0
                if cost + sub == best:
                    count += ways
        return best, count % 1000000007

    best, count = tree("S", word, (1 + len(word)) * len({r[0] for r in rules}))
    tree.cache_clear()
    return [-1 if best == math.inf else best, count]


def grammars(rng):
    basic = [["ab", [["S", "AB", 4], ["A", "a", 3], ["B", "b", 1]]],
             ["xy", [["S", "x", 3]]], ["", []]]
    ties = [["a", [["S", "A", 1], ["S", "a", 3], ["S", "a", 3],
                   ["A", "a", 2], ["A", "a", 2], ["A", "a", 3]]],
            ["aaaaaa", [["S", "SS", 1], ["S", "a", 2]]]]
    nullable = [[w, [["S", "AB", 1], ["A", "S", 1], ["B", "A", 1],
                     ["A", "", 2], ["A", "a", 1], ["B", "B", 1],
                     ["B", "", 3], ["B", "a", 2]]] for w in ("", "a", "aa", "aaa")]
    mixed = []
    for _ in range(40):
        rules = [[rng.choice("SAB"), rng.choice(["", "a", "b", "A", "B", "S",
                  "AB", "BA", "SS", "AS", "SB"]), rng.randint(1, 4)] for _ in range(21)]
        mixed.append(["".join(rng.choices("ab", k=rng.randrange(8))), rules])
    for name, batch in zip(("basics", "ties", "nullable cycles", "mixed"),
                           (basic, ties, nullable, mixed)):
        yield name, batch, list(map(parse, batch))
    # Catalan shapes, two choices at every leaf and every internal node.
    n = 55
    ways = math.comb(2*n-2, n-1) // n * 2**(2*n-1)
    yield "ambiguity scale", [["a"*n, [["S", "SS", 1], ["S", "a", 1]]*2]], [
        [2*n-1, ways % 1000000007]]


def edit(commands):
    versions = [{}]
    conflicts = [{}]
    answers = []
    for op, index, *args in commands:
        base = versions[index]
        flags = {}
        if op == "merge":
            left, right = (versions[i] for i in args)
            result = {}
            for x in base.keys() | left.keys() | right.keys():
                b, l, r = (m.get(x, 0) for m in (base, left, right))
                if l == r or r == b:
                    result[x] = l
                elif l == b:
                    result[x] = r
                else:
                    flags[x] = 1
                    result[x] = b
        elif op in ("add", "paste"):
            lo, hi, arg, *offset = args
            result = base.copy()
            for x in range(lo, hi):
                result[x] = (base.get(x, 0) + arg if op == "add"
                             else versions[arg].get(offset[0] + x - lo, 0))
        else:
            source = base if op == "view" else conflicts[index]
            runs = []
            for x in range(*args):
                v = source.get(x, 0)
                if v:
                    if runs and runs[-1][1:] == [x, v]:
                        runs[-1][1] += 1
                    else:
                        runs.append([x, x + 1, v])
            answers.append(runs)
            continue
        versions.append(result)
        conflicts.append(flags)
    return answers


def maps(rng):
    add = [["add", 0, -4, 3, 5], ["add", 1, -2, 1, -5], ["add", 2, 3, 6, 5],
           ["view", 3, -3, 5], ["view", 1, -6, 6], ["view", 0, 0, 0]]
    paste = add + [["paste", 3, -1, 6, 3, -4], ["paste", 4, -2, 2, 0, 0],
                   ["view", 4, -6, 7], ["view", 5, -6, 7], ["view", 3, -6, 7]]
    merge = add + [["merge", 1, 2, 3], ["add", 1, -3, 5, 2],
                   ["merge", 1, 2, 5], ["view", 4, -7, 7], ["view", 6, -7, 7],
                   ["clashes", 6, -7, 7], ["add", 6, 0, 0, 0],
                   ["clashes", 7, -7, 7], ["clashes", 6, -1, 3]]
    for name, log in zip(("snapshots", "overlap", "merge flags"), (add, paste, merge)):
        yield name, [log], [edit(log)]
    logs = []
    for _ in range(20):
        log = []
        for i in range(32):
            a, b, c = rng.choices(range(i + 1), k=3)
            l, r = sorted(rng.choices(range(-12, 13), k=2))
            log.append(rng.choice([["add", a, l, r, rng.randint(-3, 3)],
                                   ["paste", a, l, r, b, rng.randrange(-12, 12)],
                                   ["merge", a, b, c], ["add", a, l, r, 1]]))
            log.extend([["view", i+1, -12, 13], ["clashes", i+1, -12, 13]])
        logs.append(log)
    yield "mixed", logs, list(map(edit, logs))
    # Stretch each point into a block; semantics commute with this scaling.
    scale = 10**10
    large = []
    for op, *args in logs[0]:
        if op != "merge":
            args[1] *= scale
            args[2] *= scale
            if op == "paste":
                args[4] *= scale
        large.append([op, *args])
    expected = [[[a*scale, b*scale, v] for a, b, v in runs] for runs in edit(logs[0])]
    yield "wide coordinates", [large], [expected]


CASES = {"kiln": kiln, "live-wires": wires, "derivations": grammars, "time-map": maps}


def check(batch, expected):
    cmd = ["bwrap", "--die-with-parent", "--unshare-all", "--ro-bind", "/usr", "/usr",
           "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
           "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
           "--ro-bind", ".", "/work", "--chdir", "/work", "/usr/bin/python3", "solve.py"]
    try:
        proc = subprocess.run(cmd, input=json.dumps(batch), text=True, capture_output=True,
                              timeout=8, env={"PATH": "/usr/bin", "LANG": "C.UTF-8"})
        if proc.returncode:
            return f"exit {proc.returncode}"
        answers = json.loads(proc.stdout)
        if not isinstance(answers, list) or len(answers) != len(expected):
            return "wrong batch shape"
        for i, (actual, want) in enumerate(zip(answers, expected)):
            if json.dumps(actual) != json.dumps(want):
                return f"mismatch at instance {i}"
    except subprocess.TimeoutExpired:
        return "over 8s"
    except (ValueError, RecursionError):
        return "invalid JSON"
    return "pass"


if __name__ == "__main__":
    groups = CASES[os.environ["QSIEVE_CASE_ID"]](random.Random(314159))
    passed = 0
    for name, batch, expected in groups:
        result = check(batch, expected)
        print(name, result)
        passed += result == "pass"
    print(f"SCORE={passed / 5}")
