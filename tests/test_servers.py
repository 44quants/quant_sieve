# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Inference servers besides ollama, and who may use the GPUs."""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from qsieve import config, server
from qsieve.config import Config, ConfigError
from qsieve.db import DB
from qsieve.engine import engines, gpu
from qsieve.engine.engines import EngineError, Engines
from qsieve.engine.opencode_runner import _write_opencode_config
from qsieve.engine.runner import RunJob, Runner
from qsieve.engine.servers import ServerClient, ServerSpec, detect
from qsieve.spec import load_all, load_test_file

# A server that takes `delay` seconds to load and then says `script`.
FAKE = '''
import json, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port, model, delay = int(sys.argv[1]), sys.argv[2], float(sys.argv[3])
t0 = time.time()
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        up = time.time() - t0 >= delay
        if self.path == "/health": return self._json(200 if up else 503, {"status": "ok" if up else "loading"})
        if self.path == "/v1/models":
            return self._json(200, {"data": [{"id": model, "owned_by": "llamacpp", "meta": {"n_ctx": 4096, "n_params": 7e9, "size": 4e9, "ftype": "Q4_K - Medium"}}] if up else []})
        if self.path == "/props": return self._json(200, {"build_info": "b999", "default_generation_settings": {"n_ctx": 4096}, "model_path": "/m/Tiny-7B.Q4.gguf"})
        self._json(404, {})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "die" in body["messages"][-1]["content"]:
            import os, pathlib
            seen = pathlib.Path(sys.argv[0] + ".died")
            if "always" in body["messages"][-1]["content"] or not seen.exists():
                seen.touch(); os._exit(1)
        self.send_response(200); self.end_headers()
        say = lambda o: (self.wfile.write(b"data: " + json.dumps(o).encode() + b"\\n\\n"), self.wfile.flush())
        try:
            while "forever" in body["messages"][-1]["content"]:
                say({"choices": [{"delta": {"reasoning_content": "Let me try: mass pulls other mass. "}}]})
        except OSError:
            return
        say({"choices": [{"delta": {"reasoning_content": "hm "}}]})
        say({"choices": [{"delta": {"content": "hi"}}]})
        say({"choices": [{"delta": {}, "finish_reason": "stop"}], "timings": {"predicted_per_second": 30.5, "prompt_per_second": 400}})
        say({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 2}})
        self.wfile.write(b"data: [DONE]\\n\\n")
print("listening", flush=True)
ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def no_gpu(monkeypatch):
    monkeypatch.setattr(gpu, "holders", lambda *_: [])
    monkeypatch.setattr(gpu, "_smi", lambda *_: [])


@pytest.fixture
def fake(tmp_path):
    f = tmp_path / "fake.py"
    f.write_text(FAKE)
    made = []

    def make(name="tiny:7b", model="tiny", port=None, delay=0.0, **kw):
        port = port or free_port()
        s = ServerSpec(name=name, url=f"http://127.0.0.1:{port}", model=model, start_timeout_s=10,
                       start=f"{sys.executable} {f} {port} {model} {delay}", **kw)
        made.append(ServerClient(s, tmp_path / "servers"))
        return s
    yield make
    for c in made:
        c.stop()


def cfg_with(tmp_path, *servers):
    c = Config(home=tmp_path, ollama_url="http://127.0.0.1:1", servers=list(servers))
    c.ensure_dirs()
    return c


# ------------------------------------------------------------ client
class _Says(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_POST(self):
        self.server.body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(self.server.code)
        self.end_headers()
        for item in self.server.script:
            self.wfile.write((item if isinstance(item, str) else "data: " + json.dumps(item)).encode() + b"\n\n")


@pytest.fixture
def says(tmp_path):
    srv = HTTPServer(("127.0.0.1", 0), _Says)
    srv.code, srv.script = 200, []
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def ask(script, code=200, spec=None, **kw):
        srv.script, srv.code = script, code
        s = ServerSpec(name="m", url=f"http://127.0.0.1:{srv.server_port}/v1", model="id", **(spec or {}))
        return ServerClient(s, tmp_path).chat("m", [{"role": "user", "content": "q"}], **kw), srv
    yield ask
    srv.shutdown()


def delta(**kw):
    return {"choices": [{"delta": kw}]}


END = {"choices": [{"delta": {}, "finish_reason": "stop"}]}


def test_answer_thoughts_and_numbers(says):
    r, srv = says([delta(reasoning_content="think"), delta(content="4"), delta(content="2"), END,
                   {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3},
                    "timings": {"predicted_per_second": 41.239, "prompt_per_second": 900.04}}, "data: [DONE]"],
                  options={"temperature": 0.0, "seed": 7, "num_ctx": 8192, "num_predict": 50}, think=False,
                  spec={"request": {"reasoning_effort": "low", "chat_template_kwargs": {"a": 1}}})
    assert (r.text, r.thinking, r.error, r.done_reason) == ("42", "think", None, "stop")
    assert (r.tps, r.prompt_tps, r.prompt_tokens, r.eval_tokens) == (41.24, 900.0, 5, 3)
    b = srv.body
    assert (b["model"], b["temperature"], b["seed"], b["max_tokens"]) == ("id", 0.0, 7, 50)
    assert "num_ctx" not in b and b["reasoning_effort"] == "low"
    assert b["chat_template_kwargs"] == {"a": 1, "enable_thinking": False}


def test_server_errors_are_errors(says):
    assert "HTTP 400" in says(["nope"], code=400)[0].error
    assert "out of memory" in says([delta(content="a"), {"error": {"message": "out of memory"}}])[0].error
    assert "before the answer was complete" in says([delta(content="a")])[0].error
    r, _ = says([delta(content="a"), END])           # some servers never send [DONE]
    assert (r.text, r.error) == ("a", None)


def test_loading_time_is_kept_apart():
    from qsieve.engine.stream import Answer
    a = Answer()
    a.t0 -= 10                     # the request took 10 s, 8 of them loading
    a.say("x")
    a.result.load_ms = 8000
    r = a.finish()
    assert 1900 < r.ttft_ms < 2200 and 1900 < r.duration_ms < 2200


# ------------------------------------------------------------ life of a server
def test_start_use_stop(fake, tmp_path):
    c = ServerClient(fake(delay=0.6), tmp_path / "servers")
    assert c.state() == "down" and not c.can_stop
    c.start()
    assert c.state() == "ready" and c.can_stop
    m = c.show()
    assert (m["engine"], m["engine_version"], m["context_length"], m["parameter_size"], m["size_gb"]) \
        == ("llama.cpp", "b999", 4096, "7.0B", 4.0)
    assert c.agent_endpoint("x", 262144)["num_ctx"] == 4096
    # another process (a new daemon) can stop it too
    ServerClient(c.spec, tmp_path / "servers").stop()
    assert c.state() == "down" and not c.can_stop


def test_failed_start_says_why(tmp_path):
    s = ServerSpec(name="bad", url=f"http://127.0.0.1:{free_port()}",
                   start=f"{sys.executable} -c \"print('no such model'); raise SystemExit(3)\"")
    with pytest.raises(EngineError, match=r"exit 3.*no such model"):
        ServerClient(s, tmp_path).start()
    s.start = "/no/such/program"
    with pytest.raises(EngineError, match="cannot start"):
        ServerClient(s, tmp_path).start()


def test_start_can_be_aborted_and_times_out(fake, tmp_path):
    c = ServerClient(fake(delay=60), tmp_path / "servers")
    t = time.monotonic()
    with pytest.raises(EngineError, match="aborted"):
        c.start(abort=lambda: time.monotonic() - t > 0.5)
    assert c.state() == "down"
    c.spec.start_timeout_s = 1
    with pytest.raises(EngineError, match="not ready after 1s"):
        c.start()
    assert c.state() == "down"


# ------------------------------------------------------------ one owner for the GPUs
def test_engines_take_turns(fake, tmp_path, monkeypatch):
    port = free_port()
    a, b = fake("a:1", "a", port), fake("b:1", "b", port)      # same address, two models
    other = fake("other:1", "other")
    e = Engines(cfg_with(tmp_path, a, b, other))
    unloaded = []
    monkeypatch.setattr(e.ollama, "ps", lambda: ["chatty:4b"])
    monkeypatch.setattr(e.ollama, "unload", unloaded.append)
    st = lambda: e.states(max_age=0)
    e.acquire("a:1")
    assert st() == {"a:1": "ready", "b:1": "other", "other:1": "down"} and unloaded == ["chatty:4b"]
    e.release("a:1", next_model="a:1")                         # stays warm
    assert st()["a:1"] == "ready"
    e.acquire("a:1")
    e.acquire("b:1")                                           # needs a:1 gone
    assert st() == {"a:1": "other", "b:1": "ready", "other:1": "down"}
    e.acquire("other:1")
    assert st() == {"a:1": "down", "b:1": "down", "other:1": "ready"}
    e.acquire("llama3:8b")                                     # an ollama model
    assert set(st().values()) == {"down"}
    e.acquire("a:1")
    e.release("a:1")
    assert set(st().values()) == {"down"}


def test_a_server_the_user_started_stays_up(fake, tmp_path):
    s = fake()
    ServerClient(s, tmp_path / "servers").start()              # by the user
    e = Engines(cfg_with(tmp_path, s))
    e.acquire("tiny:7b")
    e.release("tiny:7b")
    assert e.states(max_age=0) == {"tiny:7b": "ready"}


def test_strangers_on_the_gpu_are_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(engines, "_FREE_WAIT_S", 0.1)
    monkeypatch.setattr(gpu, "holders", lambda *_: [{"pid": 7, "mib": 20480.0, "name": "/x/blender"},
                                                    {"pid": 8, "mib": 9000.0, "name": "/usr/lib/ollama/llama-server"}])
    notes = Engines(cfg_with(tmp_path)).acquire("llama3:8b")
    assert notes == ["the GPUs were shared with blender (pid 7, 20.0 GB)"]


def test_not_running_and_no_start_command(tmp_path):
    e = Engines(cfg_with(tmp_path, ServerSpec("x:1", f"http://127.0.0.1:{free_port()}")))
    with pytest.raises(EngineError, match="no 'start' command"):
        e.acquire("x:1")


# ------------------------------------------------------------ whole runs
TEST = "id: t\ncases:\n  - id: a\n    prompt: hi\n    grader: {kind: exact, expected: hi}\n"


def finish(runner, rid, s=15):
    end = time.monotonic() + s
    while runner.active(rid) and time.monotonic() < end:
        time.sleep(0.02)
    assert not runner.active(rid)
    return runner.db.get_run(rid)


def test_a_run_on_a_server(fake, tmp_path):
    (tmp_path / "t.yaml").write_text(TEST)
    cfg = cfg_with(tmp_path, fake(delay=1.1, quant="1.75-bit"))
    db = DB(cfg.db_path)
    r = Runner(cfg, db, load_all([tmp_path])[0], server.EventBus())
    rid = r.launch(RunJob(["t"], "tiny:7b", {}))
    run = finish(r, rid)
    assert (run["status"], run["error"], run["model"]) == ("completed", None, "tiny:7b")
    meta = json.loads(run["model_meta_json"])              # known only once it was up
    assert (meta["engine"], meta["engine_version"], meta["quantization_level"]) == ("llama.cpp", "b999", "1.75-bit")
    c = db.get_cases(rid)[0]
    assert (c["score_auto"], c["tps"], c["prompt_tps"], c["thinking"]) == (100, 30.5, 400, "hm ")
    assert c["started_at"] > run["started_at"]             # a case's clock leaves out the start of the server
    assert r.engines.states(max_age=0) == {"tiny:7b": "down"}


def test_a_server_that_does_not_start_fails_the_run_with_a_reason(tmp_path):
    (tmp_path / "t.yaml").write_text(TEST)
    s = ServerSpec("x:1", f"http://127.0.0.1:{free_port()}", start="false")
    cfg = cfg_with(tmp_path, s)
    r = Runner(cfg, DB(cfg.db_path), load_all([tmp_path])[0], server.EventBus())
    run = finish(r, r.launch(RunJob(["t"], "x:1", {})))
    assert run["status"] == "failed" and "did not start" in run["error"]


@pytest.mark.parametrize("prompt, status, score", [("die once", "completed", 100), ("die always", "failed", None)])
def test_a_server_that_dies_is_started_again_once(fake, tmp_path, prompt, status, score):
    (tmp_path / "t.yaml").write_text(TEST.replace("prompt: hi", f"prompt: {prompt}"))
    cfg = cfg_with(tmp_path, fake())
    r = Runner(cfg, DB(cfg.db_path), load_all([tmp_path])[0], server.EventBus())
    rid = r.launch(RunJob(["t"], "tiny:7b", {}))
    run = finish(r, rid)
    assert (run["status"], r.db.get_cases(rid)[0]["score_auto"]) == (status, score)
    assert status == "completed" or "went away twice at t/a" in run["error"]


def test_a_model_that_repeats_itself_is_stopped(fake, tmp_path):
    (tmp_path / "t.yaml").write_text(TEST.replace("prompt: hi", "prompt: go on forever"))
    cfg = cfg_with(tmp_path, fake())
    r = Runner(cfg, DB(cfg.db_path), load_all([tmp_path])[0], server.EventBus())
    rid = r.launch(RunJob(["t"], "tiny:7b", {}))
    case = finish(r, rid) and r.db.get_cases(rid)[0]
    assert (case["status"], case["score_auto"], case["done_reason"]) == ("scored", 0, "loop")
    assert 12_000 <= len(case["thinking"]) < 100_000


def test_a_loop_with_a_long_round_is_stopped():
    from qsieve.engine.stream import Answer
    a, said = Answer(), 0
    words = [f'"{i * 7919 % 99991:x}q" no e. ' for i in range(400)]      # one round: about 5,000 characters
    while not a.looping and said < 200_000:
        for w in words:
            a.think(w)
            said += len(w)
    assert said < 80_000


def test_a_long_simulation_is_not_a_loop():
    from qsieve.engine.stream import Answer
    a, x = Answer(), 7
    for i in range(3000):
        x = (x * 1103 + 12345) % 9973
        a.think(f"Step {i}: pot {x % 6} has {x % 13} pebbles, move {x % 4} on, total {x}.\n")
        assert not a.looping


# ------------------------------------------------------------ config, API, specs
def test_config_of_servers(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    f = tmp_path / "quantsieve" / "config.toml"
    f.parent.mkdir()
    one = '[[servers]]\nname = "a:1"\nurl = "http://127.0.0.1:1"\n'
    for text, why in (('[[servers]]\nurl = "http://x"\n', "'name' is missing"),
                      (one + "prot = 1\n", "unknown setting"), (one + 'num_ctx = "8k"\n', "must be of type int"),
                      (one + one, "used twice"), (one + one.replace("a:1", "b:1"), "both need 'model'"),
                      (one.replace("http://", ""), "must start with http"), (one.replace("a:1", "a b"), "letters"),
                      (one.replace("a:1", "a-256k:1"), "context size"), ("servers = 3\n", "[[servers]]")):
        f.write_text(text)
        with pytest.raises(ConfigError, match=why.replace("[", r"\[").replace("]", r"\]")):
            config.load_config()
    f.write_text(one + "size_gb = 300\n[servers.request]\nreasoning_effort = 'low'\n")
    s = config.load_config().servers[0]
    assert (s.size_gb, s.request, s.local) == (300.0, {"reasoning_effort": "low"}, True)


def test_api_lists_servers_even_without_ollama(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    monkeypatch.chdir(tmp_path)
    cfg = cfg_with(tmp_path / "home", fake(params="7B"), ServerSpec("off:1", f"http://127.0.0.1:{free_port()}"))
    app = TestClient(server.create_app(cfg), base_url="http://127.0.0.1")
    app.headers["Authorization"] = "Bearer " + config.ensure_token(cfg.conf_dir)
    d = app.get("/api/models").json()
    assert d["ollama"]["up"] is False
    got = {m["name"]: (m["state"], m["runnable"], m["parameter_size"]) for m in d["models"]}
    assert got == {"tiny:7b": ("down", True, "7B"), "off:1": ("down", False, "")}


def test_detect_writes_an_entry(fake, tmp_path):
    s = fake()
    assert detect(s.url) is None
    ServerClient(s, tmp_path / "servers").start()
    d = detect(s.url)
    assert (d["suggested_name"], d["engine"], d["server_model"]) == ("tiny-7b.q4", "llama.cpp", "tiny")


def test_agent_config_names_the_engine(tmp_path):
    _write_opencode_config(tmp_path, {"base_url": "http://h/v1", "model": "m", "num_ctx": 65536, "api_key": "k"})
    p = json.loads((tmp_path / "opencode.json").read_text())["provider"]["qsieve"]
    assert p["options"] == {"baseURL": "http://h/v1", "apiKey": "k"}
    assert p["models"]["m"]["limit"] == {"context": 65536, "output": 16384}


def test_old_runner_name_still_works(tmp_path):
    f = tmp_path / "t.yaml"
    for text, want in (("runner: ollama\n", "chat"), ("runner: chat\n", "chat"), ("", "chat"), ("runner: opencode\n", "opencode")):
        f.write_text(text + TEST)
        s, errs = load_test_file(f)
        assert (s.runner, errs) == (want, [])


def test_old_databases_get_the_new_columns(tmp_path):
    db = DB(tmp_path / "q.db")
    for t, cols in (("runs", ("error", "telemetry_json")), ("case_results", ("load_ms", "prompt_tps", "started_at"))):
        for c in cols:
            db._conn.execute(f"ALTER TABLE {t} DROP COLUMN {c}")
    db._conn.execute("INSERT INTO runs(id, model, created_at) VALUES ('r', 'm', '2026')")
    db._conn.execute("PRAGMA user_version = 2")
    db._conn.commit()
    db = DB(tmp_path / "q.db")
    assert db.get_run("r")["telemetry_json"] == "{}" and db.get_run("r")["error"] is None
    db.add_case("r", "t", "a")
    assert db.get_cases("r")[0]["started_at"] is None
