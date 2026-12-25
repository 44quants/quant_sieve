"""qsieve — QuantSieve command line interface."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.table import Table
from rich.text import Text

from .config import ensure_token, get_config, rotate_token
from .db import DB
from .engine.aliases import canonical_model, resolve_model, registry_name
from .engine.ollama import OllamaClient, hardware_string
from .engine.runner import EventBus, RunJob, Runner
from .engine.runlock import RunLock, RunLockError
from .spec import load_all, load_test_file, match_tests

app = typer.Typer(
    name="qsieve",
    help="QuantSieve — benchmark harness for small local LLMs.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
console = Console()
err_console = Console(stderr=True)


def _ctx() -> tuple:
    cfg = get_config()
    db = DB(cfg.db_path)
    tests, errors = load_all(cfg.test_dirs())
    bus = EventBus()
    runner = Runner(cfg, db, tests, bus)
    return cfg, db, tests, errors, bus, runner


# ------------------------------------------------------------------ serve

@app.command()
def serve(
    port: Optional[int] = typer.Option(None, "--port", "-p"),
    host: str = typer.Option("127.0.0.1", "--host"),
):
    """Start the QuantSieve web UI."""
    from .server import serve as _serve

    _serve(port=port, host=host)


@app.command()
def token(rotate: bool = typer.Option(False, "--rotate", help="generate a NEW token, invalidating the old one")):
    """Print the daemon auth token + one-click login URL."""
    cfg = get_config()
    tok = rotate_token(cfg.conf_dir) if rotate else ensure_token(cfg.conf_dir)
    console.print(f"[bold]token[/] {tok}")
    console.print(f"[bold]login[/] http://127.0.0.1:{cfg.port}/?token={tok}")
    console.print("[dim]API: Authorization: Bearer <token> — or the qsieve_token cookie[/]")
    if rotate:
        console.print("[dim]old token invalidated — running daemons pick it up on the next request[/]")


# ------------------------------------------------------------------ run

@app.command()
def run(
    test: list[str] = typer.Option(..., "--test", "-t", help="Test id or glob (repeatable, e.g. 'pl-*')"),
    model: list[str] = typer.Option(..., "--model", "-m", help="Ollama model (repeatable)"),
    seed: int = typer.Option(42, "--seed"),
    temperature: Optional[float] = typer.Option(None, "--temperature"),
    num_ctx: Optional[int] = typer.Option(None, "--num-ctx"),
    timeout_s: Optional[int] = typer.Option(None, "--timeout-s"),
    case: list[str] = typer.Option([], "--case", "-c",
        help="Run only these cases — 'test_id/case_id' or bare case_id (repeatable)"),
):
    """Run tests against model(s) in the foreground."""
    cfg, db, tests, errors, bus, runner = _ctx()
    for e in errors:
        err_console.print(f"[yellow]spec warning[/] {e}")
    specs = match_tests(tests, test)
    if not specs:
        err_console.print(f"[red]No tests match {test}[/] — see 'qsieve list tests'")
        raise typer.Exit(1)
    console.print(f"[bold]{len(specs)}[/] test(s) × [bold]{len(model)}[/] model(s)")

    options = {"seed": seed, "temperature": temperature,
               "num_ctx": num_ctx, "timeout_s": timeout_s}
    options = {k: v for k, v in options.items() if v is not None}
    if case:
        only: dict[str, list[str]] = {}
        for raw in case:
            tid, cid = raw.split("/", 1) if "/" in raw else (None, raw)
            hit = [s for s in specs if (tid is None or s.id == tid)
                   and any(c.id == cid for c in s.cases)]
            if not hit:
                err_console.print(f"[red]no case '{raw}' in the selected tests[/]")
                raise typer.Exit(1)
            for s in hit:
                only.setdefault(s.id, []).append(cid)
        options["cases"] = only
        specs = Runner.filter_cases(specs, only)

    shared_options = options
    for m in model:
        options = shared_options.copy()  # launched_tag belongs to this model only
        lock = RunLock(cfg.home / "run.lock")
        try:
            lock.acquire({"model": m, "test_ids": [t.id for t in specs], "via": "cli"})
        except RunLockError as e:
            err_console.print(f"[red]{e}[/] — abort it or wait for it to finish")
            raise typer.Exit(1)
        n_cases = sum(len(t.cases) for t in specs)
        try:
            meta = runner.client.show(m)
        except Exception:
            meta = {"name": m}
        # same-weight tags are one model — results group under the registry
        # name; the concrete tag drives inference + provenance
        canon, run_tag = resolve_model(
            cfg.ollama_url, m, {r["model"] for r in db.models_with_results()})
        if run_tag != canon:
            options["launched_tag"] = run_tag
        if canon != m:
            console.print(f"[dim]{m} → results group under {canon}"
                          + (f" (running {run_tag})" if run_tag != m else "") + "[/]")
        specs = runner.order_by_ctx(specs, run_tag, options)
        run_id = db.create_run(
            model=canon, test_ids=[t.id for t in specs], n_cases=n_cases,
            seed=seed, options=options, model_meta=meta, hardware=hardware_string(),
        )
        for t in specs:
            for c in t.cases:
                db.add_case(run_id, t.id, c.id)

        console.rule(f"[bold cyan]run {run_id}[/] — [magenta]{m}[/]")
        done = threading.Event()
        _cli_progress(bus, run_id, done)
        runner.execute(run_id, specs, RunJob(test_ids=[t.id for t in specs], model=run_tag, options=options), lock=lock)
        done.set()
        run = db.get_run(run_id)
        console.print(f"run [bold]{run_id}[/] → [{_status_color(run['status'])}]{run['status']}[/]")


def _status_color(s: str) -> str:
    return {"completed": "green", "scored": "green", "needs_review": "yellow",
            "error": "red", "timeout": "red", "aborted": "red",
            "running": "cyan", "pending": "dim"}.get(s, "white")


def _cli_progress(bus: EventBus, run_id: str, done: threading.Event) -> None:
    q = bus.subscribe()

    def watch() -> None:
        buf: list[str] = []
        while not done.is_set():
            try:
                ev = q.get(timeout=0.3)
            except Exception:
                continue
            if ev.get("run_id") != run_id:
                continue
            t = ev.get("type")
            if t == "case_start":
                cur_case = (ev["test_id"], ev["case_id"])
                console.print(f"  [cyan]▸[/] {ev['test_id']}[dim]/{ev['case_id']}[/] ", end="")
                buf.clear()
            elif t == "delta":
                buf.append(ev["delta"])
            elif t == "case_done":
                status = ev["status"]
                score = ev.get("score")
                sc = f" score=[bold]{score:.0f}[/]" if isinstance(score, (int, float)) else ""
                console.print(f"[{_status_color(status)}]{status}[/]{sc}")
            elif t == "run_done":
                break
        bus.unsubscribe(q)

    threading.Thread(target=watch, daemon=True).start()


# ------------------------------------------------------------------ list

list_app = typer.Typer(help="List tests, models or runs.")
app.add_typer(list_app, name="list")


@list_app.command("tests")
def list_tests_cmd(
    labels: str = typer.Option(None, "--labels", "-l",
                               help="Label selector: k:v,k2:v2 (OR within key, AND across; 'k' = has key, 'k:_none' = lacks it)"),
    q: str = typer.Option(None, "--query", "-q", help="Substring(s) on id/name/category, comma-separated"),
):
    from .spec import matches_labels, parse_label_selector

    _, _, tests, errors, _, _ = _ctx()
    sel = parse_label_selector(labels)
    terms = [s.strip().lower() for s in (q or "").split(",") if s.strip()]
    tbl = Table(box=box.SIMPLE, header_style="bold")
    for col in ("id", "name", "category", "runner", "cases", "labels", "tags"):
        tbl.add_column(col)
    for t in tests.values():
        if not matches_labels(t.labels, sel):
            continue
        if terms and not any(term in f"{t.id} {t.name} {t.category}".lower() for term in terms):
            continue
        lbl = ",".join(f"{k}:{v}" for k, vs in t.labels.items() for v in vs)
        tbl.add_row(t.id, t.name, t.category, t.runner,
                    str(len(t.cases)), lbl, ",".join(t.tags))
    console.print(tbl)
    for e in errors:
        err_console.print(f"[yellow]spec warning[/] {e}")


@list_app.command("labels")
def list_labels_cmd():
    """Show the label vocabulary: keys, values, and test counts."""
    _, _, tests, *_ = _ctx()
    facets: dict[str, dict[str, int]] = {}
    for t in tests.values():
        for k, vals in t.labels.items():
            for v in vals:
                facets.setdefault(k, {})[v] = facets.setdefault(k, {}).get(v, 0) + 1
    tbl = Table(box=box.SIMPLE, header_style="bold")
    for col in ("key", "value", "tests"):
        tbl.add_column(col)
    for k in sorted(facets):
        for v, n in sorted(facets[k].items()):
            tbl.add_row(k, v, str(n))
        n_none = sum(1 for t in tests.values() if k not in t.labels)
        if n_none:
            tbl.add_row(k, "[dim]_none[/]", str(n_none))
    console.print(tbl)


@list_app.command("models")
def list_models_cmd():
    models()


@list_app.command("runs")
def list_runs_cmd():
    _, db, *_ = _ctx()
    tbl = Table(box=box.SIMPLE, header_style="bold")
    for col in ("id", "model", "status", "progress", "created"):
        tbl.add_column(col)
    for r in db.list_runs(50):
        tbl.add_row(r["id"], registry_name(r["model"]), r["status"],
                    f"{r['n_done']}/{r['n_cases']}", r["created_at"][:19])
    console.print(tbl)


# ------------------------------------------------------------------ status

def _fmt_age(iso: str) -> str:
    try:
        secs = max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds())
    except (TypeError, ValueError):
        return "?"
    if secs < 60:
        return f"{secs:.0f}s"
    if secs < 3600:
        return f"{secs // 60:.0f}m{secs % 60:02.0f}s"
    return f"{secs / 3600:.1f}h"


def _fmt_until(iso: str) -> str:
    try:
        secs = max(0.0, (datetime.fromisoformat(iso) - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return "?"
    if secs < 60:
        return f"{secs:.0f}s"
    if secs < 86400:
        return f"{secs // 60:.0f}m"
    return "sticky"


def _status_view(cfg, db, client) -> Group:
    parts = []
    try:
        resident = client.ps_detail()
        if resident:
            desc = ", ".join(
                f"{m.get('name', '?')} [dim]({m.get('size', 0) / 1e9:.1f} GB"
                + (f", {m['processor']}" if m.get("processor") else "")
                + f", {_fmt_until(m.get('expires_at', ''))} left)[/]"
                for m in resident)
        else:
            desc = "[dim]none resident[/]"
        parts.append(Text.from_markup(f"[bold]ollama[/] {cfg.ollama_url} — {desc}"))
    except Exception as e:
        parts.append(Text.from_markup(f"[red]ollama unreachable[/] at {cfg.ollama_url}: {e}"))

    runs = db.list_runs(50)
    active = [r for r in runs if r["status"] == "running"]
    queued = [r for r in runs if r["status"] == "queued"]

    for r in active:
        parts.append(Text.from_markup(
            f"\n[bold cyan]run {r['id']}[/] — {registry_name(r['model'])} — "
            f"{r['n_done']}/{r['n_cases']} cases · elapsed {_fmt_age(r.get('started_at') or r['created_at'])}"))
        cases = db.get_cases(r["id"])
        for c in cases:
            if c["status"] == "running":
                parts.append(Text.from_markup(
                    f"  [yellow]▸ now:[/] {c['test_id']}/{c['case_id']}"))
        done = [c for c in cases if c["status"] == "scored"]
        if done:
            tail = " · ".join(
                f"{c['case_id']}:{(c['score_human'] if c['score_human'] is not None else c['score_auto']) or 0:.0f}"
                for c in done[-6:])
            parts.append(Text.from_markup(f"  [dim]done: {tail}[/]"))

    if queued:
        parts.append(Text.from_markup(
            f"\n[bold]queued[/]: " + " · ".join(f"{r['id']} ({registry_name(r['model'])})" for r in queued)))

    done_runs = [r for r in runs if r["status"] in ("completed", "failed", "aborted")][:3]
    if done_runs:
        parts.append(Text.from_markup(
            f"\n[bold]recent[/]: " + " · ".join(
                f"{r['id']} {registry_name(r['model'])} [{_status_color(r['status'])}]{r['status']}[/] {r['n_done']}/{r['n_cases']}"
                for r in done_runs)))
    return Group(*parts)


@app.command()
def status(
    watch: float = typer.Option(0, "--watch", "-w",
                                help="Refresh every N seconds (Ctrl-C to stop)."),
):
    """Live status: resident VRAM models, active/queued runs, current case."""
    cfg, db, *_ = _ctx()
    client = OllamaClient(cfg.ollama_url)
    if watch:
        with Live(_status_view(cfg, db, client), console=console,
                  refresh_per_second=4) as live:
            while True:
                time.sleep(watch)
                live.update(_status_view(cfg, db, client))
    else:
        console.print(_status_view(cfg, db, client))


# ------------------------------------------------------------------ models

@app.command()
def models():
    """List Ollama models with size and quantization."""
    cfg, db, *_ = _ctx()
    client = OllamaClient(cfg.ollama_url)
    try:
        ms = client.list_models()
    except Exception as e:
        err_console.print(f"[red]Ollama unreachable at {cfg.ollama_url}[/]: {e}")
        raise typer.Exit(1)
    tbl = Table(box=box.SIMPLE, header_style="bold")
    for col in ("name", "size GB", "params", "quant", "family"):
        tbl.add_column(col)
    for m in ms:
        d = m.get("details") or {}
        tbl.add_row(m["name"], f"{(m.get('size') or 0) / 1e9:.1f}",
                    d.get("parameter_size", ""), d.get("quantization_level", ""),
                    d.get("family", ""))
    console.print(tbl)
    live = {registry_name(m.get("name") or "") for m in ms}
    missing = [r for r in db.models_with_results()
               if registry_name(r["model"]) not in live]
    if missing:
        console.print("[yellow]results without a live model (renamed or deleted in ollama):[/]")
        for r in missing:
            console.print(f"  {r['model']}  [dim]{r['n_runs']} runs, last {r['last_run'][:10]}[/]")
        console.print("[dim]relink onto an existing tag: qsieve relink <old> <new>[/]")


@app.command()
def relink(
    old: str = typer.Argument(..., help="model name that owns the results"),
    new: str = typer.Argument(..., help="existing ollama tag to attach them to"),
):
    """Relink results after a model was renamed in ollama (history follows the tag)."""
    cfg, db, *_ = _ctx()
    client = OllamaClient(cfg.ollama_url)
    try:
        live = {m.get("name") for m in client.list_models()}
    except Exception as e:
        err_console.print(f"[red]Ollama unreachable at {cfg.ollama_url}[/]: {e}")
        raise typer.Exit(1)
    if new not in live and new not in {registry_name(t) for t in live}:
        err_console.print(f"[red]'{new}' is not a model in ollama[/] — relink onto an existing tag or its canonical name")
        raise typer.Exit(1)
    n = db.relink_model(old, new)
    if not n:
        err_console.print(f"[red]no results under '{old}'[/]")
        raise typer.Exit(1)
    console.print(f"[green]moved {n} run(s)[/] {old} → {new}")


@app.command()
def carry_verdicts():
    """Revive human verdicts masked by reruns — same rule the runner applies
    live: latest row carries the earlier verdict when the stored response is
    identical; diverged responses stay in the review queue."""
    cfg, db, *_ = _ctx()
    n = db.carry_verdicts()
    console.print(f"[green]carried {n} verdict(s)[/]" if n else "[dim]nothing to carry[/]")


# ------------------------------------------------------------------ leaderboard

@app.command()
def leaderboard():
    """Show the leaderboard (latest completed run per model×test)."""
    cfg, db, tests, _, _, _ = _ctx()
    rows = db.leaderboard()
    if not rows:
        console.print("[dim]No completed runs yet.[/]")
        return
    test_ids = sorted({r["test_id"] for r in rows})
    cats = {tid: tests[tid].category if tid in tests else "?" for tid in test_ids}
    tbl = Table(box=box.SIMPLE, header_style="bold")
    tbl.add_column("model")
    tbl.add_column("quant")
    tbl.add_column("t/s", justify="right")
    tbl.add_column("ttft s", justify="right")
    for tid in test_ids:
        tbl.add_column(tid, justify="right")
    models_map: dict[str, dict] = {}
    for r in rows:
        m = models_map.setdefault(r["model"], {"meta": json.loads(r["model_meta_json"] or "{}"), "tests": {}, "tps": [], "ttft": []})
        m["tests"][r["test_id"]] = r
        if r.get("avg_tps") is not None:
            m["tps"].append(r["avg_tps"])
        if r.get("avg_ttft") is not None:
            m["ttft"].append(r["avg_ttft"])
    for model, data in models_map.items():
        tps = f"{sum(data['tps'])/len(data['tps']):.1f}" if data["tps"] else "–"
        ttft = f"{sum(data['ttft'])/len(data['ttft'])/1000:.1f}" if data["ttft"] else "–"
        cells = [model, data["meta"].get("quantization_level", "?"), tps, ttft]
        for tid in test_ids:
            r = data["tests"].get(tid)
            if r is None:
                cells.append("–")
            else:
                s = f"{r['score']:.0f}" if r["score"] is not None else "?"
                if r["pending"]:
                    s += f"[dim]({r['pending']}⏳)[/]"
                cells.append(s)
        tbl.add_row(*cells)
    console.print(tbl)
    console.print("[dim]scores 0-100 · (N⏳) = cases awaiting human review[/]")


# ------------------------------------------------------------------ results

@app.command()
def results(run: str = typer.Option(..., "--run", "-r"), verbose: bool = typer.Option(False, "-v")):
    """Show per-case results for a run."""
    _, db, *_ = _ctx()
    r = db.get_run(run)
    if not r:
        err_console.print(f"[red]run '{run}' not found[/]")
        raise typer.Exit(1)
    console.rule(f"[bold]{run}[/] {registry_name(r['model'])} — {r['status']}")
    for c in db.get_cases(run):
        score = c["score_human"] if c["score_human"] is not None else c["score_auto"]
        sc = f"{score:.0f}" if score is not None else "–"
        if c["score_human"] is not None:
            sc += "*"   # human/judge override
        meta = ""
        if c["done_reason"] and c["done_reason"] != "stop":
            meta += f"  [red]done:{c['done_reason']}[/]"
        if c["thinking"]:
            meta += f"  [dim]think={len(c['thinking'])}ch[/]"
        console.print(
            f"  [{_status_color(c['status'])}]{c['status']:<12}[/] "
            f"{c['test_id']}/{c['case_id']}  score=[bold]{sc}[/]"
            + (f"  [dim]{c['tps']} tok/s ttft={c['ttft_ms']}ms[/]" if c["tps"] else "")
            + meta
        )
        if verbose and c["grader_detail_json"]:
            detail = json.loads(c["grader_detail_json"])
            if detail.get("timeout_diagnostic"):
                console.print("  Timeout diagnostic (unscored)")
            if detail.get("stdout"):
                console.print(Text(detail["stdout"].rstrip(), style="dim"))
        if verbose and c["response"]:
            console.print(Text(c["response"][:1500], style="dim"))
            console.print()


@app.command()
def judge(
    model: str = typer.Option(..., "--model", "-m", help="Ollama model used as judge"),
    run: Optional[str] = typer.Option(None, "--run", "-r", help="Judge only this run's pending cases"),
    result: list[int] = typer.Option(None, "--result", help="Judge specific case-result ids (repeatable)"),
    for_model: Optional[str] = typer.Option(None, "--for-model", help="Judge only cases of this benchmarked model"),
):
    """LLM-as-judge: a strong model scores cases flagged needs_review."""
    from .engine.judge import judge_case

    cfg, db, tests, errors, _, runner = _ctx()
    if result:
        cases = [c for rid in result if (c := db.get_case(rid))]
    elif run:
        cases = [c for c in db.get_cases(run) if c["status"] == "needs_review"]
    else:
        cases = db.review_queue()
    if for_model:
        def _cm(c):
            return c.get("model") or (db.get_run(c["run_id"]) or {}).get("model")
        cases = [c for c in cases if _cm(c) == for_model]
    if not cases:
        console.print("[green]Nothing to judge[/] — review queue is empty")
        return

    lock = RunLock(cfg.home / "run.lock")
    try:
        lock.acquire({"model": model, "via": "judge-cli"})
    except RunLockError as e:
        err_console.print(f"[red]{e}[/] — judging needs the GPU too; wait or abort")
        raise typer.Exit(1)
    judged = failed = 0
    try:
        for i, it in enumerate(cases, 1):
            t = tests.get(it["test_id"])
            rubric = reference = tname = ""
            if t:
                tname = t.name
                for c in t.cases:
                    if c.id == it["case_id"]:
                        rubric = c.grader.options.get("rubric", "")
                        reference = c.grader.options.get("reference", "")
            v = judge_case(runner.client, model, it, rubric=rubric,
                           reference=reference, test_name=tname)
            if v.error or v.score is None:
                failed += 1
                console.print(f"  [{i}/{len(cases)}] {it['test_id']}/{it['case_id']} "
                              f"[red]judge failed:[/] {v.error or 'no score'}")
            else:
                judged += 1
                db.set_human_score(it["id"], v.score,
                                   f"[judge {model}] {v.rationale}")
                console.print(f"  [{i}/{len(cases)}] {it['test_id']}/{it['case_id']} "
                              f"→ [bold]{v.score:.0f}[/]  [dim]{v.rationale[:100]}[/]")
    finally:
        lock.release()
    console.print(f"judged [bold]{judged}[/] of {len(cases)}"
                  + (f" ([red]{failed} failed[/])" if failed else ""))


# ------------------------------------------------------------------ validate

@app.command()
def validate(path: Path = typer.Argument(..., help="Test YAML file to validate")):
    """Validate a test definition file before adding it."""
    spec, errors = load_test_file(path)
    if errors:
        for e in errors:
            err_console.print(f"[red]✗[/] {e}")
        raise typer.Exit(1)
    console.print(f"[green]✓[/] {spec.id} — {len(spec.cases)} case(s), runner={spec.runner}")


@app.command("agent-prompt")
def agent_prompt():
    """Print the test-authoring spec for AI agents (pipe it into your agent)."""
    p = Path(__file__).parent / "agent_instructions.md"
    console.print(p.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ init

@app.command()
def init():
    """Create QuantSieve data dirs and a default config file."""
    cfg = get_config()
    cfg.ensure_dirs()
    cfg_file = Path.home() / ".config" / "quantsieve" / "config.toml"
    if not cfg_file.exists():
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            "# QuantSieve config\n"
            f'# ollama_url = "{cfg.ollama_url}"\n'
            f"# port = {cfg.port}\n"
            "# default_num_ctx = 8192\n"
            "# max_concurrent_runs = 1\n",
            encoding="utf-8",
        )
    console.print(f"[green]✓[/] home: {cfg.home}")
    console.print(f"[green]✓[/] user tests: {cfg.user_tests_dir}")
    console.print(f"[green]✓[/] config: {cfg_file}")


if __name__ == "__main__":
    app()
