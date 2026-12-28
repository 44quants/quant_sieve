"""Verifier for merge-config: checks SPEC.md deep-merge semantics,
including None-as-delete and deep independence of the result."""
import copy
import os
import sys

ws = os.environ["QSIEVE_WORKSPACE"]
sys.path.insert(0, ws)

try:
    from config import merge
except Exception as e:
    print(f"import failed: {e}", file=sys.stderr)
    print("SCORE=0")
    sys.exit(1)

checks = []


def chk(name, fn):
    try:
        ok = bool(fn())
    except Exception as e:
        ok = False
        print(f"{name}: crashed ({e})", file=sys.stderr)
    checks.append((name, ok))


chk("flat merge", lambda: merge({"a": 1}, {"b": 2}) == {"a": 1, "b": 2})
chk("override scalar", lambda: merge({"a": 1}, {"a": 9}) == {"a": 9})
chk("nested merge", lambda: merge(
    {"x": {"a": 1, "b": 2}}, {"x": {"b": 9, "c": 3}})
    == {"x": {"a": 1, "b": 9, "c": 3}})
chk("scalar replaces dict", lambda: merge({"x": {"a": 1}}, {"x": 5}) == {"x": 5})
chk("dict replaces scalar", lambda: merge({"x": 5}, {"x": {"a": 1}})
    == {"x": {"a": 1}})
chk("list replaces wholesale", lambda: merge({"x": [1, 2]}, {"x": [3]})
    == {"x": [3]})
chk("none deletes", lambda: merge({"a": 1, "b": 2}, {"a": None}) == {"b": 2})
chk("none deletes nested", lambda: merge(
    {"x": {"a": 1, "b": 2}}, {"x": {"a": None}}) == {"x": {"b": 2}})
chk("none on missing key", lambda: merge({"a": 1}, {"z": None}) == {"a": 1})
chk("none in base kept", lambda: merge({"a": None}, {"b": 2})
    == {"a": None, "b": 2})


def non_mutation():
    b = {"x": {"a": 1}, "y": [1, 2]}
    o = {"x": {"b": 2}, "y": [9]}
    bc, oc = copy.deepcopy(b), copy.deepcopy(o)
    merge(b, o)
    return b == bc and o == oc


chk("inputs not mutated", non_mutation)


def independence():
    b = {"x": {"a": 1}}
    r = merge(b, {"x": {"c": 3}})
    r["x"]["a"] = 999
    r["x"]["c"] = 888
    return b == {"x": {"a": 1}}


chk("result independent", independence)

passed = sum(ok for _, ok in checks)
for name, ok in checks:
    print(f"{'ok' if ok else 'FAIL'}  {name}", file=sys.stderr)
print(f"SCORE={passed / len(checks):.3f}")
