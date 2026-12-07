from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import threading
import time

import click
import pytest

from android_autopilot.batch import parse_batch_steps, run_batch
from android_autopilot.daemon import (
    daemon_status,
    send_daemon_request,
    serve_daemon,
    stop_daemon,
)
from android_autopilot.entrypoint import _first_command, _should_use_daemon


def test_parse_batch_inline_respects_quotes_and_comments():
    steps = parse_batch_steps(
        commands_text='aap open com.example.app; click --text "a;b"; # comment\n wait --activity MainActivity'
    )
    assert steps == [
        ["open", "com.example.app"],
        ["click", "--text", "a;b"],
        ["wait", "--activity", "MainActivity"],
    ]


def test_parse_batch_json_strings_and_dicts():
    payload = json.dumps(
        [
            "open com.example.app",
            {"cmd": "wait", "activity": "MainActivity", "timeout": 5},
            {"op": "click", "text": "设置", "contains": True},
            {"cmd": "tree", "interactive_only": True},
            {"cmd": "key", "key": "back"},
            {"cmd": "sleep", "seconds": 0.1},
        ]
    )
    steps = parse_batch_steps(file_path="-", stdin_stream=io.StringIO(payload))
    assert steps == [
        ["open", "com.example.app"],
        ["wait", "--activity", "MainActivity", "--timeout", "5"],
        ["click", "--text", "设置", "--contains"],
        ["tree", "--interactive-only"],
        ["key", "back"],
        ["sleep", "0.1"],
    ]


def test_run_batch_executes_steps_and_handles_errors():
    @click.group()
    @click.option("-s", "--serial", default=None)
    @click.option("--json", "as_json", is_flag=True)
    @click.option("--timeout-scale", type=float, default=1.0)
    @click.option("--no-daemon", is_flag=True)
    def dummy_cli(serial, as_json, timeout_scale, no_daemon):
        pass

    @dummy_cli.command()
    @click.argument("msg")
    def echo(msg):
        click.echo(f"echo:{msg}")

    @dummy_cli.command()
    def boom():
        raise RuntimeError("kaboom")

    # Happy path with sleep
    res = run_batch(
        dummy_cli,
        steps=[["echo", "one"], ["sleep", "0.01"], ["echo", "two"]],
        serial="FAKE123",
    )
    assert res["ok"] is True
    assert res["steps_passed"] == 3
    assert res["results"][0]["output"] == "echo:one"
    assert res["results"][2]["output"] == "echo:two"

    # Stop on first error
    res_fail = run_batch(
        dummy_cli,
        steps=[["echo", "before"], ["boom"], ["echo", "after"]],
        serial="FAKE123",
        continue_on_error=False,
    )
    assert res_fail["ok"] is False
    assert len(res_fail["results"]) == 2
    assert res_fail["results"][1]["error"] == "kaboom"

    # Continue on error
    res_cont = run_batch(
        dummy_cli,
        steps=[["echo", "before"], ["boom"], ["echo", "after"]],
        serial="FAKE123",
        continue_on_error=True,
    )
    assert res_cont["ok"] is False
    assert res_cont["steps_passed"] == 2
    assert len(res_cont["results"]) == 3


def test_run_batch_rejects_nested_batch():
    @click.group()
    def dummy_cli():
        pass

    res = run_batch(dummy_cli, steps=[["batch", "-c", "sleep 0.01"]], serial="FAKE123")
    assert res["ok"] is False
    assert "Nested 'batch'" in res["results"][0]["error"]


def test_entrypoint_routing_rules(monkeypatch, tmp_path):
    sock = tmp_path / "aap.sock"
    sock.write_text("")
    monkeypatch.setenv("AAP_DAEMON_SOCKET", str(sock))
    monkeypatch.delenv("AAP_NO_DAEMON", raising=False)

    assert _first_command(["-s", "ABC", "--json", "click", "--text", "OK"]) == "click"
    assert _should_use_daemon(["tree", "-i"]) is True
    assert _should_use_daemon(["--no-daemon", "tree", "-i"]) is False
    assert _should_use_daemon(["daemon", "status"]) is False
    assert _should_use_daemon(["--help"]) is False
    assert _should_use_daemon(["-v"]) is False
    assert _should_use_daemon(["batch", "-"]) is False

    monkeypatch.setenv("AAP_NO_DAEMON", "1")
    assert _should_use_daemon(["tree", "-i"]) is False


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets require POSIX")
def test_daemon_unix_socket_roundtrip():
    with tempfile.TemporaryDirectory() as tmpdir:
        sock_path = os.path.join(tmpdir, "test-aap.sock")
        t = threading.Thread(target=serve_daemon, kwargs={"socket_path": sock_path, "idle_timeout": 30}, daemon=True)
        t.start()

        deadline = time.perf_counter() + 5.0
        while not os.path.exists(sock_path) and time.perf_counter() < deadline:
            time.sleep(0.05)
        assert os.path.exists(sock_path)

        st = daemon_status(sock_path)
        assert st["running"] is True
        assert st["pid"] == os.getpid()

        # Execute a real CLI command through the daemon socket (no device required: --version or batch sleep)
        resp = send_daemon_request(
            {"action": "exec", "argv": ["batch", "-c", "sleep 0.01"], "env": {}, "cwd": tmpdir},
            socket_path=sock_path,
        )
        assert resp["ok"] is True
        assert resp["exit_code"] == 0
        assert "Batch OK: 1/1 passed" in resp["stdout"]

        st2 = daemon_status(sock_path)
        assert st2["requests_served"] == 1

        stop_res = stop_daemon(sock_path)
        assert stop_res["stopped"] is True
        t.join(timeout=3.0)
        assert not os.path.exists(sock_path)
