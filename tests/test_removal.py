# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deleting a model leaves nothing behind, and nothing else is touched."""
import csv
import io
import json
import threading
import tomllib
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from qsieve import config, server
from qsieve.config import Config, ConfigError
from qsieve.db import DB
from qsieve.engine import removal
from qsieve.engine.engines import Engines
from qsieve.engine.export import _error

A, B, C = (f"sha256-{c * 8}" for c in "abc")


@pytest.fixture
def ollama():
    """tag -> blobs; the tags of `stuck` survive a delete."""
    st = {"tags": {}, "stuck": set()}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _say(self, obj, code=200):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(obj).encode())

        def _body(self):
            return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

        def do_GET(self):
            rows = [{"name": t, "size": 2e9, "digest": t} for t in st["tags"]]
            self._say({"models": rows if self.path == "/api/tags" else []})

        def do_POST(self):
            blobs = st["tags"].get(self._body().get("name"), ())
            self._say({"modelfile": "".join(f"FROM /x/blobs/{b}\n" for b in blobs)})

        def do_DELETE(self):
            t = self._body()["model"]
            if t not in st["stuck"]:
                st["tags"].pop(t, None)
            self._say({})

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    st["url"] = f"http://127.0.0.1:{srv.server_port}"
    yield st
    srv.shutdown()


@pytest.fixture
def home(tmp_path, monkeypatch, ollama):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "conf/quantsieve").mkdir(parents=True)

    class Home:
        conf = tmp_path / "conf/quantsieve/config.toml"
        path = tmp_path / "home"

        def app(self, text=""):
            self.conf.write_text(f'home = "{self.path}"\nollama_url = "{ollama["url"]}"\n' + text)
            self.cfg = config.load_config()
            self.cfg.ensure_dirs()
            a = server.create_app(self.cfg)
            self.db: DB = a.state.db
            c = TestClient(a, base_url="http://127.0.0.1")
            c.headers["Authorization"] = "Bearer " + config.ensure_token(self.cfg.conf_dir)
            return c

        def run(self, model, status="completed", answer="four"):
            rid = self.db.create_run(model, ["t"], 1, 42, {})
            self.db.add_case(rid, "t", "c1")
            self.db.update_case(rid, "t", "c1", status="scored", response=answer, score_auto=50.0,
                                prompt_rendered="2+2?", human_note="so so")
            self.db.add_model_note(model, "a remark")
            self.db.set_run_status(rid, status)
            return rid
    return Home()


def everywhere(app):
    return "".join(app.get(u).text for u in
                   ("/api/models", "/api/leaderboard", "/api/runs", "/api/review", "/api/pacer"))


def test_delete_takes_all_tags_and_all_results(home, ollama):
    ollama["tags"] = {"big-256k:9b": [A], "big-1m:9b": [A], "big-256k-qs64k:9b": [A], "small:1b": [B]}
    app = home.app()
    for m in ("big:9b", "big-256k:9b", "small:1b"):
        home.run(m)
    p = app.get("/api/models/big:9b/removal").json()
    assert p["tags"] == ["big-1m:9b", "big-256k-qs64k:9b", "big-256k:9b"]
    assert (p["results"], p["stored_as"]) == ({"runs": 2, "cases": 2, "notes": 2}, ["big-256k:9b", "big:9b"])
    assert set(ollama["tags"]) > {"small:1b"}                 # looking changes nothing

    r = app.delete("/api/models/big:9b").json()
    assert set(ollama["tags"]) == {"small:1b"}
    assert "big" not in everywhere(app) and "small:1b" in everywhere(app)
    assert app.get("/api/models/big:9b/notes").json() == {"notes": []}
    assert home.db.names_kept() == {"small:1b"}
    assert home.db.count_about(["small:1b"]) == {"runs": 1, "cases": 1, "notes": 1}
    assert app.get("/api/models/big:9b/profile").status_code == 404
    assert app.delete("/api/models/big:9b").status_code == 404
    with zipfile.ZipFile(r["export"]) as z:
        assert len(json.loads(z.read(next(n for n in z.namelist() if n.endswith("json"))))["runs"]) == 2


def test_export_holds_everything(home, ollama):
    app = home.app()
    home.run("gone:1b", answer="a ``` fence")
    r = app.get("/api/models/gone:1b/export")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    files = {n.rsplit("/", 1)[1]: z.read(n).decode() for n in z.namelist()}
    assert "gone-1b_" in r.headers["content-disposition"]
    d = json.loads(files["results.json"])
    assert d["runs"][0]["cases"][0]["response"] == "a ``` fence" and d["notes"][0]["note"] == "a remark"
    assert next(csv.DictReader(io.StringIO(files["results.csv"])))["score"] == "50.0"
    assert "````\na ``` fence\n````" in files["answers.md"] and "2+2?" in files["answers.md"]
    assert files["report.md"].startswith("# gone:1b") and "Solved 0 of 1 question" in files["report.md"]
    assert _error("x {'error': {'message': 'too long', 'n': 1}}") == "too long"
    assert app.get("/api/models/nobody:1b/export").status_code == 404


def test_results_without_a_model_can_go_too(home, ollama):
    ollama["tags"] = {"small:1b": [B]}
    app = home.app()
    home.run("old:7b")
    r = app.delete("/api/models/old:7b?export=false").json()
    assert (r["export"], r["engine"]) == (None, "") and not (home.path / "exports").exists()
    assert home.db.names_kept() == set() and set(ollama["tags"]) == {"small:1b"}


def test_no_delete_during_a_run_or_when_ollama_keeps_it(home, ollama):
    ollama["tags"] = {"m:1b": [A]}
    app = home.app()
    rid = home.run("m:1b", status="queued")
    r = app.delete("/api/models/m:1b")
    assert r.status_code == 409 and "queued" in r.json()["detail"] and "m:1b" in ollama["tags"]
    home.db.set_run_status(rid, "completed")
    ollama["stuck"] = {"m:1b"}
    assert app.delete("/api/models/m:1b").status_code == 502
    assert home.db.names_kept() == {"m:1b"}                   # the results wait for a second try


SERVERS = """
# all of them
[[servers]]
name = "a:1"
url = "http://127.0.0.1:1"
model = "a"
start = "run -m {d}/a-00001-of-00002.gguf"

# b is a with edits
[[servers]]
name = "b:1"
url = "http://127.0.0.1:1"
model = "b"
start = "run-b"
files = ["{d}/a-00001-of-00002.gguf", "{d}/edits.bin"]
[servers.request]
x = 1

# c stays
[[servers]]
name = "c:1"
url = "http://127.0.0.1:2"
"""


def test_server_goes_with_its_files_but_shared_ones_stay(home, ollama, tmp_path):
    parts = [tmp_path / f"a-0000{i}-of-00002.gguf" for i in (1, 2)]
    for f in (*parts, tmp_path / "edits.bin", tmp_path / "b-00001-of-00002.gguf"):
        f.write_bytes(b"x")
    app = home.app(SERVERS.replace("{d}", str(tmp_path)))
    log = home.path / "servers/b-1.log"
    log.parent.mkdir(exist_ok=True)
    log.write_text("log")
    home.run("b:1")

    r = app.delete("/api/models/b:1").json()
    assert {f["path"].rsplit("/", 1)[1]: f["used_by"] for f in r["files"]} == {
        "a-00001-of-00002.gguf": ["a:1"], "a-00002-of-00002.gguf": ["a:1"], "edits.bin": []}
    assert all(f.exists() for f in parts) and not (tmp_path / "edits.bin").exists() and not log.exists()
    text = home.conf.read_text()
    assert "edits" not in text and "# all of them" in text and "# c stays" in text
    assert [s["name"] for s in tomllib.loads(text)["servers"]] == ["a:1", "c:1"]
    assert "b:1" not in everywhere(app)

    app.delete("/api/models/a:1?files=false")
    assert all(f.exists() for f in parts)
    assert [m["name"] for m in app.get("/api/models").json()["models"]] == ["c:1"]
    app.delete("/api/models/c:1")
    assert "servers" not in tomllib.loads(home.conf.read_text())
    assert (tmp_path / "b-00001-of-00002.gguf").exists()


def test_last_user_of_a_file_takes_it_along(home, ollama, tmp_path):
    f = tmp_path / "a-00001-of-00002.gguf"
    f.write_bytes(b"x")
    app = home.app(SERVERS.replace("{d}", str(tmp_path)))
    app.delete("/api/models/b:1")
    assert f.exists()
    app.delete("/api/models/a:1")
    assert not f.exists()


def test_config_in_an_unknown_style_is_left_alone(home, ollama):
    app = home.app('servers = [{name = "a:1", url = "http://127.0.0.1:1"}]\n')
    before = home.conf.read_text()
    r = app.delete("/api/models/a:1")
    assert r.status_code == 502 and "by hand" in r.json()["detail"]
    assert home.conf.read_text() == before


def test_daemon_follows_the_config_file(home, ollama):
    app = home.app()
    names = lambda: [m["name"] for m in app.get("/api/models").json()["models"]]
    assert names() == []
    home.conf.write_text(home.conf.read_text() + '[[servers]]\nname = "n:1"\nurl = "http://127.0.0.1:1"\n')
    assert names() == ["n:1"]
    home.conf.write_text("half [ edited")
    assert names() == ["n:1"]


def test_ollama_off_means_no_guessing(tmp_path):
    cfg = Config(home=tmp_path, ollama_url="http://127.0.0.1:1")
    with pytest.raises(removal.CannotRemove, match="does not answer"):
        removal.plan(Engines(cfg), DB(tmp_path / "q.db"), "m:1b")


def test_relink_takes_the_notes_along(home, ollama):
    home.app()
    home.run("old:1b")
    home.db.relink_model("old:1b", "new:1b")
    assert home.db.names_kept() == {"new:1b"}


def test_remove_server_needs_the_entry(home):
    home.app()
    with pytest.raises(ConfigError, match="has no"):
        config.remove_server("x:1")
