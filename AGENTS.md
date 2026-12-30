# AGENTS.md — driving QuantSieve as an agent

QuantSieve is a benchmark harness for local LLMs: ollama models and any
OpenAI-compatible server (llama.cpp, Basalt, vLLM), as chat runs and
OpenCode agentic runs. You can drive it fully headless via REST API or CLI —
no browser needed.

## Quick orientation

Authoring tests or driving benchmarks? `skills/quantsieve/SKILL.md` is
the distilled playbook — workflows, graders, GPU etiquette.

- **Server**: `uv run qsieve serve` → `http://127.0.0.1:8399`
- **Auth**: every endpoint needs the daemon token — Bearer header or
  `qsieve_token` cookie; `?token=` query param also works (one-click login
  URL). Token at `~/.config/quantsieve/token` (mode 600);
  `qsieve token` prints it + login URL; `qsieve token --rotate`
  invalidates it and mints a new one (applies to running daemons on the
  next request — the middleware re-reads the file on mtime change).
  `/login` is the browser page;
  only `/api/health`, `/api/login` and login-flow assets are public.
- **Machine-readable manifest**: `GET /api/agent` — endpoints, concepts,
  workflows in one JSON doc. Start there.
- **OpenAPI**: `/openapi.json`, interactive docs at `/docs` (both auth-gated)
- **Test-authoring spec for agents**: `qsieve agent-prompt` (also
  `qsieve/agent_instructions.md`) — write a YAML test, validate with
  `qsieve validate <file>` or `POST /api/tests/validate`
- **Data**: SQLite at `~/.local/share/quantsieve/qsieve.db` by default —
  the whole home dir relocates via `home` in config.toml / `QSIEVE_HOME`.
  Use the API, not direct writes.
- **Config**: `~/.config/quantsieve/config.toml` (ollama_url, timeouts,
  `max_concurrent_runs`, `opencode_timeout_s`, `allow_unsandboxed`, and
  `[[servers]]` for models outside ollama, see README). A broken
  file stops qsieve with a message; it does not fall back to defaults.
- **One daemon per database** (lock on `<home>/daemon.lock`).
  `qsieve service install` runs it as a systemd user unit.

```bash
TOKEN=$(cat ~/.config/quantsieve/token)    # or `qsieve token`
H="Authorization: Bearer $TOKEN"
```

## Common tasks

### Run a benchmark

```bash
# CLI — foreground, streams progress, one run per model
uv run qsieve run -t 'pl-*' -t en-logic-syllogism -m qwen3.8:27b

# single case / subset: -c case_id or -c test_id/case_id (repeatable)
uv run qsieve run -t agentic-forge -m qwen4:35b-a3b-q4_K_M -c vm-opt

# API — returns immediately; runs queue, one GPU job at a time
curl -H "$H" -X POST localhost:8399/api/launch --json '{"tests":["en-logic-syllogism"],"models":["qwen3.8:27b"],"options":{"seed":42}}'
# subset of cases: options.cases = {test_id: [case_id, ...]}
curl -H "$H" -X POST localhost:8399/api/launch --json '{"tests":["agentic-forge"],"models":["qwen4:35b-a3b-q4_K_M"],"options":{"cases":{"agentic-forge":["vm-opt"]}}}'
curl -H "$H" localhost:8399/api/runs/<run_id>          # poll until "active": false
curl -H "$H" localhost:8399/api/runs/<run_id> | jq .cases   # per-case scores/metrics
```

### Inspect results

```bash
uv run qsieve status [-w 5]                # live view: resident models, running case, queue
uv run qsieve leaderboard [--tests]        # groups, or every test
uv run qsieve results -r <run_id> [-v]     # per-case scores + responses
curl -H "$H" localhost:8399/api/leaderboard
```

**Human verdicts carry across reruns**: tests pin `temperature:0.0 +
seed:42`, so when a rerun reproduces the exact response a human (or the
judge) already scored, the runner copies `score_human` + note onto the new
row (tagged `[carried from run <id8>]`) and marks it `scored` — no
re-review. A diverged response lands in `needs_review` as before.

**Model notes** — free remarks + the gathered review feed per model:

```bash
curl -H "$H" localhost:8399/api/models/<name>/notes
curl -H "$H" -X POST localhost:8399/api/models/<name>/notes --json '{"note":"...", "run_id":"<optional>"}'
```

### Judge cases needing review

Cases a deterministic grader can't decide land in the review queue
(`status: needs_review`). A strong model can score them — the verdict is
written through the same override path as a human (`score_human`, note
prefixed `[judge <model>]`); a human can still override afterwards.

```bash
# CLI
uv run qsieve judge -m qwen4-256k:35b-a3b-q4_K_M            # whole queue
uv run qsieve judge -m <model> --for-model qwen3.8:27b      # one model's pending
uv run qsieve judge -m <model> -r <run_id>                  # one run's pending
uv run qsieve judge -m <model> --result 12 --result 13      # specific cases
uv run qsieve regrade [-t <test>] [--write]      # grader corrected → rescore stored answers (no model runs, verdicts kept)

# API — background job, sequential
curl -H "$H" -X POST localhost:8399/api/review/judge --json '{"model":"qwen4-256k:35b-a3b-q4_K_M"}'
curl -H "$H" localhost:8399/api/review/judge            # poll {running,done,total,judged,errors,aborted}
curl -H "$H" -X POST localhost:8399/api/review/judge/abort   # cancel a running judge job
curl -H "$H" localhost:8399/api/review/count            # {n}, cheap
curl -H "$H" localhost:8399/api/review                  # the queue (rubric+reference attached)
curl -H "$H" -X POST localhost:8399/api/review --json '{"result_id":12,"score":85,"note":"ok"}'
```

### Manage models

A model is an ollama tag or the `name` of a `[[servers]]` entry; both go into
`-m` and `"models"`. `engine`, `state` (ready | loading | down | other) and
`can_start` in `/api/models` tell what you get. A server that is down with
`can_start` is started for the run and stopped after it.

```bash
uv run qsieve servers                    # configured servers + state
uv run qsieve servers 127.0.0.1:8080     # prints a [[servers]] entry for what runs there
curl -H "$H" localhost:8399/api/models/<name>/profile   # all about one model: cases vs the others, speeds, cost
curl -H "$H" localhost:8399/api/models            # + shared_with (blob sharing) + 'missing' (results
                                       #   under names no longer in ollama — renamed/deleted)
curl -H "$H" -X POST localhost:8399/api/models/pull --json '{"name":"qwen3.8:27b"}'
curl -H "$H" localhost:8399/api/models/<name>/removal   # what a delete would remove and what stays
curl -H "$H" -OJ localhost:8399/api/models/<name>/export  # all its results: report.md, answers.md, results.csv, results.json
curl -H "$H" -X DELETE "localhost:8399/api/models/<name>?export=true&files=true"
                                       # for good: ollama tags or the [[servers]] entry + model
                                       # files, and all results. Only when the user asks for it.
                                       # export=true (default) saves the zip to <home>/exports
                                       # (CLI: qsieve export / qsieve delete <name>)
curl -H "$H" -X POST localhost:8399/api/models/relink --json '{"old":"<old name>","new":"<existing tag>"}'
                                       # model renamed in ollama → move its history
                                       # onto the new tag (CLI: qsieve relink old new)
```

## GPU etiquette — READ THIS

- Runs and judge jobs serialize on a file lock: safe to fire off batches,
  they queue one at a time (`status: queued` in `/api/runs`).
- A run **evicts every other resident ollama model and stops the other
  configured local servers** when it starts (`engine/engines.py`), and owns
  the GPUs alone — do not use local models concurrently; it both unloads
  them and pollutes the timings being measured.
- Agentic tests run `opencode` headless in a temp workspace (deleted after
  grading; transcript + verify output are stored per case), sandboxed via
  bwrap: read-only host fs, fresh /tmp and $HOME, only the workspace
  writable; opencode permissions additionally deny webfetch/websearch/
  external_directory and keyfile globs. `verify_script` graders run in the
  same sandbox without network. Without bwrap both refuse to run, unless
  `allow_unsandboxed` is set.
- `timeout_s` limits the whole answer in wall-clock time, not the pause
  between tokens. Agents are told their limit: `time_note()` in
  `engine/opencode_runner.py` is added to every agentic prompt.
- `engine/stream.py` stops an answer that repeats itself (`LOOP_*`, zlib
  ratio of the last 12,000 characters) with `done_reason="loop"`; it is
  graded as usual, not an error. Agentic runs are not watched.
- For ollama models, opencode calls ollama's OpenAI-compat `/v1`, which **cannot override
  num_ctx** — so before each agentic case the runner creates a manifest-only
  variant tag `<name>-qs<k>k:<tag>` with `num_ctx` baked in (floor 256k —
  32k overflowed opencode's loop; models like qwen4-1m bake 1M and would
  CPU-offload; ~34GB total keeps it fully on 2×24GB GPUs). Run rows record
  the real model name — variants are internal aliases, share all blobs, are
  hidden from `/api/models`, and are unloaded+deleted when the run ends.
- `qsieve/web/apple-touch-icon.png` is GENERATED from `logo.svg` (Omarchy
  webapp icon auto-detect) — after changing the logo, regenerate:
  `rsvg-convert -w 512 -h 512 qsieve/web/logo.svg | magick png:- -trim
  +repage -resize 240x240 -gravity center -background none -extent
  256x256 qsieve/web/apple-touch-icon.png`

- A run's `telemetry_json` has `gpu_wh`, `gpu_watt_avg`, … and, if the
  processor's counter may be read, `cpu_wh` and `cpu_watt_avg`. Runs without
  them measured the cards only: never compare their totals with newer ones.

## Repo layout

```
qsieve/spec.py        YAML test schema + validation
qsieve/engine/        runner (queue+lock), graders, judge, opencode, sandbox
  engines.py            which engine serves a model, and who may use the GPUs
  stream.py             one streamed answer: time limit, abort, timing
  ollama.py, servers.py the two kinds of clients; same methods
  removal.py, export.py delete a model and all about it; its results as a zip
  gpu.py                who holds GPU memory, what a run cost: nvidia-smi, and the
                        processor's counter (RAPL, needs deploy/60-cpu-power.rules)
qsieve/db.py          SQLite: runs, case_results, review overrides, notes
qsieve/server.py      FastAPI REST + SSE + static UI
qsieve/cli.py         typer CLI (serve/run/judge/list/leaderboard/results/...)
qsieve/webui.py       assets under a content-hash path, so browsers never run stale JS
qsieve/service.py     systemd user unit
qsieve/web/           dependency-free vanilla JS UI (sieve.js = the canvas on Compare)
tests/                `uv run pytest` — no ollama or GPU needed
tests are YAML in     qsieve/builtin_tests/ + <home>/tests/ (default ~/.local/share/quantsieve/tests/)
```
