# QuantSieve

*Sieć do przeczesywania małych lokalnych LLM-ów.* A benchmark harness for
small local LLMs — designed for models in the ~3B–40B range across
different quantizations, with first-class support for Polish-language
evaluation and agentic tasks via OpenCode.

## Goals

- **Tests are data, not code.** Every test is a plain YAML file. Adding a
  test requires zero programming — write the YAML by hand or use the web
  UI's wizard, which generates and validates the same format.
- **Deterministic grading first.** Graders are mechanical (`exact`,
  `contains`, `regex`, `json`, `numeric`, `verify_script`) so results are
  reproducible. Anything subjective goes to a built-in **human review
  queue** in the UI — the human score always overrides the auto score.
  There is no LLM-as-judge: a benchmark should not silently depend on
  another model's opinions.
- **Anti-contamination.** The flagship tests use *invented systems*
  (a made-up game, made-up operators, a fictional article) so memorized
  knowledge cannot leak in. Seeded `params` regenerate numbers every run.
- **Reproducibility.** Every run stores the model's digest, quantization
  level, parameter size, Ollama version, hardware string, seed and all
  generation options.
- **Two runners.** `ollama` — direct prompt/response. `opencode` —
  agentic tasks executed by OpenCode in headless mode inside disposable
  workspace sandboxes.

## Architecture

```
┌─────────────┐   ┌──────────────────────────────────┐
│  qsieve CLI │   │            Web UI                │
│  (typer)    │   │  vanilla HTML/JS/CSS + SSE       │
└──────┬──────┘   └───────────────┬──────────────────┘
       │   shared engine          │  FastAPI (REST+SSE)
┌──────▼──────────────────────────▼──────────────────┐
│  Runner: run = {tests × model}, per-case streaming │
│  ┌──────────────┐            ┌──────────────────┐  │
│  │ Ollama chat  │            │ opencode run     │  │
│  │ /api/chat    │            │ --standalone     │  │
│  │ TTFT, tok/s  │            │ --auto --format  │  │
│  └──────────────┘            │ json, temp dir   │  │
│                              └──────────────────┘  │
│  Graders → SQLite (runs, case_results, reviews)    │
└────────────────────────────────────────────────────┘
```

- **Source of truth for tests:** the filesystem. Scanned in order —
  `./tests/` (cwd), `~/.local/share/quantsieve/tests/` (user tests; this
  is where the UI writes new tests), `qsieve/builtin_tests/` (shipped
  corpus). First directory wins on duplicate ids.
- **Source of truth for results:** SQLite at
  `~/.local/share/quantsieve/qsieve.db`.
- **Config:** `~/.config/quantsieve/config.toml` and/or `QSIEVE_*` env vars
  (`QSIEVE_OLLAMA_URL`, `QSIEVE_HOME`, `QSIEVE_PORT`).

## Install

```bash
cd quant_sieve
uv tool install .          # gives you `qsieve` on PATH
qsieve init                # creates data dirs + default config
qsieve serve               # http://127.0.0.1:8399
```

On first start the daemon prints two lines — open the `login →` URL in
your browser and you're in:

```
QuantSieve → http://127.0.0.1:8399
login → http://127.0.0.1:8399/?token=27c37233…
```

### The token

QuantSieve is a localhost-only server protected by a single token —
anyone with it can launch runs, pull or delete models and write tests,
so treat it like a password.

- Lives at `~/.config/quantsieve/token` (auto-generated, chmod 600,
  never committed). `qsieve token` prints it + a fresh login URL;
  `qsieve token --rotate` invalidates it and mints a new one (applies to
  running daemons on the next request — no restart).
- The browser stores it as an HttpOnly cookie after the first `?token=`
  or `/login` sign-in — you won't type it again.
- API clients send `Authorization: Bearer <token>` — only `/api/health`,
  `/api/login` and the login page's static assets are reachable without it.
- Host and Origin headers are checked: non-localhost Host is refused,
  and mutating requests with a non-local Origin are dropped (drive-by
  POST and DNS-rebinding guards).

Dev mode without installing: `uv run qsieve serve`.

## Agent skill — `skills/quantsieve/`

`skills/quantsieve/SKILL.md` teaches an agent to drive QuantSieve:
authoring tests (via the canonical `qsieve agent-prompt` spec), running
benchmarks, judging the review queue, managing models, and the GPU
etiquette that keeps timings honest.

Install into your agent's skills directory — symlink stays synced:

```bash
ln -s /path/to/quant_sieve/skills/quantsieve ~/.agents/skills/quantsieve
ln -s /path/to/quant_sieve/skills/quantsieve ~/.claude/skills/quantsieve
# or: cp -r skills/quantsieve ~/.agents/skills/quantsieve
```

Agents that scan the repo need no install — `AGENTS.md` points at the
skill, and `qsieve agent-prompt` always prints the current test spec.

## CLI

```bash
qsieve list tests                     # all discovered tests
qsieve list models                    # ollama models w/ size & quant
qsieve list runs                      # run history
qsieve run -t pl-* -t en-logic-* -m qwen3.8:27b [-m llama3.2:3b]
qsieve leaderboard                    # score matrix
qsieve results -r <run_id> [-v]       # per-case outputs
qsieve validate tests/my-test.yaml    # lint a test file
qsieve token                          # auth token + one-click login URL
qsieve serve [--port 8399]
```

## Web UI

- **Dashboard** — leaderboard: models × tests, category groups, overall
  score (mean of category means), pending-review markers.
- **Tests** — browse, inspect prompts/graders, **New test** wizard
  (form → live YAML preview → server-side validation → save).
  The wizard supports **agent-assisted authoring**: a "copy agent spec"
  button grabs the full test-authoring spec (also available as
  `qsieve agent-prompt`) so a coding agent can generate a test; paste the
  result or drop a `.yaml` file and **load into form** validates it and
  hydrates the form — complex cases (`multi` graders, inline `workspace`
  files) are kept as raw YAML. **Discard** abandons the draft; user tests
  can be deleted from the test detail page.
- **Launch** — pick tests and models, set seed/temperature/ctx/timeout.
- **Runs** — live progress via SSE (responses stream into the page),
  per-case prompt/response/timing/grader detail, human score override.
- **Review** — the human-review queue: prompt, response, rubric and
  reference answer side by side, 0–100 slider, `←`/`→` to adjust,
  `Enter` to save & advance.
- **Compare** — side-by-side model matrices with category means.

## Test format

Single file `tests/<id>.yaml` (prompt tests) or a directory
`tests/<id>/test.yaml` + assets (agentic tests):

```yaml
id: pl-ortografia-01
name: "Ortografia: podstawy"
description: "Correct common Polish spelling errors."
category: polish/ortografia          # groups leaderboard columns
tags: [polish, spelling]
runner: ollama                       # ollama | opencode
defaults: {temperature: 0.0, seed: 42, num_ctx: 8192, timeout_s: 300}
cases:
  - id: case-1
    prompt: |
      Popraw błędy: „Wzęłem tę książke."
    params:                          # optional seeded template vars
      a: {type: int, min: 1, max: 9} # rendered into {a} in the prompt
    grader:
      kind: contains
      terms: [wziąłem, książkę]
      forbidden: [wzęłem]
```

### Graders

| kind | options | notes |
|---|---|---|
| `exact` | `expected`, `ignore_case`, `normalize_ws` | whole response must equal `expected` — strict format test |
| `last_line` | `expected` or `pattern`, `ignore_case` | last non-empty line must match — tolerates reasoning above |
| `contains` | `terms`, `forbidden`, `require_all` | fraction of terms found |
| `regex` | `pattern`, `full`, `ignore_case` | search or fullmatch |
| `json` | `type`, `required`, `fields` | extracts first JSON from response |
| `numeric` | `expected` or `expr`, `rel_tolerance`, `abs_tolerance` | `expr` evaluates over case params |
| `verify_script` | `script` (file in test dir) or `command` | runs in workspace; `SCORE=<0..1>` line or exit code |
| `manual` | `rubric`, `reference` | sends the case to the human Review queue |
| `multi` | `graders` (list, each with `weight`) | weighted combination of any of the above |

`verify_script` environment: `QSIEVE_WORKSPACE` (the agent's workspace),
`QSIEVE_TEST_DIR` (test assets — keep verifiers *here* so the model under
test can't edit its own grader), `QSIEVE_RESPONSE_FILE`.

### OpenCode tests

Set `runner: opencode` and provide `workspace/` assets in the test
directory (or inline `workspace: {file: content}` per case). Each case
runs `opencode run --standalone --auto --format json --model
ollama/<model>` in a fresh temp dir; the provider config for the model
under test is injected automatically. Grade with `verify_script`.

## Starter corpus

| id | category | what it measures |
|---|---|---|
| `en-logic-zibble` | english/logic | rule-following in an invented game |
| `en-logic-syllogism` | english/logic | formal validity vs believability |
| `en-math-operators` | english/math | invented operators, seeded params |
| `en-instr-json` | english/instruction | strict JSON format compliance |
| `en-summarize` | english/summarization | fresh-article summary + review |
| `pl-ortografia` | polish/ortografia | ó/u, ż/rz, łączna/rozdzielna |
| `pl-odmiana` | polish/gramatyka | declension through cases |
| `pl-idiomy` | polish/idiomy | idiom semantics |
| `pl-wiedza-regionalna` | polish/wiedza | Polish admin/geo facts |
| `pl-streszczenie` | polish/streszczenie | fresh-article summary + review |
| `pl-pismo-urzedowe` | polish/pisanie | formal letter drafting |
| `pl-redakcja` | polish/redakcja | colloquial → formal register |
| `pl-tlumaczenie` | polish/tlumaczenie | EN→PL translation |
| `agentic-*` | agentic/coding | OpenCode: fix code, write scripts |

### Frontier agent benchmark

[agentic-frontier](benchmarks/agentic-frontier/test.yaml) is an optional
four-case suite for models that saturate the introductory OpenCode tasks.
Copy the entire directory to the configured QuantSieve home once. For
example, on a fresh install using the default data directory, run

```bash
uv run qsieve validate benchmarks/agentic-frontier/test.yaml
mkdir -p ~/.local/share/quantsieve/tests
cp -r benchmarks/agentic-frontier ~/.local/share/quantsieve/tests/
uv run qsieve run -t agentic-frontier -m qwen3.8-256k:27b -m qwen4-256k:35b-a3b-q4_K_M
```

| Case | What distinguishes a complete solution |
|---|---|
| `kiln` | Exact job selection, setup costs, dependencies and stable tie-breaking after waiting |
| `live-wires` | Dynamic connectivity with deletions and component-local contradictions |
| `derivations` | Minimum-cost parsing and multiplicities with nullable symbols and cycles |
| `time-map` | Immutable range edits, overlapping copies and three-way conflict tracking |

Frontier v2 allows 25 minutes for `time-map` and 15 minutes each for the
other tasks. To refresh just that case after a v1 run, use
`uv run qsieve run -t agentic-frontier -c time-map -m qwen3.8-256k:27b`.

Each task earns 20 points per fully correct group. The suite score is the
mean of all four tasks. The verifier uses fixed inputs (generator seed
314159), so changing the launch seed leaves the checks unchanged. Compare
runs on the same host. Each group has an eight-second execution budget
after the agent finishes writing its solution. The verifier requires
Linux with bubblewrap, user namespaces and Python 3.11+ at
`/usr/bin/python3`. It runs each submission with a read-only workspace
and no network. Inspect the verifier stdout in case details for the
first mismatch in each group. On timeout, Frontier grades the unfinished
workspace for diagnosis before cleanup. Use `qsieve results -r RUN_ID -v`
to see the group results. The timeout still scores zero on the leaderboard.

## Assumptions & non-goals (v1)

- Local-first: Ollama and OpenCode on the same machine. The UI/API is
  token-protected (see Install → The token) and localhost-bound — if you
  need remote access, put it behind your own proxy *and* keep auth on.
- One concurrent run by default (VRAM safety); raise
  `max_concurrent_runs` in config if your GPUs allow more. Extra launches
  queue — runs execute strictly one at a time.
- A run owns the GPUs alone: when it starts it **evicts every other
  resident model** (a mid-session OpenCode/chat model gets unloaded), and
  using ollama *during* a run pollutes timings and fights for VRAM. Launch
  benchmarks on an idle daemon.
- Scores are per-test averages; "overall" is the mean of category means
  so no single category dominates. ELO/pairwise methods are out of scope.
- Human review is manual by design — flagged cases show ⧖ until scored.

## Roadmap ideas

- HTML report export, pairwise ELO, seeded param *sweeps*, multi-turn
  test format, `pip install`/`pipx` publishing, remote Ollama hosts.
