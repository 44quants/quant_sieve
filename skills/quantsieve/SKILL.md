---
name: quantsieve
description: Drive QuantSieve, a benchmark harness for local LLMs (ollama, llama.cpp, Basalt, any OpenAI-compatible server) — author YAML tests, run model benchmarks, judge the review queue, manage models. Use when asked to benchmark/compare local models, write a qsieve test, run a test suite, review or judge flagged cases, or pull/manage ollama models. Triggers: "benchmark X", "write a test for qsieve", quantsieve, qsieve, "compare models", review queue, "score this model", leaderboard.
---

# QuantSieve — agent playbook

QuantSieve evaluates local LLMs via deterministic graders. Models come
from ollama or from `[[servers]]` in config.toml (`qsieve servers`). Tests are plain YAML; runs serialize on the GPU; anything a
grader can't decide lands in a review queue. Server `qsieve serve`
→ :8399; SQLite `~/.local/share/quantsieve/qsieve.db`; machine manifest
`GET /api/agent`.

**Auth**: every endpoint needs `Authorization: Bearer <token>` — token
at `~/.config/quantsieve/token` (`qsieve token` prints it + a login URL).
Browser login: `/login` or the `?token=` URL.
Set once per session: `H="Authorization: Bearer $(qsieve token | head -1 | awk '{print $2}')"`.

## Workflows

### Run a benchmark

```bash
qsieve run -t 'pl-*' -t en-logic-syllogism -m qwen3.8:27b     # foreground, streams
qsieve run -t agentic-forge -m qwen4:35b-a3b-q4_K_M -c vm-opt  # one case only
# API subset: options.cases = {test_id: [case_id,...]}; UI: ↻ on a case row
qsieve status [-w 5]     # live: resident VRAM models, running case, queue
qsieve leaderboard [--tests] ; qsieve results -r <run_id> [-v]
# or API (returns immediately, queued):
curl -H "$H" -X POST localhost:8399/api/launch --json '{"tests":["en-logic-syllogism"],"models":["qwen3.8:27b"],"options":{"seed":42}}'
curl -H "$H" localhost:8399/api/runs/<id>          # poll until "active": false
```

### Author a test

1. **Get the canonical spec**: `qsieve agent-prompt` prints
   `qsieve/agent_instructions.md` — the full authoring contract
   (file format, graders, params, opencode runner). Read it; do not guess
   field names. This SKILL does not duplicate it.
2. **Write one YAML** — prompt test: single file; agentic (`runner:
   opencode`): `tests/<id>/test.yaml` + `workspace/` assets.
3. **Validate**: `qsieve validate <file>` or
   `POST /api/tests/validate` — always before saving.
4. **Save to the user store** `~/.local/share/quantsieve/tests/<id>.yaml`
   — never into `qsieve/builtin_tests/` (package corpus).

### Judge / review flagged cases

Cases a grader can't decide sit in review (`status: needs_review`):

```bash
qsieve judge -m qwen4-256k:35b-a3b-q4_K_M     # whole queue with a strong model
qsieve judge -m <model> -r <run_id>           # one run's pending
# API: POST /api/review/judge · GET /api/review/judge · POST /api/review/judge/abort
#     · GET /api/review · POST /api/review {result_id,score,note}
```

A human can still override afterwards — judge notes get a `[judge <m>]`
prefix.

### Manage models

```bash
curl -H "$H" localhost:8399/api/models
curl -H "$H" -X POST localhost:8399/api/models/pull --json '{"name":"qwen3.8:27b"}'
curl -H "$H" localhost:8399/api/models/<name>/removal      # what a delete would remove
curl -H "$H" -X DELETE localhost:8399/api/models/<name>    # model AND results, for good; only when the
                                                  # user asks. Saves an export first (?export=false: not)
```

## Semantics that bite

- **Deterministic grading first** — `exact`/`last_line`/`contains`/
  `regex`/`json`/`numeric`/`verify_script`. Reach for `manual` (human
  review queue) or `multi` (weighted mix) only when mechanical grading
  can't decide. Scores are means; "overall" = mean of category means.
- **`labels.origin: ai` is REQUIRED** on agent-authored tests — the
  leaderboard filters on it.
- **Anti-contamination**: use `params` (seeded sampling) for numbers and
  invented systems/words rather than real knowledge — memorized content
  ruins a benchmark's signal.
- **`timeout_s: 900`** for thinking models — they are slow; short
  timeouts silently zero scores.
- **`verify_script`** runs in the case workspace; env:
  `QSIEVE_WORKSPACE`, `QSIEVE_TEST_DIR` (put verifiers here — the model
  under test must not edit its own grader), `QSIEVE_RESPONSE_FILE`,
  `QSIEVE_CASE_ID`, `QSIEVE_PARAMS_JSON` (the case's sampled params —
  lets a verifier recompute the ground-truth answer for param cases).
  Emit `SCORE=<0..1>` or use exit code. It runs sandboxed: no network,
  empty home, no other disks.
- **Duplicate test ids**: first dir wins — `./tests/` (cwd) →
  `~/.local/share/quantsieve/tests/` → builtin. Shadowing is silent.
- **`runner: opencode`** tests need a workspace (dir or inline files) and
  usually `verify_script` — the model acts in a disposable sandbox, you
  grade the filesystem.

## GPU etiquette — non-negotiable

- Runs serialize on a file lock: fire batches freely, they execute one at
  a time (`status: queued`).
- **A run evicts every resident ollama model, stops other configured
  servers** and owns the GPUs — don't use local models concurrently (unloads AND pollutes
  the timings being measured).
- Energy is GPU + processor (`gpu_wh` + `cpu_wh` in a run's telemetry). Runs
  without `cpu_wh` counted the GPUs only; compare those by `gpu_wh`.
- Benchmark on an idle daemon; a QuantFlow agent run on the same box
  will get evicted by a benchmark launch.
