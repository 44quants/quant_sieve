# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""qsieve — QuantSieve command line interface."""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from . import __version__
from .config import ConfigError, ensure_token, get_config, rotate_token
from .db import DB
from .engine.aliases import registry_name
from .engine.engines import EngineError, Engines
from .engine import removal
from .engine.export import export_model, mean_scores, save_export
from .engine.runner import EventBus, RunJob, Runner
from .engine.runlock import RunLock, RunLockError
from .spec import case_weights, load_all, load_test_file, match_tests

app = typer.Typer(
    name="qsieve",
    help="QuantSieve — benchmark harness for small local LLMs.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
console = Console(highlight=False)
err_console = Console(stderr=True)


def _version(show: bool) -> None:
    if show:
        print(f"qsieve {__version__}")
        raise typer.Exit()


@app.callback()
def _main(version: bool = typer.Option(False, "--version", callback=_version,
                                       is_eager=True, help="Print the version.")):
    pass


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
    model: list[str] = typer.Option(..., "--model", "-m", help="Model: an ollama tag or the name of a server in config.toml (repeatable)"),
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
        err_console.print(f"[yellow]spec warning[/] {escape(e)}")
    specs = match_tests(tests, test)
    if not specs:
        err_console.print(f"[red]No tests match {escape(', '.join(test))}[/] — see 'qsieve list tests'")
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

    bad = 0
    for m in model:
        lock = RunLock(cfg.home / "run.lock")
        try:
            lock.acquire({"model": m, "test_ids": [s.id for s in specs], "via": "cli"})
        except RunLockError as e:
            err_console.print(f"[red]{e}[/] — abort it or wait for it to finish")
            raise typer.Exit(1)
        run_id, ordered, job = runner.prepare(RunJob([s.id for s in specs], m, dict(options)))
        canon = db.get_run(run_id)["model"]
        if canon != m:
            console.print(f"[dim]{m} → results group under {canon}"
                          + (f" (running {job.model})" if job.model != m else "") + "[/]")
        lock.describe(run_id=run_id)
        console.rule(f"[bold cyan]run {run_id}[/] — [magenta]{m}[/]")
        done = threading.Event()
        watcher = _cli_progress(bus, run_id, done)
        try:
            runner.execute(run_id, ordered, job, lock=lock)
        except KeyboardInterrupt:
            err_console.print(f"\n[red]aborted[/] run {run_id}")
            raise typer.Exit(130) from None
        finally:
            watcher.join(2)       # let it print the last case
            done.set()
        run = db.get_run(run_id)
        failed = sum(c["status"] in ("error", "timeout") for c in db.get_cases(run_id))
        bad += failed + (run["status"] != "completed")
        console.print(f"run [bold]{run_id}[/] → [{_status_color(run['status'])}]{run['status']}[/]"
                      + (f" · [red]{failed} without an answer[/]" if failed else ""))
        if run["error"]:
            err_console.print(f"[red]{escape(run['error'])}[/]")
    if bad:
        raise typer.Exit(2)     # so scripts can tell


def _status_color(s: str) -> str:
    return {"completed": "green", "scored": "green", "needs_review": "yellow",
            "error": "red", "timeout": "red", "aborted": "red",
            "running": "cyan", "pending": "dim"}.get(s, "white")


def _cli_progress(bus: EventBus, run_id: str, done: threading.Event) -> threading.Thread:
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

    th = threading.Thread(target=watch, daemon=True)
    th.start()
    return th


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
        err_console.print(f"[yellow]spec warning[/] {escape(e)}")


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


_STATE_COLOR = {"ready": "green", "loading": "yellow"}
_STATE_TEXT = {"ready": "running", "loading": "loading", "down": "not running",
               "other": "not running (this address serves another model)"}


def _status_view(cfg, db, engines) -> Group:
    parts, client = [], engines.ollama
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
    for name, st in engines.states(max_age=1).items():
        c = engines.servers[name]
        parts.append(Text.from_markup(f"[bold]{c.engine}[/] {c.base_url} — {name} "
                                      f"[{_STATE_COLOR.get(st, 'dim')}]{_STATE_TEXT[st]}[/]"))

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
            "\n[bold]queued[/]: " + " · ".join(f"{r['id']} ({registry_name(r['model'])})" for r in queued)))

    done_runs = [r for r in runs if r["status"] in ("completed", "failed", "aborted")][:3]
    if done_runs:
        parts.append(Text.from_markup(
            "\n[bold]recent[/]: " + " · ".join(
                f"{r['id']} {registry_name(r['model'])} [{_status_color(r['status'])}]{r['status']}[/] {r['n_done']}/{r['n_cases']}"
                for r in done_runs)))
    return Group(*parts)


@app.command()
def status(
    watch: float = typer.Option(0, "--watch", "-w",
                                help="Refresh every N seconds (Ctrl-C to stop)."),
):
    """Live status: loaded models, active/queued runs, current case."""
    cfg, db, *_ = _ctx()
    client = Engines(cfg)
    if watch:
        with Live(_status_view(cfg, db, client), console=console,
                  refresh_per_second=4) as live:
            try:
                while True:
                    time.sleep(watch)
                    live.update(_status_view(cfg, db, client))
            except KeyboardInterrupt:
                pass
    else:
        console.print(_status_view(cfg, db, client))


# ------------------------------------------------------------------ models

@app.command()
def models():
    """List the models of every engine with size and quantization."""
    cfg, db, *_ = _ctx()
    engines = Engines(cfg)
    ms = []
    try:
        ms = engines.ollama.list_models()
    except Exception as e:
        err_console.print(f"[red]Ollama unreachable at {cfg.ollama_url}[/]: {e}")
        if not engines.servers:
            raise typer.Exit(1)
    tbl = Table(box=box.SIMPLE, header_style="bold")
    tbl.add_column("name", no_wrap=True)
    for col in ("engine", "GB", "params", "quant", "state"):
        tbl.add_column(col, no_wrap=True)
    for m in ms:
        d = m.get("details") or {}
        tbl.add_row(m["name"], "ollama", f"{(m.get('size') or 0) / 1e9:.1f}",
                    d.get("parameter_size", ""), d.get("quantization_level", ""), "")
    rows = engines.server_rows()
    for s in rows:
        st = "on demand" if s["state"] in ("down", "other") and s["can_start"] else _STATE_TEXT[s["state"]]
        tbl.add_row(s["name"], s["engine"], f"{s['size_gb']:.1f}" if s["size_gb"] else "–",
                    s["parameter_size"], s["quant"], st)
    console.print(tbl)
    live = {registry_name(m.get("name") or "") for m in ms} | set(engines.servers)
    missing = [r for r in db.models_with_results()
               if registry_name(r["model"]) not in live]
    if missing and ms:
        console.print("[yellow]results without a live model (renamed or deleted in ollama):[/]")
        for r in missing:
            console.print(f"  {r['model']}  [dim]{r['n_runs']} runs, last {r['last_run'][:10]}[/]")
        console.print("[dim]relink onto an existing tag: qsieve relink <old> <new>, or: qsieve delete <old>[/]")


@app.command()
def servers(
    find: Optional[str] = typer.Argument(None, metavar="[URL]",
        help="An address to look at; prints a ready [[servers]] entry for it"),
):
    """Inference servers besides ollama: llama.cpp, Basalt, vLLM, ...

    Without URL: the configured ones and their state. With URL: ask the server
    there what it is and print the config.toml entry to add."""
    from .engine.servers import detect

    cfg = get_config()
    if find:
        url = find if "://" in find else f"http://{find}"
        m = detect(url)
        if not m:
            err_console.print(f"[red]no OpenAI-compatible server answers at {escape(url)}[/]")
            raise typer.Exit(1)
        lines = ["[[servers]]", f'name = "{m["suggested_name"]}"', f'url = "{m["url"]}"',
                 f'model = "{m["server_model"]}"', f'engine = "{m["engine"]}"']
        lines += [f'{k} = "{v}"' for k, v in (("quant", m["quantization_level"]),
                                              ("params", m["parameter_size"])) if v]
        lines += ['# start = "command that starts it"   # then it runs only when it is needed',
                  '# stop = "command that stops it"']
        console.print(f"[dim]add this to {cfg.conf_dir / 'config.toml'}:[/]\n")
        print("\n".join(lines))
        return
    engines = Engines(cfg)
    if not engines.servers:
        console.print("No servers configured. Start one and run [bold]qsieve servers <its address>[/], "
                      "e.g. qsieve servers 127.0.0.1:8080")
        return
    for s in engines.server_rows():
        c = engines.servers[s["name"]]
        console.print(f"[bold]{s['name']}[/]  [{_STATE_COLOR.get(s['state'], 'dim')}]{_STATE_TEXT[s['state']]}[/]")
        console.print(f"  [dim]{s['engine']} {s['engine_version']} · {s['url']} · "
                      f"start: {escape(c.spec.start or 'by hand')} · "
                      f"stop: {escape(c.spec.stop or ('automatic' if c.spec.start else 'by hand'))}[/]")


@app.command()
def relink(
    old: str = typer.Argument(..., help="model name that owns the results"),
    new: str = typer.Argument(..., help="existing model to attach them to"),
):
    """Relink results after a model was renamed in ollama (history follows the tag)."""
    cfg, db, *_ = _ctx()
    engines = Engines(cfg)
    live = set(engines.servers)
    try:
        live |= {m.get("name") for m in engines.ollama.list_models()}
    except Exception as e:
        if new not in live:
            err_console.print(f"[red]Ollama unreachable at {cfg.ollama_url}[/]: {e}")
            raise typer.Exit(1)
    if new not in live and new not in {registry_name(t) for t in live}:
        err_console.print(f"[red]'{new}' is neither a model in ollama nor a configured server[/] — relink onto an existing name")
        raise typer.Exit(1)
    n = db.relink_model(old, new)
    if not n:
        err_console.print(f"[red]no results under '{old}'[/]")
        raise typer.Exit(1)
    console.print(f"[green]moved {n} run(s)[/] {old} → {new}")


def _plan(engines: Engines, db: DB, model: str) -> removal.Plan:
    try:
        return removal.plan(engines, db, model)
    except KeyError:
        err_console.print(f"[red]no model and no results named '{escape(model)}'[/] — see 'qsieve models'")
    except removal.CannotRemove as e:
        err_console.print(f"[red]{escape(str(e))}[/]")
    raise typer.Exit(1)


@app.command()
def export(
    model: str = typer.Argument(..., help="model name, as on the leaderboard"),
    out: Path = typer.Option(None, "--out", "-o", help="folder; default: exports/ in the data directory"),
):
    """Save all results of one model as a zip: report.md, answers.md, results.csv, results.json."""
    cfg, db, tests, *_ = _ctx()
    want = registry_name(model)
    names = sorted(n for n in db.names_kept() if registry_name(n) == want)
    if not names:
        err_console.print(f"[red]no results for '{escape(model)}'[/]")
        raise typer.Exit(1)
    path = save_export(out or cfg.home / "exports", *export_model(db, tests, want, names))
    console.print(f"[green]saved[/] {escape(str(path))}", soft_wrap=True)


@app.command()
def delete(
    model: str = typer.Argument(..., help="model name, as on the leaderboard"),
    export_first: Optional[bool] = typer.Option(None, "--export/--no-export",
        help="Save its results first. Asked when not given."),
    keep_files: bool = typer.Option(False, "--keep-files",
        help="Keep the model files of a [[servers]] entry."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask. Needs --export or --no-export."),
):
    """Delete a model for good: from ollama or config.toml, from the disk, and all its results."""
    cfg, db, tests, *_ = _ctx()
    engines = Engines(cfg)
    p = _plan(engines, db, model)
    console.print(f"[bold]{escape(p.name)}[/] — this goes for good:")
    if p.tags:
        size = (f"its weights stay, {', '.join(p.weights_kept_for)} uses them" if p.weights_kept_for
                else f"{p.size_gb} GB")
        console.print(f"  ollama: {', '.join(p.tags)} ({size})")
    if p.config_entry:
        console.print(f"  its \\[\\[servers]] entry in {escape(str(cfg.conf_dir / 'config.toml'))}", soft_wrap=True)
    for f in p.files:
        stays = (f"stays, {', '.join(f['used_by'])} uses it" if f["used_by"]
                 else "stays, --keep-files" if keep_files else "")
        console.print(f"  {'[dim]' if stays else ''}{escape(f['path'])} ({f['size_gb']} GB"
                      f"{'; ' + stays if stays else ''}){'[/]' if stays else ''}", soft_wrap=True)
    n = p.results
    console.print(f"  results: {n['runs']} runs with {n['cases']} answers, {n['notes']} notes")
    if p.busy:
        err_console.print(f"[red]cannot delete it now: {escape(p.busy)}[/]")
        raise typer.Exit(1)
    if p.stored_as and export_first is None:
        if yes:
            err_console.print("[red]--yes needs --export or --no-export[/]")
            raise typer.Exit(2)
        export_first = typer.confirm("Export its results first?", default=True)
    if not yes and not typer.confirm(f"Delete {p.name}?", default=False):
        raise typer.Exit(1)
    if export_first and p.stored_as:
        path = save_export(cfg.home / "exports", *export_model(db, tests, p.name, p.stored_as))
        console.print(f"[green]results saved[/] {escape(str(path))}", soft_wrap=True)
    try:
        left = removal.remove(engines, db, p, files=not keep_files)
    except (removal.CannotRemove, EngineError) as e:
        err_console.print(f"[red]not deleted completely, the results are kept: {escape(str(e))}[/]")
        raise typer.Exit(1)
    console.print(f"[green]deleted[/] {escape(p.name)}")
    for x in left:
        err_console.print(f"[yellow]could not delete {escape(x)}[/]")


@app.command()
def carry_verdicts():
    """Revive human verdicts masked by reruns — same rule the runner applies
    live: latest row carries the earlier verdict when the stored response is
    identical; diverged responses stay in the review queue."""
    cfg, db, *_ = _ctx()
    n = db.carry_verdicts()
    console.print(f"[green]carried {n} verdict(s)[/]" if n else "[dim]nothing to carry[/]")


@app.command()
def regrade(
    test: list[str] = typer.Option(None, "--test", "-t", help="Only this test (repeatable)"),
    write: bool = typer.Option(False, "--write", help="Save the new scores; without it nothing changes"),
):
    """Score stored answers again after a grader was corrected. Runs no model,
    keeps human and judge verdicts."""
    from .engine.regrade import regrade as again

    cfg, db, tests, *_ = _ctx()
    if unknown := set(test or []) - set(tests):
        err_console.print(f"[red]unknown test:[/] {escape(', '.join(sorted(unknown)))}")
        raise typer.Exit(1)
    changed, skipped = again(db, tests, set(test or []), write)
    for c in changed:
        kept = "  [dim](verdict kept)[/]" if c["score_human"] is not None else ""
        console.print(f"  {c['run_id'][:8]} {escape(c['model'])}  {c['test_id']}/{c['case_id']}  "
                      f"{c['score_auto']} → [bold]{c['new_score']}[/]{kept}", soft_wrap=True)
    if skipped:
        console.print(f"[dim]{skipped} answer(s) left alone: their question has changed since[/]")
    console.print(f"{'changed' if write else 'would change'} [bold]{len(changed)}[/] score(s)"
                  + ("" if write or not changed else " — add --write to save"))


# ------------------------------------------------------------------ leaderboard

@app.command()
def leaderboard(
    by_test: bool = typer.Option(False, "--tests", help="Every test, one per row."),
):
    """Show the leaderboard: the latest result per model and case."""
    _, db, tests, *_ = _ctx()
    rows = db.leaderboard(case_weights(tests))
    if not rows:
        console.print("[dim]No completed runs yet.[/]")
        return
    cat_of = {tid: t.category for tid, t in tests.items()}
    models_map: dict[str, dict] = {}
    for r in rows:
        if r["test_id"] not in tests:
            continue
        m = models_map.setdefault(r["model"], {"meta": json.loads(r["model_meta_json"] or "{}"),
                                               "tests": {}, "tps": []})
        m["tests"][r["test_id"]] = r
        if r.get("avg_tps") is not None:
            m["tps"].append(r["avg_tps"])

    def mean(xs):
        xs = [x for x in xs if x is not None]
        return sum(xs) / len(xs) if xs else None

    n_tests = len({r["test_id"] for r in rows if r["test_id"] in tests})
    for m in models_map.values():
        m["cats"], m["overall"] = mean_scores(
            (cat_of[tid], r["score"], tests[tid].weight) for tid, r in m["tests"].items())
        # a model that ran a few tests only does not outrank the others
        m["partial"] = len(m["tests"]) < 0.8 * n_tests

    def cell(v, pending=0):
        if v is None:
            return "[dim]–[/]"
        color = "green" if v >= 70 else "yellow" if v >= 40 else "red"
        return f"[{color}]{v:.0f}[/]" + (f"[dim]·{pending}?[/]" if pending else "")

    order = sorted(models_map.items(), key=lambda kv: (kv[1]["partial"], -(kv[1]["overall"] or -1)))
    tbl = Table(box=box.SIMPLE, header_style="bold")
    if by_test:
        tbl.add_column("test", no_wrap=True)
        for name, _ in order:
            tbl.add_column(name.replace(":", ":\n"), justify="right", overflow="fold")
        tbl.add_row("[bold]overall[/]", *(f"[bold]{cell(m['overall'])}[/]" for _, m in order))
        for tid in sorted({t for _, m in order for t in m["tests"]}, key=lambda t: (cat_of[t], t)):
            tbl.add_row(tid, *(cell(r["score"], r["pending"]) if (r := m["tests"].get(tid))
                               else cell(None) for _, m in order))
    else:
        # "polish/grammar" and "polish/writing" show as one "polish" column
        groups = sorted({c.split("/")[0] for _, m in order for c in m["cats"]})
        tbl.add_column("model", no_wrap=True)
        for c in ("t/s", "overall", *groups):
            tbl.add_column(c, justify="right")
        for name, m in order:
            tps = mean(m["tps"])
            if m["partial"]:
                name += f" [dim]({len(m['tests'])} of {n_tests} tests)[/]"
            tbl.add_row(name, f"{tps:.0f}" if tps else "–", f"[bold]{cell(m['overall'])}[/]",
                        *(cell(mean(v for c, v in m["cats"].items() if c.split("/")[0] == g))
                          for g in groups))
    console.print(tbl)
    pend = sum(r["pending"] for r in rows)
    console.print("[dim]scores 0-100, means of category means"
                  + (f" · {pend} cases await review" if pend else "") + "[/]")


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
    model: str = typer.Option(..., "--model", "-m", help="Model used as judge (any engine)"),
    run: Optional[str] = typer.Option(None, "--run", "-r", help="Judge only this run's pending cases"),
    result: list[int] = typer.Option(None, "--result", help="Judge specific case-result ids (repeatable)"),
    for_model: Optional[str] = typer.Option(None, "--for-model", help="Judge only cases of this benchmarked model"),
):
    """LLM-as-judge: a strong model scores cases flagged needs_review."""
    from .engine.judge import grading_context, judge_case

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
    tag = runner.engines.resolve(model, set())[1]
    try:
        runner.engines.acquire(tag)
        for i, it in enumerate(cases, 1):
            rubric, reference, tname = grading_context(tests, it)
            v = judge_case(runner.engines.client(tag), tag, it, rubric=rubric,
                           reference=reference, test_name=tname)
            if v.error or v.score is None:
                failed += 1
                console.print(f"  [{i}/{len(cases)}] {it['test_id']}/{it['case_id']} "
                              f"[red]judge failed:[/] {escape(v.error or 'no score')}")
            else:
                judged += 1
                db.set_human_score(it["id"], v.score,
                                   f"[judge {model}] {v.rationale}")
                console.print(f"  [{i}/{len(cases)}] {it['test_id']}/{it['case_id']} "
                              f"→ [bold]{v.score:.0f}[/]  [dim]{escape(v.rationale[:100])}[/]")
    except EngineError as e:
        err_console.print(f"[red]{escape(str(e))}[/]")
        raise typer.Exit(1) from None
    finally:
        try:
            runner.engines.release(tag)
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
            err_console.print(f"[red]✗[/] {escape(e)}")
        raise typer.Exit(1)
    console.print(f"[green]✓[/] {spec.id} — {len(spec.cases)} case(s), runner={spec.runner}")


@app.command("agent-prompt")
def agent_prompt():
    """Print the test-authoring spec for AI agents (pipe it into your agent)."""
    p = Path(__file__).parent / "agent_instructions.md"
    # as is: rich would take [a, b] in the YAML examples for styling and drop it
    sys.stdout.write(p.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ init

@app.command()
def init():
    """Create QuantSieve data dirs and a default config file."""
    cfg = get_config()
    cfg.ensure_dirs()
    cfg_file = cfg.conf_dir / "config.toml"
    if not cfg_file.exists():
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(
            "# QuantSieve config\n"
            f'# ollama_url = "{cfg.ollama_url}"\n'
            f"# port = {cfg.port}\n"
            "# default_num_ctx = 8192\n"
            "# default_timeout_s = 900      # per case\n"
            "# allow_unsandboxed = false    # run model-written code without bubblewrap\n"
            "\n"
            "# Models outside ollama. `qsieve servers <address>` writes such an entry.\n"
            "# [[servers]]\n"
            '# name = "qwen4:35b-a3b-q4"\n'
            '# url = "http://127.0.0.1:8081"\n'
            '# start = "llama-server -m /models/qwen4.gguf --port 8081 -c 32768"\n',
            encoding="utf-8",
        )
    console.print(f"[green]✓[/] home: {cfg.home}")
    console.print(f"[green]✓[/] user tests: {cfg.user_tests_dir}")
    console.print(f"[green]✓[/] config: {cfg_file}")


@app.command()
def service(action: str = typer.Argument("show", help="show | install | uninstall")):
    """The daemon as a systemd user unit — survives crashes and reboots."""
    from . import service as svc
    if action == "show":
        print(svc.unit_text(), end="")
    elif action == "install":
        try:
            p = svc.install()
        except (OSError, svc.subprocess.CalledProcessError) as e:
            err_console.print(f"[red]systemd refused[/] — {escape(str(e))}")
            raise typer.Exit(1) from None
        console.print(f"[green]✓[/] {p} — enabled and started")
        console.print("  one more step, or it stops when you log out:  "
                      "[bold]loginctl enable-linger[/]")
    elif action == "uninstall":
        console.print("[green]✓[/] removed" if svc.uninstall() else "[dim]not installed[/]")
    else:
        err_console.print("[red]show, install or uninstall[/]")
        raise typer.Exit(2)


def main() -> None:
    try:
        app()
    except ConfigError as e:
        err_console.print(f"[red]config problem:[/] {escape(str(e))}")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
