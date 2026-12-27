# QuantSieve — agent test-authoring spec

You are asked to write a benchmark test for **QuantSieve**, a harness that evaluates
local LLMs (prompt→response, or as agents in OpenCode headless).

## Output contract

- Produce a **single YAML file** describing one test. Output ONLY the YAML inside
  a ```yaml fenced block — no prose around it unless asked.
- Do NOT wrap the file in extra keys; the top level is the test itself.

## File format

```yaml
id: en-logic-example        # REQUIRED. kebab-case, matches ^[a-z0-9][a-z0-9\-_.]{0,63}$
name: Human readable name
description: What this test measures and why.
category: logic             # REQUIRED. drives leaderboard grouping. Use a slash for
                            # grouping: polish/gramatyka, english/logic, agentic/coding
tags: [english, reasoning]  # optional, freeform
labels:                     # REQUIRED-ish — the leaderboard filters on these.
  origin: ai                #   ALWAYS include: ai (agent-authored) or human
  domain: logic             #   capability area: logic, math, code, linguistics,
                            #   knowledge, writing, translation, summarization,
                            #   instruction-following, agentic — or invent your own
  lang: en                  #   en | pl (omit for language-agnostic tests)
version: 1                  # optional, default 1
runner: chat                # chat (prompt→response) | opencode (agentic workspace)
defaults:                   # optional — these are sane values
  temperature: 0.0
  seed: 42                  # seeds param sampling AND the model
  num_ctx: 8192
  timeout_s: 900            # IMPORTANT: thinking models are SLOW. Keep 900.
  keep_alive: 10m
scoring:
  weight: 1.0               # optional, test's weight in category average

cases:
  - id: my-case-1           # required, unique within the test
    prompt: |               # required. May use {param} placeholders (see params)
      Question text here.
      IMPORTANT: answer with ONLY the final answer on the last line.
    system: optional system prompt
    weight: 1.0             # optional, case weight inside the test
    timeout_s: 900          # optional per-case override
    params:                 # optional — SAMPLED PER RUN → anti-contamination
      a: {type: int, min: 1, max: 9}
      b: {type: float, min: 0.5, max: 2.0}
      op: {type: choice, options: [left, right]}
    grader:
      kind: last_line
      expected: "42"        # see grader reference below
```

Use `{a}`, `{b}` etc. in the prompt where params are declared — they are sampled
from the run seed, so numbers differ between runs (keeps tests out of training data
in spirit and across repeats).

## Grader reference (pick ONE per case, or combine with multi)

| kind | use | key options |
|---|---|---|
| `exact` | whole response must equal `expected` after normalization | `expected`, `ignore_case` (1), `normalize_ws` (1), `strip` (1) |
| `last_line` | model may reason first — only the LAST non-empty line is checked | `expected` OR `pattern` (regex, full-matched), `ignore_case` (1), `ends` (0: when 1, the line only has to END with the answer, e.g. "The plural is: cats"; use it when knowledge is tested, not brevity). Strips `answer:`/`odpowiedź:` prefixes, bold/italic marks and trailing punctuation |
| `contains` | term presence; fraction of `terms` found = score | `terms` (list), `require_all` (0→fractional score, 1→all-or-nothing), `forbidden` (list → 0 if hit), `ignore_case` (1) |
| `regex` | pattern found anywhere in response | `pattern`, `full` (0=search,1=fullmatch), `ignore_case` (1), `dotall` (0), `multiline` (0) |
| `json` | response parses as JSON | `type` (object/array), `required` (keys), `fields` (key=expected-value) |
| `numeric` | LAST number in response ≈ expected — tolerates prose and sentences like "the fare is 7 crowns"; `(parenthesized)` annotations are ignored | `expected` (float) OR `expr` (python expr over params, e.g. `"a*b + c"`), `rel_tolerance` (0.01), `abs_tolerance`, `strip_parens` (1) |
| `verify_script` | run bash in the case workspace | `command` (inline bash) — prints `SCORE=0.x` for partial credit, else exit 0=pass. Env: `$QSIEVE_WORKSPACE`, `$QSIEVE_RESPONSE_FILE` (model's final text), `$QSIEVE_TEST_DIR`, `$QSIEVE_CASE_ID`, `$QSIEVE_PARAMS_JSON` (sampled params — a verifier can recompute ground truth from them) |
| `manual` | subjective — routes to human review queue | `rubric` (REQUIRED: scoring guide for reviewer), `reference` (model answer) |
| `multi` | weighted combo | `graders:` list of nested graders, each may set `weight` |

## Choosing the right grader — rules learned from real runs

- **Prefer `last_line` over `exact`.** Even small models emit reasoning before the
  answer ("Therefore X. → x"). `exact` scores that 0 even when correct.
- When using `exact`/`last_line`, ALWAYS instruct the model in the prompt:
  "answer with ONLY the final answer on the last line" (or Polish equivalent).
- For free-text correctness (explanations, idioms): `contains` with several
  synonym stems (`[złośc, gniew, poirytow]`) or `regex` — never `exact`.
- For "what is X" facts: `last_line` + `pattern` regex alternatives
  (`(z )?młodym studentem`) to accept valid grammatical variants.
- For sums/proofs/writing quality: `manual` with a concrete rubric and a reference
  answer — a human completes the score in the review queue.
- For math with seeded params: `numeric` + `expr` so the expected value is
  computed from the SAME sampled params the model saw.
- **Closed-world design**: put ALL needed knowledge in the prompt (invented rules,
  fictional systems). This measures in-context reasoning, not memorization.
- Language consistency matters: Polish tests should have instructions in Polish —
  models follow format instructions better in their strong language.
- Keep cases small and independent; 4–8 cases per test is a good default.

## Agentic tests (runner: opencode)

The model drives OpenCode headless in a temp workspace (edit files, run commands,
~2 min per case). A single YAML file carries everything via inline `workspace:`:

```yaml
id: agentic-fix-avg
name: "Agentic: fix the average() bug"
category: agentic/coding
runner: opencode
defaults: {temperature: 0.0, seed: 42, timeout_s: 900}
cases:
  - id: fix-average
    prompt: |
      The function `average` in stats.py is broken — it returns the sum, not
      the mean. Fix it. Do not modify test_stats.py.
    workspace:                     # files materialized into the temp workspace
      stats.py: |
        def average(xs):
            return sum(xs)
      test_stats.py: |
        from stats import average
        def test_avg():
            assert abs(average([1,2,3]) - 2.0) < 1e-9
    grader:
      kind: verify_script
      command: python -m pytest test_stats.py -x -q && echo "SCORE=1.0"
```

- The workspace is a temp dir — agents get a clean room, results are discarded.
- The verifier runs AFTER the agent finishes, with cwd = the workspace.
- Do not write a time limit into the prompt: the runner adds the case's
  `timeout_s` to every OpenCode task, and that an unfinished session scores 0.
- For OpenCode, a top-level verify_script grader may set `diagnose_timeout: true`
  to also inspect unfinished work after an agent timeout. This adds verifier
  runtime (set its own timeout_s) and stores progress in grader details.
  The case stays timed out and scores zero. Aborts skip verification.
- Note honestly in `description` that agentic success requires structured
  tool-calling; many small models fail at ~0 — that is real signal.

## Complete minimal example

```yaml
id: en-math-gridwalk
name: "Grid walk: invented moves"
description: Follow invented movement rules on a grid. Closed-world reasoning.
category: logic/spatial
tags: [english, anti-contamination]
runner: chat
defaults: {temperature: 0.0, seed: 42, num_ctx: 8192, timeout_s: 900}
cases:
  - id: zig-walk
    params:
      n: {type: int, min: 3, max: 8}
    prompt: |
      On a grid, a "zig" moves you {n} cells up then 1 right, and a "zag"
      moves you 2 down. Start at row 0. You do one zig then two zags.
      What is your final row?
      IMPORTANT: answer with ONLY the row number on the last line.
    grader:
      kind: numeric
      expr: "n - 4"
```

- `labels` values may be scalars or lists (`domain: [logic, math]`).
  Keys/values must match `[a-z0-9._-]+`, lowercase.
- Label conventions: `origin` (ai|human) is the provenance marker — agents MUST
  set `origin: ai`. `domain` and `lang` are conventions, not enforced values.

## Filtering the API (labels + name search)

All `/api/*` endpoints need `Authorization: Bearer <token>` — the daemon
token lives at `~/.config/quantsieve/token` (`qsieve token` prints it).

Tests and leaderboard results are filterable — same semantics everywhere:
OR within a key, AND across keys. `key` alone = "has the key";
`key:_none` = "lacks the key". `q` = comma-separated substrings on
id/name/category (OR).

- `GET /api/tests?labels=domain:linguistics,lang:pl` — tests matching
- `GET /api/tests?labels=origin:ai&q=idiomy,zibble` — AI-authored, named …
- `GET /api/leaderboard?labels=domain:logic` — scores restricted to those tests
- `GET /api/labels` — the whole vocabulary: `{labels: {key: {value: count}}}`

CLI equivalents: `qsieve list tests --labels domain:logic --q zibble`,
`qsieve list labels`. The leaderboard UI encodes the same filters in the URL:
`#/?labels=domain:linguistics,lang:pl&q=idiomy`.

Now produce the test YAML. Aim for discriminating difficulty: easy enough that a
good model can pass, specific enough that a weak model fails.
