# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regressions: each of these was wrong once."""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qsieve import config, server
from qsieve.config import Config, ConfigError
from qsieve.db import DB
from qsieve.engine import sandbox
from qsieve.engine.graders import GradeContext, grade
from qsieve.engine.judge import grading_context
from qsieve.engine.ollama import OllamaClient
from qsieve.engine.runner import RunJob, Runner
from qsieve.engine.runlock import RunLock
from qsieve.spec import GraderSpec, load_all, load_test_file


# ------------------------------------------------------------ graders
@pytest.mark.parametrize("answer,expected,ok", [
    ("= 1,000", 1000, True), ("= 1,000", 1, True), ("1,234,567", 1234567, True),
    ("12\u00a0500 zł", 12500, True), ("x = \u22125", -5, True), ("x = -5", 5, False),
    ("3,14", 3.14, True), ("0,125", 0.125, True), ("0,125", 125, False),
    ("2\n\n2", 2, True), ("1 000,50", 1000.5, True), ("42.", 42, True),
    ("no idea", 1, False), ("17", 18, False),
])
def test_numeric_reads_numbers(answer, expected, ok):
    r = grade(GraderSpec("numeric", {"expected": expected, "rel_tolerance": 0.0001}),
              answer, GradeContext())
    assert (r.score == 1.0) is ok


@pytest.mark.parametrize("test,case,answer,score", [
    # a slang word inside another word is not slang
    ("pl-redakcja", "mail-do-urzedu", "Szanowni Państwo, proszę o kolorowy druk, kolega czeka.", 1.0),
    ("pl-redakcja", "mail-do-urzedu", "Hej,\nproszę o odpowiedź", 0.4),
    # an impersonal note is as official as "informuję"
    ("pl-redakcja", "notatka-sluzbowa",
     "Drukarka wypadła z eksploatacji mimo serwisu; kolejki na parterze, raporty na piątek.", 1.0),
    # "by Friday" is a deadline, not a day
    ("pl-tlumaczenie", "form-office", "Proszę zwrócić podpisany formularz do piątku.", 1.0),
    ("pl-tlumaczenie", "form-office", "Proszę zwrócić podpisany formularz w piątek.", 0.4),
    ("pl-tlumaczenie", "regret-letter", "Z przykrością informujemy, że odmówiono przyjęcia wniosku.", 1.0),
    ("pl-tlumaczenie", "regret-letter", "Państwa podanie nie zostało uwzględnione.", 1.0),
    ("pl-tlumaczenie", "regret-letter", "Państwa wniosek został przyjęty.", 0.0),
])
def test_patterns_next_to_a_verdict(test, case, answer, score):
    spec, _ = load_test_file(Path(server.__file__).parent / "builtin_tests" / f"{test}.yaml")
    r = grade(next(c for c in spec.cases if c.id == case).grader, answer, GradeContext())
    assert r.score == pytest.approx(score)


needs_bwrap = pytest.mark.skipif(not sandbox.available(), reason="bubblewrap missing")


@needs_bwrap
def test_model_code_is_locked_in(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "hunter2")
    (tmp_path / "answer.txt").write_text("key")
    script = """
      ls ~/.config ~/.ssh ~/.bashrc >/dev/null 2>&1 || echo home-hidden
      test -z "$MY_API_KEY" && echo no-secret
      test "$(cat "$QSIEVE_TEST_DIR/answer.txt")" = key && echo test-dir-readable
      touch "$QSIEVE_TEST_DIR/x" 2>/dev/null || echo test-dir-readonly
      touch here && echo workspace-writable
      (exec 3<>/dev/tcp/127.0.0.1/%d) 2>/dev/null || echo no-network
      echo SCORE=0.5"""
    with socket.create_server(("127.0.0.1", 0)) as s:
        r = grade(GraderSpec("verify_script", {"command": script % s.getsockname()[1]}),
                  "hi", GradeContext(test_dir=tmp_path))
    assert r.score == 0.5
    assert r.detail["stdout"].split()[:-1] == [
        "home-hidden", "no-secret", "test-dir-readable", "test-dir-readonly",
        "workspace-writable", "no-network"]


def test_no_sandbox_means_no_execution(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "available", lambda: False)
    g = GraderSpec("verify_script", {"command": "echo SCORE=1"})
    r = grade(g, "", GradeContext())
    assert r.score is None and r.needs_review and "bubblewrap" in r.detail["error"]
    assert grade(g, "", GradeContext(allow_unsandboxed=True)).score == 1.0


# ------------------------------------------------------------ ollama client
@pytest.fixture
def fake_ollama():
    """Says whatever `script` yields; None hangs until the client hangs up."""
    state = {"script": [], "hung_up": threading.Event()}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            try:
                for item in state["script"]:
                    if item is None:
                        self.connection.settimeout(5)
                        if self.connection.recv(1) == b"":
                            state["hung_up"].set()
                        return
                    self.wfile.write(json.dumps(item).encode() + b"\n")
                    self.wfile.flush()
                    time.sleep(0.01)
            except OSError:
                state["hung_up"].set()

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state["client"] = OllamaClient(f"http://127.0.0.1:{srv.server_port}")
    yield state
    srv.shutdown()


def tok(t, **kw):
    return {"message": {"content": t}, **kw}


def test_time_limit_counts_the_whole_answer(fake_ollama):
    fake_ollama["script"] = (tok("a") for _ in range(100_000))   # never silent
    r = fake_ollama["client"].chat("m", [], timeout_s=1)
    assert r.timed_out and r.text and 900 < r.duration_ms < 2000
    assert fake_ollama["hung_up"].wait(3)       # or ollama keeps generating


def test_abort_interrupts_a_silent_model(fake_ollama):
    fake_ollama["script"] = [None]
    t = time.monotonic()
    r = fake_ollama["client"].chat("m", [], abort=lambda: time.monotonic() - t > 0.2)
    assert r.error == "aborted" and time.monotonic() - t < 2
    assert fake_ollama["hung_up"].wait(3)


def test_errors_inside_the_stream_are_errors(fake_ollama):
    fake_ollama["script"] = [tok("a"), {"error": "runner crashed"}]
    assert "runner crashed" in fake_ollama["client"].chat("m", []).error
    fake_ollama["script"] = [tok("a")]
    assert "before the answer was complete" in fake_ollama["client"].chat("m", []).error
    fake_ollama["script"] = [tok("a"), tok("b", done=True, done_reason="stop")]
    r = fake_ollama["client"].chat("m", [])
    assert (r.text, r.error, r.done_reason) == ("ab", None, "stop")
    fake_ollama["script"] = [tok("a"), {"error": "prediction aborted, token repeat limit reached"}]
    r = fake_ollama["client"].chat("m", [])
    assert (r.text, r.error, r.done_reason) == ("a", None, "loop")


# ------------------------------------------------------------ specs
GOOD = "id: {id}\ncases:\n  - id: a\n    prompt: hi\n    grader: {{kind: exact, expected: hi}}\n"


def test_one_bad_file_does_not_take_down_the_rest(tmp_path):
    (tmp_path / "ok.yaml").write_text(GOOD.format(id="ok"))
    (tmp_path / "bad.yaml").write_text(GOOD.format(id="bad") + "    weight: heavy\nversion: '1.x'\ntags: 5\n")
    tests, errors = load_all([tmp_path])
    assert set(tests) == {"ok", "bad"} and len(errors) == 3


def test_workspace_yaml_is_not_a_test(tmp_path):
    ws = tmp_path / "agentic" / "workspace"
    ws.mkdir(parents=True)
    (tmp_path / "agentic" / "test.yaml").write_text(GOOD.format(id="agentic"))
    (ws / "docker-compose.yaml").write_text("services: {}")
    (tmp_path / "agentic" / "fixture.yaml").write_text("a: 1")
    tests, errors = load_all([tmp_path])
    assert set(tests) == {"agentic"} and not errors


def test_edits_show_up_despite_the_cache(tmp_path):
    f = tmp_path / "t.yaml"
    f.write_text(GOOD.format(id="one"))
    assert set(load_all([tmp_path])[0]) == {"one"}
    f.write_text(GOOD.format(id="other"))
    assert set(load_all([tmp_path])[0]) == {"other"}


def test_bad_pattern_is_reported(tmp_path):
    f = tmp_path / "t.yaml"
    f.write_text("id: t\ncases:\n  - id: a\n    prompt: hi\n    grader: {kind: regex, pattern: '(('}\n")
    assert "not a valid regular expression" in load_test_file(f)[1][0]


def test_judge_sees_rubrics_nested_in_multi(tmp_path):
    (tmp_path / "t.yaml").write_text(
        "id: t\nname: T\ncases:\n  - id: a\n    prompt: hi\n    grader:\n      kind: multi\n"
        "      graders:\n        - {kind: contains, terms: [x]}\n        - {kind: manual, rubric: be kind}\n")
    tests, _ = load_all([tmp_path])
    assert grading_context(tests, {"test_id": "t", "case_id": "a"}) == ("be kind", "", "T")


# ------------------------------------------------------------ config
def test_broken_config_is_not_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    f = tmp_path / "quantsieve" / "config.toml"
    f.parent.mkdir()
    for text in ("home = [", 'port = "x"', "port = 0", 'allow_unsandboxed = "no"', "home = 3"):
        f.write_text(text)
        with pytest.raises(ConfigError):
            config.load_config()
    f.write_text('port = 9000\nopencode_timeout_s = 5\nhome = "~/q"')
    monkeypatch.setenv("QSIEVE_PORT", "9001")
    c = config.load_config()
    assert (c.port, c.opencode_timeout_s, c.home) == (9001, 5, Path.home() / "q")


# ------------------------------------------------------------ server
@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    monkeypatch.chdir(tmp_path)
    cfg = Config(home=tmp_path / "home", ollama_url="http://127.0.0.1:1")
    cfg.ensure_dirs()
    c = TestClient(server.create_app(cfg), base_url="http://127.0.0.1")
    c.cfg = cfg
    c.headers["Authorization"] = "Bearer " + config.ensure_token(cfg.conf_dir)
    return c


def test_auth(app):
    anon = TestClient(app.app, base_url="http://127.0.0.1", follow_redirects=False)
    assert anon.get("/api/runs").status_code == 401
    assert anon.get("/api/runs", headers={"Authorization": "Bearer ąę".encode()}).status_code == 401
    assert anon.post("/api/login", json={"token": "ąę"}).status_code == 401
    assert anon.get("/").headers["location"] == "/login"
    assert app.get("/api/runs", headers={"Host": "evil.example"}).status_code == 403
    assert app.post("/api/launch", json={}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert app.get("/").headers["x-frame-options"] == "DENY"
    assert (app.cfg.conf_dir / "token").stat().st_mode & 0o777 == 0o600


def test_pages_link_versioned_files(app):
    import re
    html = app.get("/login").text
    links = re.findall(r'(?:src|href)="(/v-[^"]+)"', html + app.get("/").text)
    assert any(x.endswith("app.js") for x in links)
    anon = TestClient(app.app, base_url="http://127.0.0.1", follow_redirects=False)
    for x in links:
        r = anon.get(x)                       # the login page needs them too
        assert r.status_code == 200 and "immutable" in r.headers["cache-control"]
    assert anon.get("/v-00000000/api/runs").status_code in (307, 401, 404)


def test_notes_for_models_with_a_slash(app):
    url = "/api/models/SpeakLeash%2Fbielik:Q4/notes"
    assert app.post(url, json={"note": "good Polish"}).status_code == 200
    assert app.get(url).json()["notes"][0]["note"] == "good Polish"


def test_editing_a_directory_test_keeps_its_folder(app):
    d = app.cfg.user_tests_dir / "forge"
    d.mkdir()
    (d / "test.yaml").write_text(GOOD.format(id="forge"))
    (d / "verify.sh").write_text("echo SCORE=1")
    r = app.put("/api/tests/forge", json={"yaml": GOOD.format(id="forge") + "    weight: 2\n"})
    assert r.json()["path"] == str(d / "test.yaml")
    assert not (app.cfg.user_tests_dir / "forge.yaml").exists()
    moved = Path(app.delete("/api/tests/forge").json()["moved_to"])
    assert (moved / "verify.sh").exists() and not d.exists()
    assert app.get("/api/tests/forge").status_code == 404


def test_score_must_be_a_number(app):
    r = app.post("/api/review", content='{"result_id": 1, "score": NaN}',
                 headers={"Content-Type": "application/json"})
    assert r.status_code in (400, 422)


# ------------------------------------------------------------ runs
def spec(tmp_path):
    (tmp_path / "t.yaml").write_text(GOOD.format(id="t"))
    return load_all([tmp_path])[0]


def wait(cond, s=5):
    end = time.monotonic() + s
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    assert cond()


def test_aborting_a_queued_run_is_immediate(tmp_path):
    cfg = Config(home=tmp_path, ollama_url="http://127.0.0.1:1")
    db = DB(cfg.db_path)
    runner = Runner(cfg, db, spec(tmp_path), server.EventBus())
    gpu = RunLock(tmp_path / "run.lock")
    gpu.acquire({"via": "test"})
    a, b = (runner.launch(RunJob(["t"], "m", {})) for _ in range(2))
    assert runner.abort(b)                 # behind a, which waits for the GPU
    assert db.get_run(b)["status"] == "aborted"
    assert db.get_cases(b)[0]["status"] == "aborted"
    assert db.get_run(a)["status"] == "queued"
    runner.shutdown()
    assert db.get_run(a)["status"] == "aborted" and not runner.active(a)
    gpu.release()


def test_restart_keeps_the_run_of_a_live_cli(tmp_path):
    cfg = Config(home=tmp_path, ollama_url="http://127.0.0.1:1")
    db = DB(cfg.db_path)
    live, dead = (db.create_run("m", ["t"], 1, 42, {}) for _ in range(2))
    for r in (live, dead):
        assert db.start_run(r)
    gpu = RunLock(tmp_path / "run.lock")
    gpu.acquire({"via": "cli"})
    gpu.describe(run_id=live)
    server.AppState(cfg)
    assert db.get_run(live)["status"] == "running"
    assert db.get_run(dead)["status"] == "aborted"
    gpu.release()


def test_one_daemon_per_database(tmp_path):
    first = server.claim(tmp_path / "q.db")
    assert first and server.claim(tmp_path / "q.db") is None
    first.close()
    assert server.claim(tmp_path / "q.db")


def test_tab_inbox_joins_tokens():
    import asyncio

    async def go():
        box = server._Inbox(asyncio.get_running_loop())
        base = {"type": "delta", "run_id": "r", "test_id": "t", "case_id": "c"}
        for ch in "abc":
            box.put_nowait({**base, "delta": ch})
        box.put_nowait({"type": "case_done", "run_id": "r"})
        return await box.take()
    evs = asyncio.run(go())
    assert (evs[0]["delta"], evs[0]["n"], evs[1]["type"]) == ("abc", 3, "case_done") and len(evs) == 2


def test_review_count_matches_the_queue(tmp_path):
    db = DB(tmp_path / "q.db")
    for i in range(3):
        r = db.create_run("m", ["t"], 1, 42, {})
        db.add_case(r, "t", "a")
        db.update_case(r, "t", "a", status="needs_review")
        db.set_run_status(r, "completed")
    assert db.review_count() == len(db.review_queue())


def test_model_digest_comes_from_the_tag_list(monkeypatch):
    from qsieve.engine.ollama import OllamaClient

    client = OllamaClient("http://127.0.0.1:1")
    monkeypatch.setattr(client, "list_models", lambda: [
        {"name": "a:latest", "digest": "one"}, {"name": "org/b:4b", "digest": "two"}])
    assert client._digest("a") == "one"
    assert client._digest("org/b:4b") == "two"
    assert client._digest("gone:1b") == ""


def test_leaderboard_stays_fast_with_many_results(tmp_path):
    import time

    db = DB(tmp_path / "q.db")
    for m in range(20):
        rid = f"{m:012x}"
        db._conn.execute("INSERT INTO runs(id, model, status, created_at) VALUES (?,?,?,?)",
                       (rid, f"m{m}-256k:4b", "completed", f"2026-01-{m + 1:02d}"))
        db._conn.executemany(
            "INSERT INTO case_results(run_id, test_id, case_id, status, score_auto, created_at) VALUES (?,?,?,?,?,?)",
            [(rid, f"t{t}", f"c{c}", "scored", 100, "2026") for t in range(50) for c in range(10)])
    t0 = time.perf_counter()
    cells = db.leaderboard()
    assert len(cells) == 1000 and cells[0]["model"] == "m0:4b" and cells[0]["n"] == 10
    assert time.perf_counter() - t0 < 2


def test_first_token_time_leaves_agent_cases_out(tmp_path):
    db = DB(tmp_path / "q.db")
    db._conn.execute("INSERT INTO runs(id, model, status, created_at) VALUES ('r', 'm', 'completed', '2026')")
    db._conn.executemany(
        "INSERT INTO case_results(run_id, test_id, case_id, status, score_auto, ttft_ms, transcript_json, created_at)"
        " VALUES ('r', ?, 'c', 'scored', 100, ?, ?, '2026')", [("chat", 300, None), ("agentic-x", 900_000, "[]")])
    assert {c["test_id"]: c["avg_ttft"] for c in db.leaderboard()} == {"chat": 300, "agentic-x": None}


def test_weights_count(app):
    (app.cfg.user_tests_dir / "w.yaml").write_text(
        "id: w\nscoring: {weight: 2}\ncases:\n"
        "  - {id: a, prompt: x, weight: 3, grader: {kind: exact, expected: x}}\n"
        "  - {id: b, prompt: x, grader: {kind: exact, expected: x}}\n")
    db = DB(app.cfg.db_path)
    r = db.create_run("m", ["w"], 2, 42, {})
    for cid, score in (("a", 100), ("b", 0)):
        db.add_case(r, "w", cid)
        db.update_case(r, "w", cid, status="scored", score_auto=score)
    db.set_run_status(r, "completed")
    cell = app.get("/api/leaderboard").json()["models"][0]["tests"]["w"]
    assert (cell["score"], cell["weight"]) == (75, 2)


def test_profile_compares_with_the_others(app):
    db = DB(app.cfg.db_path)
    for model, score in (("org/me:1", 100), ("b:1", 0), ("c:1", 50)):
        r = db.create_run(model, ["t"], 1, 42, {})
        db.add_case(r, "t", "a")
        db.update_case(r, "t", "a", status="scored", score_auto=score, thinking="hmm", response="x")
        db.set_run_status(r, "completed")
    p = app.get("/api/models/org%2Fme:1/profile").json()
    c = p["cases"][0]
    assert (c["score"], c["field_n"], c["field_mean"], c["thinking_chars"], len(p["runs"])) == (100, 2, 25, 3, 1)
    assert app.get("/api/models/nobody/profile").status_code == 404


@pytest.mark.parametrize("line, plain, ends", [
    ("kotów", 1, 1), ("**kotów**", 1, 1), ("Poprawna forma to: **kotów**.", 0, 1),
    ("niekotów", 0, 0), ("kotów nie ma", 0, 0), ("", 0, 0)])
def test_last_line_ends_and_markdown(line, plain, ends):
    for opts in ({"expected": "kotów"}, {"pattern": "kot(ów|ow)"}):
        for more, want in (({}, plain), ({"ends": True}, ends)):
            g = GraderSpec(kind="last_line", options={**opts, **more})
            assert grade(g, f"Zastanówmy się.\n{line}", GradeContext()).score == want


def test_regrade_keeps_verdicts_and_skips_changed_questions(tmp_path):
    from qsieve.engine.regrade import regrade
    (tmp_path / "t.yaml").write_text(
        "id: t\nname: T\ncategory: a/b\nrunner: chat\ncases:\n" + "".join(
            f"  - id: {c}\n    prompt: hi\n    grader: {{kind: last_line, expected: cats}}\n" for c in "abc"))
    tests = load_all([tmp_path])[0]
    db = DB(tmp_path / "q.db")
    rid = db.create_run("m", ["t"], 3, 42, {})
    for c, prompt in (("a", "hi"), ("b", "hi"), ("c", "an older question")):
        db.add_case(rid, "t", c)
        db.update_case(rid, "t", c, status="scored", score_auto=0, response="**cats**", prompt_rendered=prompt)
    db.set_human_score(next(x["id"] for x in db.get_cases(rid) if x["case_id"] == "b"), 40)
    changed, skipped = regrade(db, tests)
    assert [c["case_id"] for c in changed] == ["a", "b"] and skipped == 1
    assert {c["score_auto"] for c in db.get_cases(rid)} == {0}      # a preview saves nothing
    regrade(db, tests, write=True)
    assert [(c["score_auto"], c["score_human"]) for c in db.get_cases(rid)] == [(100, None), (100, 40), (0, None)]


def test_now_names_the_running_case(app, monkeypatch):
    from qsieve.engine import gpu
    monkeypatch.setattr(gpu, "_smi", lambda q: [["0", "NVIDIA GeForce RTX 3090", "12288", "24576", "50", "60", "200.4"]])
    monkeypatch.setattr(gpu, "RAPL", Path("/nowhere"))
    monkeypatch.setattr(gpu, "_cpu", None)
    d = app.get("/api/now").json()
    assert d["run"] is None and d["cpu_watts"] is None
    assert d["gpus"] == [{"index": 0, "name": "RTX 3090", "used_gb": 12.0, "total_gb": 24,
                          "busy_pct": 50, "temp_c": 60, "watts": 200}]
    db = DB(app.cfg.db_path)
    rid = db.create_run("m", ["t"], 1, 42, {})
    db.start_run(rid)
    db.add_case(rid, "t", "a")
    assert (r := app.get("/api/now").json()["run"])["case_id"] is None and r["case_started_at"] is None
    db.update_case(rid, "t", "a", status="running")
    assert (r := app.get("/api/now").json()["run"])["case_id"] == "a" and r["case_started_at"] >= r["started_at"]


def rapl(root, **zones):
    for i, (name, uj) in enumerate(zones.items()):
        z = root / f"intel-rapl:{i}"
        z.mkdir(exist_ok=True)
        for f, v in (("name", name.replace("_", "-")), ("energy_uj", uj), ("max_energy_range_uj", 10**9)):
            (z / f).write_text(f"{v}\n")


def test_a_run_counts_the_processor_when_it_may(tmp_path, monkeypatch):
    from qsieve.engine import export, gpu
    monkeypatch.setattr(gpu, "_smi", lambda q: [["1024", "100", "1800", "60"]])
    monkeypatch.setattr(gpu, "RAPL", tmp_path)

    def run():
        t = gpu.Telemetry(every_s=0.05)
        t.start()
        time.sleep(0.12)
        rapl(tmp_path, package_0=720 * 10**6, psys=5)      # from 900: it started over at 1000
        time.sleep(0.12)
        return t.stop()
    assert "cpu_wh" not in run()                            # no counter when it started
    rapl(tmp_path, package_0=900 * 10**6, psys=1)
    used = run()
    assert used["cpu_wh"] == round(820 / 3600, 1) and used["cpu_watt_avg"] > 0 and used["gpu_watt_avg"] == 100
    assert export._energy({"gpu_wh": 10.0, "cpu_wh": 2.5}) == "12.5 Wh"
    assert export._energy({"gpu_wh": 10.0}) == "10.0 Wh, GPU only" and export._energy({}) == "–"


def test_a_rerun_of_one_case_leaves_the_others_in_the_review_queue(app):
    db = DB(app.cfg.db_path)
    for i, cases in enumerate(("ab", "a")):
        rid = db.create_run("m", ["t"], len(cases), 42, {})
        for c in cases:
            db.add_case(rid, "t", c)
            db.update_case(rid, "t", c, status="needs_review", response=f"answer {i}")
        db._x("UPDATE runs SET status = 'completed', created_at = ? WHERE id = ?", (f"2026-01-0{i + 1}", rid))
    items = app.get("/api/review").json()["items"]
    assert {(c["case_id"], c["response"]) for c in items} == {("a", "answer 1"), ("b", "answer 0")}
    assert app.get("/api/review/count").json()["n"] == 2 == sum(c["pending"] for c in db.leaderboard())


def test_review_shows_the_current_rubric_not_the_stored_copy(app):
    (app.cfg.user_tests_dir / "t.yaml").write_text(
        "id: t\nname: T\ncases:\n  - id: a\n    prompt: hi\n    grader: {kind: manual, rubric: new, reference: new too}\n")
    db = DB(app.cfg.db_path)
    rid = db.create_run("m", ["t", "gone"], 2, 42, {})
    for test in ("t", "gone"):
        db.add_case(rid, test, "a")
        db.update_case(rid, test, "a", status="needs_review", response="x",
                       grader_detail_json={"rubric": "old", "reference": "old"})
    db._x("UPDATE runs SET status = 'completed' WHERE id = ?", (rid,))
    shown = {c["test_id"]: json.loads(c["grader_detail_json"]) for c in app.get("/api/review").json()["items"]}
    assert (shown["t"]["rubric"], shown["t"]["reference"]) == ("new", "new too")
    assert shown["gone"]["rubric"] == "old"                              # the test was deleted since


def test_abort_says_when_a_run_belongs_to_a_terminal(app):
    db = DB(app.cfg.db_path)
    rid = db.create_run("m", ["t"], 1, 42, {})
    assert app.post(f"/api/runs/{rid}/abort").status_code == 409        # queued in another process
    db.start_run(rid)
    (app.cfg.home / "run.lock").write_text(json.dumps({"run_id": rid}))
    r = app.post(f"/api/runs/{rid}/abort")
    assert r.status_code == 409 and "Ctrl+C" in r.json()["detail"] and db.get_run(rid)["status"] == "running"
    (app.cfg.home / "run.lock").write_text("{}")                        # nobody holds it: left by a crash
    assert app.post(f"/api/runs/{rid}/abort").json()["zombie"] and db.get_run(rid)["status"] == "aborted"
