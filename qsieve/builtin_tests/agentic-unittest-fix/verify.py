"""Verifier for agentic-unittest-fix: imports the agent's geometry.py
directly and checks behavior — immune to test-file tampering."""
import math
import os
import sys

ws = os.environ["QSIEVE_WORKSPACE"]
sys.path.insert(0, ws)

checks = []
try:
    import geometry
except Exception as e:
    print(f"import failed: {e}", file=sys.stderr)
    print("SCORE=0")
    sys.exit(1)


def almost(a, b, tol=1e-6):
    return abs(a - b) <= tol


checks.append(("circle_area(2)", lambda: almost(geometry.circle_area(2), math.pi * 4)))
checks.append(("circle_area(0)", lambda: almost(geometry.circle_area(0), 0.0)))
checks.append(("triangle_area(4,3)", lambda: almost(geometry.triangle_area(4, 3), 6.0)))
checks.append(("triangle_area(0,5)", lambda: almost(geometry.triangle_area(0, 5), 0.0)))
checks.append(("hypotenuse(3,4)", lambda: almost(geometry.hypotenuse(3, 4), 5.0)))
checks.append(("hypotenuse(1,1)", lambda: almost(geometry.hypotenuse(1, 1), math.sqrt(2))))

passed = 0
for name, fn in checks:
    try:
        ok = bool(fn())
    except Exception as e:
        ok = False
        print(f"{name}: crashed ({e})", file=sys.stderr)
    passed += ok
    print(f"{'ok' if ok else 'FAIL'}  {name}", file=sys.stderr)

print(f"SCORE={passed / len(checks):.3f}")
