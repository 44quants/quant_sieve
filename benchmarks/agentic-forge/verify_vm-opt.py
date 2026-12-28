"""Verifier for vm-opt: agent's optimize.py must emit an equivalent,
shorter program. Equivalence is checked by running BOTH programs on the
reference interpreter; compression by instruction count."""
import os
import subprocess
import sys
import tempfile

ws = os.environ["QSIEVE_WORKSPACE"]

PROGRAMS = [
    ("fold-add", """\
        PUSH 3
        PUSH 4
        ADD
        PRINT
        HALT
    """),
    ("dead-tail", """\
        PUSH 1
        PRINT
        HALT
        PUSH 9
        PUSH 9
        ADD
        PRINT
    """),
    ("dead-after-jmp", """\
        PUSH 5
        JMP 3
        PUSH 9
        PRINT
        HALT
    """),
    ("fold-chain", """\
        PUSH 6
        PUSH 2
        MUL
        PUSH 3
        SUB
        PRINT
        HALT
    """),
    ("div0-not-folded", """\
        PUSH 5
        PUSH 0
        DIV
        PUSH 9
        PRINT
        HALT
        PUSH 1
        PUSH 2
        ADD
    """),
    ("everything", """\
        # combined: fold + dead code + renumbering
        PUSH 2
        PUSH 3
        ADD
        PRINT
        JMP 7

        PUSH 8
        PRINT
        HALT
        PUSH 1
    """),
    ("mod-fold", """\
        PUSH -7
        PUSH 3
        MOD
        PRINT
        PUSH 8
        PUSH 2
        DIV
        PRINT
        HALT
    """),
]


def trunc_div(a, b):
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def parse_ops(src):
    ops = []
    for line in src.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        ops.append((parts[0], parts[1:]))
    return ops


def run_ref(src):
    ops = parse_ops(src)
    st, out, pc = [], [], 0
    steps = 0
    while 0 <= pc < len(ops):
        op, args = ops[pc]
        steps += 1
        if steps > 100000:
            raise RuntimeError("runaway")
        if op == "PUSH":
            st.append(int(args[0]))
        elif op == "ADD":
            b, a = st.pop(), st.pop()
            st.append(a + b)
        elif op == "SUB":
            b, a = st.pop(), st.pop()
            st.append(a - b)
        elif op == "MUL":
            b, a = st.pop(), st.pop()
            st.append(a * b)
        elif op in ("DIV", "MOD"):
            b, a = st.pop(), st.pop()
            if b == 0:
                out.append("DIV0")
                break
            q = trunc_div(a, b)
            st.append(q if op == "DIV" else a - b * q)
        elif op == "DUP":
            st.append(st[-1])
        elif op == "SWAP":
            st[-1], st[-2] = st[-2], st[-1]
        elif op == "DROP":
            st.pop()
        elif op == "PRINT":
            out.append(str(st.pop()))
        elif op == "JZ":
            if st.pop() == 0:
                pc = int(args[0])
                continue
        elif op == "JMP":
            pc = int(args[0])
            continue
        elif op == "HALT":
            break
        else:
            raise ValueError(f"unknown op {op}")
        pc += 1
    return "\n".join(out)


def run_opt(src):
    """Run the agent's optimize.py; return (optimized_source, error)."""
    with tempfile.NamedTemporaryFile(
        "w", suffix=".prog", dir=ws, delete=False
    ) as f:
        f.write(src)
        path = f.name
    try:
        p = subprocess.run(
            [sys.executable, os.path.join(ws, "optimize.py"), path],
            capture_output=True, text=True, timeout=30, cwd=ws,
        )
        if p.returncode != 0:
            return None, p.stderr.strip()[-300:]
        return p.stdout, None
    except Exception as e:
        return None, str(e)
    finally:
        os.unlink(path)


total = 0.0
for name, src in PROGRAMS:
    want = run_ref(src)
    n_orig = len(parse_ops(src))
    opt_src, err = run_opt(src)
    score = 0.0
    note = ""
    if err:
        note = f"optimizer crashed: {err[:120]}"
    else:
        try:
            n_opt = len(parse_ops(opt_src))
            got = run_ref(opt_src)
            if got == want and n_opt < n_orig:
                score, note = 1.0, f"equiv + {n_orig}->{n_opt} instrs"
            elif got == want:
                score, note = 0.5, f"equiv but NOT shorter ({n_opt})"
            else:
                note = f"WRONG output: want {want!r} got {got!r}"
        except Exception as e:
            note = f"output program invalid: {e}"
    total += score
    print(f"{name}: {score} — {note}", file=sys.stderr)

print(f"SCORE={total / len(PROGRAMS):.3f}")
