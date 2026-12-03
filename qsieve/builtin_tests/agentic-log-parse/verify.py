"""Verifier for agentic-log-parse: runs analyze.py and parses stdout."""
import os
import subprocess
import sys

ws = os.environ["QSIEVE_WORKSPACE"]
expected = {"INFO": 10, "WARN": 4, "ERROR": 4}

script = os.path.join(ws, "analyze.py")
if not os.path.exists(script):
    print("analyze.py missing", file=sys.stderr)
    print("SCORE=0")
    sys.exit(0)

try:
    proc = subprocess.run([sys.executable, "analyze.py"], cwd=ws,
                          capture_output=True, text=True, timeout=60)
except subprocess.TimeoutExpired:
    print("analyze.py timed out", file=sys.stderr)
    print("SCORE=0")
    sys.exit(0)

if proc.returncode != 0:
    print(f"analyze.py failed: {proc.stderr[-500:]}", file=sys.stderr)
    print("SCORE=0")
    sys.exit(0)

checks = []
for sev, want in expected.items():
    ok = False
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith(sev + ":"):
            try:
                ok = int(line.split(":", 1)[1].strip()) == want
            except ValueError:
                ok = False
    checks.append((f"{sev} == {want}", ok))

n_lines = len([l for l in proc.stdout.splitlines() if l.strip()])
checks.append(("exactly 3 output lines", n_lines == 3))

passed = sum(1 for _, ok in checks if ok)
for name, ok in checks:
    print(f"{'ok' if ok else 'FAIL'}  {name}", file=sys.stderr)
print(f"SCORE={passed / len(checks):.3f}")
