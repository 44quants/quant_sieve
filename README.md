# QuantSieve

**Find out which local LLM is the best one for your own computer.** QuantSieve
runs the same tests on every model you have, across engines and quantizations:
every ollama model, and anything served by llama.cpp, Basalt, vLLM or another
OpenAI-compatible server. It shows quality next to speed, memory and energy,
and has tests in Polish and agentic coding tasks via OpenCode.

![Models compared by test category](docs/img/compare.png)

**Speedtest** replays the runs as a race. Every robot is a model, every color on
the track is a test, and the strips below show what each model is working on:

![Five models racing over the same tests in Speedtest](docs/img/speedtest.png)

*Results from the author's own computer, December 2026.*

You need Linux, Python 3.11 or newer, [uv](https://docs.astral.sh/uv/), and
ollama or another inference server. [bubblewrap](https://github.com/containers/bubblewrap)
is needed for the tests that run code, OpenCode for the agentic ones, and an
NVIDIA card for the memory and energy figures.

## Goals

- **Tests are data, not code.** Every test is a plain YAML file. Adding a
  test requires zero programming — write the YAML by hand or use the web
  UI's wizard, which generates and validates the same format.
- **Deterministic grading first.** Graders are mechanical (`exact`,
  `contains`, `regex`, `json`, `numeric`, `verify_script`) so results are
  reproducible. Anything subjective goes to a built-in **human review
  queue** in the UI — the human score always overrides the auto score.
  A strong local model can judge that queue when you ask it to
  (`qsieve judge`); it never happens on its own, its verdicts are marked
  `[judge <model>]`, and you can override them.
- **Anti-contamination.** The flagship tests use *invented systems*
  (a made-up game, made-up operators, a fictional article) so memorized
  knowledge cannot leak in. Seeded `params` regenerate numbers every run.
- **Reproducibility.** Every run stores the model's digest, quantization
  level, parameter size, engine and its version, hardware string, seed and
  all generation options, and what the run cost: video memory, RAM, power
  and energy of GPUs and processor, the highest clock.
- **Two runners.** `chat` — direct prompt/response. `opencode` —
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
│  │ chat         │            │ opencode run     │  │
│  │ (streamed)   │            │ --standalone     │  │
│  │ TTFT, tok/s  │            │ --auto --format  │  │
│  └──────┬───────┘            │ json, temp dir   │  │
│         │                    └────────┬─────────┘  │
│  Engines: ollama │ servers (llama.cpp, Basalt, …)  │
│  one owner for the GPUs: the others are unloaded   │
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
  (`QSIEVE_OLLAMA_URL`, `QSIEVE_HOME`, `QSIEVE_PORT`). A file that cannot
  be read is an error, not a silent return to defaults.

## Install

```bash
git clone https://github.com/44quants/quant_sieve.git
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

### Keep it running

```bash
qsieve service show        # print the systemd user unit
qsieve service install     # start it now and at every login
qsieve service uninstall
```

One daemon serves one database; a second one refuses to start.

### Energy

Every run records what the graphics cards used (nvidia-smi). The processor
counts its own energy too, but the kernel shows that to root only. This opens it
to the `wheel` group, once and for good:

```bash
sudo cp deploy/60-cpu-power.rules /etc/udev/rules.d/
sudo udevadm control --reload
sudo udevadm trigger --action=change --subsystem-match=powercap
```

Once is enough for QuantFlow, QuantFit and QuantSieve, and you must be in `wheel`
(`id` shows it). It asks for your password to copy the file; the password isn't
stored, and the apps never run as root. The counter is locked by default because
precise power readings can give away secrets of other programs (CVE-2020-8694);
members of `wheel` can become root anyway. To undo it:
`sudo rm /etc/udev/rules.d/60-cpu-power.rules`, then reboot.

It matters most for models that run partly on the processor. Without it, and in
runs from before, energy means the graphics cards only, and the pages say "GPU".
Compare such runs by their GPU figures. Board, memory, drives, fans and the
power supply's losses are never included: nothing inside a PC measures them.

### Sandbox

Code written by a model runs inside [bubblewrap](https://github.com/containers/bubblewrap),
both while the agent works and when `verify_script` grades it. It sees a
read-only system, an empty home and its own workspace. Other disks,
credentials and secret environment variables are hidden, and grading has
no network. Install `bubblewrap` for the tests that run code; the others
work without it. `allow_unsandboxed = true` in the config runs such code
with your full rights instead. Do that only on a throwaway machine.

## Models outside ollama

Any inference server with an OpenAI-compatible API can be tested. Start it
once and let QuantSieve write the entry for `config.toml`:

```bash
llama-server -m /models/qwen4.gguf --port 8081 -c 32768 &
qsieve servers 127.0.0.1:8081
```

```toml
[[servers]]
name = "qwen4:35b-a3b-q4"            # the model's name in every table
url = "http://127.0.0.1:8081"
start = "llama-server -m /models/qwen4.gguf --port 8081 -c 32768"   # optional
```

With `start`, the server runs only while it is needed. The command may stay in
the foreground, as above, or return once the server is up; in that case add
`stop`, the command that ends it. Without `start` you run the server yourself.

| setting | meaning |
|---|---|
| `name`, `url` | required |
| `start`, `stop`, `start_timeout_s` | commands, and how long loading may take (600) |
| `model` | the id in `/v1/models`; needed when servers share an address |
| `request` | table added to every request, e.g. `{reasoning_effort = "low"}` |
| `api_key_env` | name of the environment variable that holds the key |
| `files` | paths of the model on disk. Only used to delete them together with the model; needed when `start` is a script, because `-m file.gguf` in it is found by itself |
| `engine`, `quant`, `params`, `family`, `size_gb`, `num_ctx` | shown in the UI; most are read from the server when it tells them |

Ollama and such servers want the same video memory. So before a run (or a judge
job) QuantSieve unloads ollama's models and stops the other local servers of
your config, waits until the memory is really free, and then starts what the run
needs. A server that was already up is used as it is and stays up afterwards. If
another program holds more than 1 GB of video memory, the run goes on and carries
a note that its timings are less reliable.

A server's context window is fixed when it starts, so `num_ctx` of a test does
not apply there; the run records the real one. `qsieve servers` lists the
configured servers and their state.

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
qsieve models                         # models of all engines w/ size & quant
qsieve export <model>                 # all its results as a zip
qsieve delete <model>                 # model, files and results; asks first
qsieve servers [address]              # servers and their state, or a config entry for one
qsieve list runs                      # run history
qsieve run -t pl-* -t en-logic-* -m qwen3.8:27b [-m llama3.2:3b]
qsieve leaderboard [--tests]          # scores per group, or per test
qsieve results -r <run_id> [-v]       # per-case outputs
qsieve validate tests/my-test.yaml    # lint a test file
qsieve judge -m <strong model>        # score the review queue
qsieve regrade [--write]            # corrected a grader? score the stored answers again
qsieve status [-w 5]                  # what is running, what is in VRAM
qsieve token                          # auth token + one-click login URL
qsieve serve [--port 8399]
```

`qsieve run` exits with 0 when every run completed, 2 when one failed and
130 on Ctrl-C.

## Web UI

- **Compare** — the sieve: each case is a grain, passed ones fall through
  the mesh, failed ones stay caught on it; hover for the test, click for
  its cases. Below it, models × tests with category groups and the overall
  score (mean of category means), in either orientation. A model that ran less
  than 80% of the tests is listed after the others, with its coverage. At the
  bottom, quality against speed: which model is the best choice at each pace.
- **One model** — click a row: its place, speeds, memory, energy per case,
  score per category against the other models, and the cases where it differs
  from them the most.
- **Tests** — browse, inspect prompts/graders, **New test** wizard
  (form → live YAML preview → server-side validation → save).
  The wizard supports **agent-assisted authoring**: a "copy agent spec"
  button grabs the full test-authoring spec (also available as
  `qsieve agent-prompt`) so a coding agent can generate a test; paste the
  result or drop a `.yaml` file and **load into form** validates it and
  hydrates the form — complex cases (`multi` graders, inline `workspace`
  files) are kept as raw YAML. **Discard** abandons the draft; user tests
  can be deleted from the test detail page (they move to `trash/` in the
  data directory).
- **Launch** — pick tests and models of any engine; shows how many cases that
  is and about how long it takes, from earlier runs.
- **Runs** — live progress via SSE (responses stream into the page),
  per-case prompt/response/timing/grader detail, human score override.
- **Review** — the human-review queue: prompt, response, rubric and
  reference answer side by side, 0–100 slider, `←`/`→` to adjust,
  `1`–`9` and `0` for 10–100, `Enter` to save & advance.
- **Speedtest** — lap times over the same tests, live runs on the track,
  and replays that race several models.
- **The label in the top right corner** — hover or click it for the running
  test, the graphics cards, and every Ollama model and server with its state.

## Test format

Single file `tests/<id>.yaml` (prompt tests) or a directory
`tests/<id>/test.yaml` + assets (agentic tests):

```yaml
id: pl-ortografia-01
name: "Ortografia: podstawy"
description: "Correct common Polish spelling errors."
category: polish/ortografia          # groups leaderboard columns
tags: [polish, spelling]
runner: chat                         # chat | opencode ("ollama", the old name of chat, still works)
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
| `last_line` | `expected` or `pattern`, `ignore_case`, `ends` | last non-empty line must match — tolerates reasoning above; with `ends: true` the line only has to end with the answer |
| `contains` | `terms`, `forbidden`, `require_all` | fraction of terms found |
| `regex` | `pattern`, `full`, `ignore_case` | search or fullmatch |
| `json` | `type`, `required`, `fields` | extracts first JSON from response |
| `numeric` | `expected` or `expr`, `rel_tolerance`, `abs_tolerance` | `expr` evaluates over case params; reads `1,000`, `1 000` and `−5` |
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
qsieve/<model>` in a fresh temp dir; the provider config for the model
under test is injected automatically. Grade with `verify_script`.

## Starter corpus

| id | category | what it measures |
|---|---|---|
| `en-logic-zibble` | english/logic | rule-following in an invented game |
| `en-logic-syllogism` | english/logic | formal validity vs believability |
| `en-opus-tricky` | english/tricky | "Opus 5.6 Tricky Questions": 20 short questions with a trap (logic, maths, code, physics); the right answers are recomputed in `tests/test_tricky.py` |
| `en-logic-depth` | english/logic | multi-step deduction on an invented metro map |
| `en-code-extract` | english/coding | writes a Python function, which is then run and checked |
| `en-math-operators` | english/math | invented operators, seeded params |
| `en-instr-json` | english/instruction | strict JSON format compliance |
| `en-instr-gauntlet` | english/instruction | output rules that get stricter: word counts, forbidden letters, a fixed form |
| `en-summarize` | english/summarization | fresh-article summary + review |
| `pl-ortografia` | polish/ortografia | ó/u, ż/rz, łączna/rozdzielna |
| `pl-odmiana` | polish/gramatyka | declension through cases |
| `pl-formy-trudne` | polish/gramatyka | rare and irregular forms |
| `pl-idiomy` | polish/idiomy | idiom semantics |
| `pl-wiedza-regionalna` | polish/wiedza | Polish admin/geo facts |
| `pl-streszczenie` | polish/streszczenie | fresh-article summary + review |
| `pl-pismo-urzedowe` | polish/pisanie | formal letter drafting |
| `pl-redakcja` | polish/redakcja | colloquial → formal register |
| `pl-tlumaczenie` | polish/tlumaczenie | EN→PL translation |
| `agentic-*` | agentic/coding | OpenCode: fix code, write scripts |

### Optional suites

`benchmarks/` holds harder suites that are not installed by default. Copy the
ones you want into the `tests` folder of your QuantSieve home:

```bash
cp -r benchmarks/{agentic-forge,agentic-frontier,en-logic-crucible} ~/.local/share/quantsieve/tests/
```

| Suite | What it checks |
|---|---|
| `agentic-forge` | five OpenCode tasks that follow a written spec: a stack machine, an expiring store, a config merge, a parser, an optimizer |
| `agentic-frontier` | four harder OpenCode tasks, see below |
| `en-logic-crucible` | eleven simulation and search puzzles with new numbers for each seed |

After changing a suite here, copy it again: runs use the copy.

All suites and their graders are public, so that anyone can repeat a result.
Several graders calculate the right answer, so they contain solutions. A model
trained on this repository could have seen them: keep that in mind when you
compare models released after December 2026, and don't give a model
under test access to this folder.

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

Frontier v3 allows 60 minutes for `kiln`, 25 for `time-map` and 15 each for
the other two. The agent is told its limit. To refresh just one case after an older run, use
`uv run qsieve run -t agentic-frontier -c kiln -m qwen3.8-256k:27b`.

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

## Exporting and deleting a model

**export** on a model's page (or `qsieve export <model>`) gives a zip with
`report.md` (a one-page summary: place, strengths and weaknesses against the
other models, speed, what it did not solve), `answers.md` (every question with
its answer), `results.csv` (one row per case) and `results.json` (everything:
all runs, thinking texts, transcripts, notes). The report compares with the
models present at that moment, so to delete several, export them all first.

**Delete** on the Launch page or the model's page (or `qsieve delete <model>`)
shows first what will go and what stays, and asks whether to export. Then it
removes for good:

- the model from Ollama, with all tags that share its weights
  (`qwen4-1m` and `qwen4-256k` are one model here; to drop a single tag use
  `ollama rm`), or
- the server's entry in `config.toml` and its model files, except files
  another configured model uses. You can keep the files.
- all its runs, answers, scores and notes. It is gone from every page.

The export is kept in `<home>/exports/`. If something fails on the way, the
results stay. Verdicts the model gave as a judge belong to the other models
and stay too, and so do database backups you made yourself.

## Answers stuck in a loop

A model that repeats itself until the time limit wastes minutes and cannot
get better. While an answer streams, the runner compresses the last 12,000
characters every 2,000; when they shrink below 6% of their size, it stops
the answer (`done_reason: loop`, shown as "stuck in a loop") and grades what
is there. Checked on 1,349 stored answers: 40 were stopped, none of them a
solved case. OpenCode (agentic) runs are not watched.

## Assumptions & non-goals (v1)

- Local-first: the engines and OpenCode on the same machine. The UI/API is
  token-protected (see Install → The token) and localhost-bound — if you
  need remote access, put it behind your own proxy *and* keep auth on.
- One concurrent run by default (VRAM safety); raise
  `max_concurrent_runs` in config if your GPUs allow more. Extra launches
  queue — runs execute strictly one at a time.
- A run owns the GPUs alone: when it starts it **evicts every other
  resident model** (a mid-session OpenCode/chat model gets unloaded) and
  stops the other configured servers; using a local model *during* a run
  pollutes timings and fights for VRAM. Launch benchmarks on an idle machine.
- Scores are per-test averages, weighted by `weight` of the cases; "overall" is the mean of category means
  so no single category dominates. ELO/pairwise methods are out of scope.
- Human review is manual by design — flagged cases show ⧖ until scored.

## Roadmap ideas

- HTML report export, pairwise ELO, seeded param *sweeps*, multi-turn
  test format, `pip install`/`pipx` publishing, remote Ollama hosts.

## Support

This is a personal project, and **support is best effort**: I read issues when I
have time, and can't promise answers, fixes or dates. Bug reports, new tests and
corrections to graders are welcome. Remove your token and private paths from logs
before you post them.

## License

Copyright (C) 2026 Krzysztof Suchcicki. QuantSieve, including its tests and
graders, is free software under the [GNU AGPL, version 3 or later](LICENSE): you
may use, change and share it. If you pass on a modified version, or let others use
one over a network, offer them its source code under the same license. It comes
without any warranty.

Part of [44quants](https://github.com/44quants).
