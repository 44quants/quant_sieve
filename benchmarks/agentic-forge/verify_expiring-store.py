"""Verifier for expiring-store: injects a fake clock into the agent's
store.py and checks the SPEC.md expiry semantics."""
import os
import sys

ws = os.environ["QSIEVE_WORKSPACE"]
sys.path.insert(0, ws)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t


try:
    import store
except Exception as e:
    print(f"import failed: {e}", file=sys.stderr)
    print("SCORE=0")
    sys.exit(1)

clk = Clock()
store.time = clk  # store.py calls time.time() via the module namespace

checks = []


def chk(name, fn):
    try:
        ok = bool(fn())
    except Exception as e:
        ok = False
        print(f"{name}: crashed ({e})", file=sys.stderr)
    checks.append((name, ok))


s = store.Store()
s.set("a", 1, 10)
chk("get before expiry", lambda: s.get("a") == 1)
chk("get missing key", lambda: s.get("zzz") is None)

clk.t += 5
chk("still alive at t+5", lambda: s.get("a") == 1)
chk("len counts live", lambda: len(s) == 1)

clk.t += 5  # now == set_time + ttl exactly -> expired per SPEC
chk("boundary ttl reached = expired", lambda: s.get("a") is None)
chk("len excludes expired", lambda: len(s) == 0)
chk("keys excludes expired", lambda: s.keys() == [])

s.set("b", 2, 10)
s.set("c", 3, 20)
clk.t += 15  # b expired, c alive
chk("mixed: b gone", lambda: s.get("b") is None)
chk("mixed: c alive", lambda: s.get("c") == 3)
chk("mixed: len", lambda: len(s) == 1)
chk("mixed: keys", lambda: s.keys() == ["c"])

clk.t += 50
s.set("d", 4, 100)          # fresh key after old ones died
chk("revival set works", lambda: s.get("d") == 4)
chk("c finally expired", lambda: s.get("c") is None)

s.set("e", 5, 30)
s.delete("e")
chk("delete removes", lambda: s.get("e") is None and "e" not in s.keys())

s.set("f", 6, 10)
s.set("f", 7, 200)          # re-set refreshes expiry
clk.t += 50
chk("re-set refreshes ttl", lambda: s.get("f") == 7)

passed = sum(ok for _, ok in checks)
for name, ok in checks:
    print(f"{'ok' if ok else 'FAIL'}  {name}", file=sys.stderr)
print(f"SCORE={passed / len(checks):.3f}")
