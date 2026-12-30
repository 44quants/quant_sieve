# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qsieve.engine import opencode_runner, runner

END = {"base_url": "http://localhost/v1", "model": "test", "num_ctx": 65536}


@pytest.mark.parametrize("cancel", [True, False])
def test_silent_agent_stops(tmp_path, monkeypatch, cancel):
    code = "import time; print('partial', end='', flush=True); time.sleep(8)"
    monkeypatch.setattr(opencode_runner, "_sandbox_cmd",
                        lambda *_: [sys.executable, "-c", code])
    start = time.monotonic()
    result = opencode_runner.run_agentic_case(
        END, "task", tmp_path, 1,
        abort=lambda: cancel and time.monotonic() - start > 0.1)
    assert result.chat.error == ("aborted" if cancel else "timeout after 1s")
    assert result.chat.timed_out == (not cancel)
    assert time.monotonic() - start < 5


def test_drains_events(tmp_path, monkeypatch):
    code = """for i in range(50): print('{"type":"text","text":"ok"}')"""
    monkeypatch.setattr(opencode_runner, "_sandbox_cmd",
                        lambda *_: [sys.executable, "-c", code])
    result = opencode_runner.run_agentic_case(END, "task", tmp_path, 5)
    assert not result.chat.error
    assert result.chat.text == "ok" * 50


def test_names_the_error_opencode_reports(tmp_path, monkeypatch):
    code = """print('{"type":"step_start"}'); print('{"type":"error","error":{"message":"tiny does not support tools"}}'); exit(1)"""
    monkeypatch.setattr(opencode_runner, "_sandbox_cmd",
                        lambda *_: [sys.executable, "-c", code])
    result = opencode_runner.run_agentic_case(END, "task", tmp_path, 5)
    assert result.chat.error == "opencode exited 1: tiny does not support tools"


@pytest.mark.parametrize("override,expected", [(None, 31), (11, 11)])
def test_agent_timeout_options(tmp_path, monkeypatch, override, expected):
    execute = Mock(return_value=opencode_runner.AgenticResult())
    monkeypatch.setattr(runner, "run_agentic_case", execute)
    monkeypatch.setattr(runner, "materialize_workspace", lambda *_: tmp_path)
    spec = SimpleNamespace(workspace_dir=None)
    case = SimpleNamespace(workspace_files={}, timeout_s=override)
    harness = runner.Runner(runner.Config(), Mock(), {}, runner.EventBus())
    harness.engines = Mock()
    harness._run_opencode(spec, case, "task", "test", {"timeout_s": 31}, None, None)
    assert execute.call_args.kwargs["timeout_s"] == expected


def test_agent_is_told_its_time():
    assert "Time limit: 60 minutes in total" in opencode_runner.time_note(3600)
    assert "Time limit: 90 seconds in total" in opencode_runner.time_note(90)


@pytest.mark.parametrize("error", ["aborted", "timeout after 1s", "opencode exited 1"])
@pytest.mark.parametrize("diagnose", [True, False])
def test_failed_agent_workspace_removed(tmp_path, error, diagnose):
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    harness = runner.Runner(runner.Config(), Mock(), {}, runner.EventBus())
    harness.engines = Mock()
    harness.engines.acquire.return_value = []
    harness.engines.gone.return_value = False
    grader = SimpleNamespace(kind="verify_script", options={
        "diagnose_timeout": diagnose,
        "command": "test -f partial && echo SCORE=0.8",
    })
    (workdir / "partial").touch()
    case = SimpleNamespace(id="task", params=[], prompt="task", grader=grader, timeout_s=None)
    spec = SimpleNamespace(id="suite", runner="opencode", defaults={}, cases=[case],
                           base_dir=tmp_path)
    harness.order_by_ctx = lambda specs, *_: specs
    chat = runner.ChatResult(error=error, timed_out=error.startswith("timeout"))
    harness._run_opencode = Mock(return_value=(chat, [], workdir))
    harness._run_body("run", [spec], runner.RunJob(["suite"], "test", {}), None)
    assert not workdir.exists()
    fields = harness.db.update_case.call_args.kwargs
    assert fields["error"] == error
    assert "score_auto" not in fields
    if diagnose and chat.timed_out:
        assert fields["status"] == "timeout"
        assert fields["grader_detail_json"]["progress_pct"] == 80
    else:
        assert "grader_detail_json" not in fields


def test_cli_keeps_model_tags_separate(monkeypatch, tmp_path):
    from typer.testing import CliRunner
    from qsieve import cli

    spec = SimpleNamespace(id="suite", cases=[SimpleNamespace(id="task")])
    db = Mock()
    db.get_run.return_value = {"status": "completed"}
    db.models_with_results.return_value = []
    db.get_cases.return_value = []
    harness = runner.Runner(runner.Config(home=tmp_path), db, {"suite": spec}, runner.EventBus())
    harness.engines = Mock()
    harness.engines.resolve = lambda m, _: (m.replace("-256k", ""), m)
    harness.execute = Mock()
    db.get_run.return_value["model"] = "a"
    db.get_run.return_value["error"] = None
    monkeypatch.setattr(harness, "order_by_ctx", lambda specs, *_: specs)
    monkeypatch.setattr(runner, "hardware_string", lambda: "test")
    monkeypatch.setattr(cli, "_ctx", lambda: (runner.Config(home=tmp_path), db, {}, [], None, harness))
    monkeypatch.setattr(cli, "match_tests", lambda *_: [spec])
    monkeypatch.setattr(cli, "_cli_progress", Mock())
    monkeypatch.setattr(cli, "RunLock", Mock())
    result = CliRunner().invoke(cli.app, ["run", "-t", "suite", "-m", "a-256k", "-m", "b"])
    assert result.exit_code == 0, result.output
    first, second = db.create_run.call_args_list
    assert first.kwargs["options"]["launched_tag"] == "a-256k"
    assert "launched_tag" not in second.kwargs["options"]
