"""Verifier for vm-run: reference implementation of the SPEC.md stack
machine vs. the agent's vm.py on a battery of programs."""
import os
import subprocess
import sys
import tempfile

ws = os.environ["QSIEVE_WORKSPACE"]

PROGRAMS = [
    # (name, source) — expected output computed by run_ref below
    ("arith", """\
        PUSH 3
        PUSH 4
        ADD
        PRINT
        PUSH 10
        PUSH 3
        SUB
        PRINT
        PUSH 6
        PUSH 7
        MUL
        PRINT
        HALT
    """),
    ("div-trunc", """\
        PUSH -7
        PUSH 2
        DIV
        PRINT
        PUSH 7
        PUSH -2
        DIV
        PRINT
        PUSH -8
        PUSH -3
        DIV
        PRINT
        HALT
    """),
    ("mod-sign", """\
        PUSH -7
        PUSH 3
        MOD
        PRINT
        PUSH 7
        PUSH -3
        MOD
        PRINT
        PUSH -8
        PUSH -3
        MOD
        PRINT
        HALT
    """),
    ("div-zero-halts", """\
        PUSH 5
        PUSH 0
        DIV
        PUSH 9
        PRINT
        HALT
    """),
    ("mod-zero-halts", """\
        PUSH 5
        PUSH 0
        MOD
        PRINT
        HALT
    """),
    ("stack-ops", """\
        PUSH 1
        PUSH 2
        SWAP
        SUB
        PRINT
        PUSH 5
        DUP
        ADD
        PRINT
        PUSH 9
        DROP
        PUSH 4
        PRINT
        HALT
    """),
    ("jz-loop", """\
        PUSH 3
        DUP
        PRINT
        PUSH 1
        SUB
        DUP
        JZ 8
        JMP 1
        HALT
    """),
    ("jmp-skip", """\
        PUSH 5
        JMP 4
        PUSH 9
        PRINT
        PRINT
        HALT
    """),
    # only whole-line comments: SPEC.md knows no others and calls programs valid
    ("comments-blanks", """\
        # countdown
        PUSH 2

        # loop starts here (instruction 1)
        DUP
        PRINT
        PUSH 1
        SUB
        DUP
          # jump to HALT (instruction 8)
        JZ 8
        JMP 1
        HALT
    """),
    ("halt-early", """\
        PUSH 1
        PRINT
        HALT
        PUSH 2
        PRINT
    """),
]


def trunc_div(a, b):
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def run_ref(src):
    ops = []
    for line in src.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        ops.append((parts[0], parts[1:]))
    st, out, pc = [], [], 0
    while 0 <= pc < len(ops):
        op, args = ops[pc]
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
        pc += 1
    return "\n".join(out)


def run_agent(src):
    with tempfile.NamedTemporaryFile(
        "w", suffix=".prog", dir=ws, delete=False
    ) as f:
        f.write(src)
        path = f.name
    try:
        p = subprocess.run(
            [sys.executable, os.path.join(ws, "vm.py"), path],
            capture_output=True, text=True, timeout=15, cwd=ws,
        )
        return p.stdout.strip()
    except Exception as e:
        return f"<crash: {e}>"
    finally:
        os.unlink(path)


passed = 0
for name, src in PROGRAMS:
    want = run_ref(src)
    got = run_agent(src)
    ok = got == want
    passed += ok
    print(f"{'ok' if ok else 'FAIL'}  {name}: want {want!r} got {got!r}",
          file=sys.stderr)

print(f"SCORE={passed / len(PROGRAMS):.3f}")
