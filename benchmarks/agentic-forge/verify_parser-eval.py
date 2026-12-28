"""Verifier for parser-eval: reference evaluator of the SPEC.md
expression language vs. the agent's eval.py output."""
import os
import re
import subprocess
import sys
import tempfile

ws = os.environ["QSIEVE_WORKSPACE"]

# ------------------------------------------------- reference implementation

class DivZero(Exception):
    pass


def trunc_div(a, b):
    if b == 0:
        raise DivZero
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


_TOK = re.compile(r"\s*(\d+|[a-z]+|[-+*/^(),])", re.I)


def evaluate(s):
    toks = _TOK.findall(s)
    pos = 0

    def peek():
        return toks[pos] if pos < len(toks) else None

    def eat(t=None):
        nonlocal pos
        tok = toks[pos]
        if t and tok != t:
            raise ValueError(f"expected {t} got {tok}")
        pos += 1
        return tok

    def expr():                       # expr := term (('+'|'-') term)*
        v = term()
        while peek() in ("+", "-"):
            op = eat()
            r = term()
            v = v + r if op == "+" else v - r
        return v

    def term():                       # term := power (('*'|'/') power)*
        v = power()
        while peek() in ("*", "/"):
            op = eat()
            r = power()
            v = v * r if op == "*" else trunc_div(v, r)
        return v

    def power():                      # power := unary ('^' unary)*  LEFT-assoc
        v = unary()
        while peek() == "^":
            eat()
            e = unary()
            v = 0 if e < 0 else v ** e
        return v

    def unary():                      # unary := '-' unary | atom
        if peek() == "-":
            eat()
            return -unary()
        return atom()

    def atom():
        tok = peek()
        if tok == "(":
            eat()
            v = expr()
            eat(")")
            return v
        if tok and tok.isalpha():     # min( / max(
            name = eat()
            eat("(")
            a = expr()
            eat(",")
            b = expr()
            eat(")")
            return min(a, b) if name == "min" else max(a, b)
        return int(eat())

    v = expr()
    if pos != len(toks):
        raise ValueError("trailing tokens")
    return v


def run_ref(src):
    out = []
    for line in src.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            out.append(str(evaluate(line)))
        except DivZero:
            out.append("DIV0")
            break
    return "\n".join(out)


FILES = {
    "core.expr": """\
        # arithmetic basics
        3+4*2
        (2+3)*4
        10-3-2
        100/7*7
        20/3
        2^3
        min(3,7)+max(10,2)
        max(min(4,9),5)
        10 - 4 + 1
        2*(3+4*(5-2))
    """,
    "traps.expr": """\
        # the unusual rules
        2^3^2
        -2^2
        -2^3
        1+2^2^3
        -7/2
        7/-2
        3^-2
        2^(0-5)
        --5
        -(3+4)
        5- -3
        0^0
    """,
    "divhalt.expr": """\
        1+1
        8/0
        9+9
    """,
}


def run_agent(src):
    with tempfile.NamedTemporaryFile(
        "w", suffix=".expr", dir=ws, delete=False
    ) as f:
        f.write(src)
        path = f.name
    try:
        p = subprocess.run(
            [sys.executable, os.path.join(ws, "eval.py"), path],
            capture_output=True, text=True, timeout=15, cwd=ws,
        )
        return p.stdout.strip().splitlines()
    except Exception as e:
        return [f"<crash: {e}>"]
    finally:
        os.unlink(path)


total = 0.0
for name, src in FILES.items():
    want = run_ref(src).splitlines()
    got = run_agent(src)
    matches = sum(1 for i, w in enumerate(want) if i < len(got) and got[i] == w)
    extra = max(0, len(got) - len(want))
    score = max(0.0, (matches - extra) / len(want))
    total += score
    print(f"{name}: score {score:.2f} (want {want!r} got {got!r})", file=sys.stderr)

print(f"SCORE={total / len(FILES):.3f}")
