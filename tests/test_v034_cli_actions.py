from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner

from android_autopilot.actions import (
    dump_ui_tree_detailed,
    open_target,
    perform_type,
    press_key,
    scroll_to_element,
)
from android_autopilot.batch import _dict_step_to_argv, parse_batch_steps, run_batch
from android_autopilot.cli import AGENT_CHEAT_SHEET, _parse_xy, cli
from android_autopilot.daemon import _execute_cli_argv
from android_autopilot.device import set_cached_window_size
from android_autopilot.entrypoint import _should_use_daemon, _try_daemon_exec
from android_autopilot.ui_tree import HierarchyTimeoutError


# ---------------------------------------------------------------------------
# Suggestion 1: `aap type --xy X,Y` & `_parse_xy` validation
# ---------------------------------------------------------------------------
def test_parse_xy_valid_and_invalid_formats():
    assert _parse_xy(None) is None
    assert _parse_xy("") is None
    assert _parse_xy("500,800") == (500, 800)
    assert _parse_xy(" 500 , 800 ") == (500, 800)
    assert _parse_xy("[500, 800]") == (500, 800)

    for bad in ("a,b", "500", "500,", ",800", "1,2,3", "[500, abc]"):
        with pytest.raises(click.BadParameter):
            _parse_xy(bad, "--xy")


def test_cli_type_xy_parsing_and_forwarding(monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: ("SER1", MagicMock()))
    monkeypatch.setattr(
        "android_autopilot.cli.perform_type",
        lambda serial, d, **kw: (captured.append(kw) or {"ok": True, "typed_len": len(kw["content"]), "elapsed_ms": 5.0}),
    )

    runner = CliRunner()
    r_ok = runner.invoke(cli, ["type", "hello", "--xy", "[500, 800]"])
    assert r_ok.exit_code == 0
    assert captured[-1]["xy"] == (500, 800)
    assert captured[-1]["restore_ime"] is True

    r_bad = runner.invoke(cli, ["type", "hello", "--xy", "a,b"])
    assert r_bad.exit_code == 2
    assert "integer coordinates" in r_bad.output


def test_perform_type_xy_ascii_fast_path(monkeypatch):
    tapped: list[tuple[int, int]] = []
    adb_cmds: list[list[str]] = []

    monkeypatch.setattr(
        "android_autopilot.actions.perform_click",
        lambda serial, d, **kw: tapped.append(kw["xy"]) or {"ok": True},
    )
    monkeypatch.setattr("android_autopilot.actions._wait_input_focused", lambda d, sel=None, timeout=1.5: True)

    def _fake_adb(args, serial=None, check=True, timeout=30.0):
        adb_cmds.append(list(args))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.actions.run_adb", _fake_adb)

    res = perform_type("SER1", MagicMock(), content="hello world", xy=(420, 960))
    assert res["ok"] is True
    assert res["ascii_fast_path"] is True
    assert res["focus_confirmed"] is True
    assert tapped == [(420, 960)]
    assert ["shell", "input", "text", "hello%sworld"] in adb_cmds


def test_perform_type_xy_never_guesses_first_edittext_when_multiple_exist(monkeypatch):
    """When focusing via raw `--xy` on a custom view that does not report focused=True
    and multiple EditTexts exist, MUST NOT write into d(classNameMatches='.*EditText.*').
    """
    monkeypatch.setattr("android_autopilot.actions.perform_click", lambda serial, d, **kw: {"ok": True})
    monkeypatch.setattr("android_autopilot.actions._wait_input_focused", lambda d, sel=None, timeout=1.5: False)
    monkeypatch.setattr("android_autopilot.actions.record_original_ime", lambda s: "orig/.IME")
    restored: list[str] = []
    monkeypatch.setattr("android_autopilot.actions.restore_original_ime", lambda s: restored.append(s) or "orig/.IME")

    class _MultiEdit:
        exists = True
        count = 2

        def set_text(self, val: str):
            raise AssertionError("Must not call set_text on ambiguous EditText #0 after --xy focus!")

    class _Missing:
        exists = False
        count = 0

    sent: list[str] = []

    class _Dev:
        def __call__(self, **kwargs):
            if kwargs == {"classNameMatches": ".*EditText.*"}:
                return _MultiEdit()
            return _Missing()

        def send_keys(self, content: str, clear: bool = False):
            sent.append(content)

    res = perform_type("SER1", _Dev(), content="自定义输入", xy=(300, 700))
    assert res["ok"] is True
    assert res["a11y_set_text"] is False
    assert sent == ["自定义输入"]
    assert restored == ["SER1"]


def test_perform_type_xy_uses_a11y_when_single_edittext_or_focused(monkeypatch):
    monkeypatch.setattr("android_autopilot.actions.perform_click", lambda serial, d, **kw: {"ok": True})
    monkeypatch.setattr("android_autopilot.actions._wait_input_focused", lambda d, sel=None, timeout=1.5: False)

    class _SingleEdit:
        exists = True
        count = 1

        def __init__(self):
            self.written = ""

        def set_text(self, val: str):
            self.written = val

        @property
        def info(self):
            return {"text": self.written, "focused": False}

    class _Missing:
        exists = False
        count = 0

    single = _SingleEdit()

    class _Dev:
        def __call__(self, **kwargs):
            if kwargs == {"classNameMatches": ".*EditText.*"}:
                return single
            return _Missing()

        def send_keys(self, *args, **kwargs):
            raise AssertionError("Single unambiguous EditText should succeed via a11y set_text!")

    res = perform_type("SER1", _Dev(), content="唯一输入框", xy=(300, 700))
    assert res["a11y_set_text"] is True
    assert single.written == "唯一输入框"


# ---------------------------------------------------------------------------
# Suggestion 2: Default restore_ime=True, --restore-ime/--keep-ime, batch False flags
# ---------------------------------------------------------------------------
def test_perform_type_restore_ime_default_true_and_keep_ime_opt_out(monkeypatch):
    class _Missing:
        exists = False
        count = 0

    class _Dev:
        def __call__(self, **kwargs):
            return _Missing()

        def send_keys(self, content: str, clear: bool = False):
            pass

    restored: list[str] = []
    monkeypatch.setattr("android_autopilot.actions.record_original_ime", lambda s: "sys/.IME")
    monkeypatch.setattr("android_autopilot.actions.restore_original_ime", lambda s: restored.append(s) or "sys/.IME")

    # Default restores IME
    r_default = perform_type("SER1", _Dev(), content="中文默认还原")
    assert r_default["ime_restored"] == "sys/.IME"
    assert restored == ["SER1"]

    # Explicit restore_ime=False (--keep-ime) skips restore
    r_keep = perform_type("SER1", _Dev(), content="连续输入", restore_ime=False)
    assert r_keep["ime_restored"] is None
    assert restored == ["SER1"]


def test_cli_type_restore_and_keep_ime_flags(monkeypatch):
    seen: list[bool] = []
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: ("SER1", MagicMock()))
    monkeypatch.setattr(
        "android_autopilot.cli.perform_type",
        lambda serial, d, **kw: (seen.append(kw["restore_ime"]) or {"ok": True, "typed_len": 2, "elapsed_ms": 1.0}),
    )
    runner = CliRunner()
    assert runner.invoke(cli, ["type", "中文"]).exit_code == 0
    assert runner.invoke(cli, ["type", "中文", "--keep-ime"]).exit_code == 0
    assert runner.invoke(cli, ["type", "中文", "--restore-ime"]).exit_code == 0
    assert seen == [True, False, True]


def test_batch_dict_step_false_flags_and_xy_list():
    assert _dict_step_to_argv({"cmd": "type", "text": "中文", "restore_ime": False}) == [
        "type",
        "中文",
        "--keep-ime",
    ]
    assert _dict_step_to_argv({"cmd": "type", "content": "中文", "restore_ime": False}) == [
        "type",
        "中文",
        "--keep-ime",
    ]
    assert _dict_step_to_argv({"cmd": "type", "content": "中文", "keep_ime": True}) == [
        "type",
        "中文",
        "--keep-ime",
    ]
    assert _dict_step_to_argv({"cmd": "type", "content": "hi", "text": "Search", "restore_ime": False}) == [
        "type",
        "hi",
        "--text",
        "Search",
        "--keep-ime",
    ]
    assert _dict_step_to_argv({"cmd": "type", "content": "hi", "xy": [500, 800]}) == [
        "type",
        "hi",
        "--xy",
        "500,800",
    ]
    assert _dict_step_to_argv({"cmd": "open", "target": "com.example.app", "cold": True}) == [
        "open",
        "com.example.app",
        "--cold",
    ]
    assert _dict_step_to_argv({"cmd": "open", "target": "com.example.app", "restart": True}) == [
        "open",
        "com.example.app",
        "--restart",
    ]
    assert _dict_step_to_argv(
        {"cmd": "scroll-to", "text": "Item", "scale": 0.75, "duration_ms": 300}
    ) == ["scroll-to", "--text", "Item", "--scale", "0.75", "--duration-ms", "300"]
    assert _dict_step_to_argv({"cmd": "tree", "dump_timeout": 3.5}) == ["tree", "--dump-timeout", "3.5"]
    assert _dict_step_to_argv({"cmd": "unlock", "pin_env": "MY_PIN"}) == ["unlock", "--pin-env", "MY_PIN"]


# ---------------------------------------------------------------------------
# Suggestion 3: `aap open --cold` / `--restart`
# ---------------------------------------------------------------------------
def test_open_target_cold_and_restart_for_package_component_and_deeplink(monkeypatch):
    adb_cmds: list[list[str]] = []
    sleeps: list[float] = []

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        adb_cmds.append(list(args))
        return SimpleNamespace(returncode=0, stdout="Starting: Intent\n", stderr="")

    monkeypatch.setattr("android_autopilot.actions.run_adb", _fake_adb)

    dev = MagicMock()

    # Package cold launch
    r_pkg_cold = open_target("SER1", dev, "com.example.app", cold=True, sleep_fn=sleeps.append)
    assert r_pkg_cold["ok"] is True
    assert r_pkg_cold["mode"] == "package"
    assert r_pkg_cold["cold_launch"] is True
    assert r_pkg_cold["restarted"] is False
    assert r_pkg_cold["force_stopped"] == "com.example.app"
    assert ["shell", "am", "force-stop", "com.example.app"] in adb_cmds
    assert sleeps[-1] == pytest.approx(0.3)
    dev.app_start.assert_called_with("com.example.app")

    # Package restart
    r_pkg_restart = open_target("SER1", dev, "com.example.app", restart=True, sleep_fn=sleeps.append)
    assert r_pkg_restart["cold_launch"] is True
    assert r_pkg_restart["restarted"] is True
    assert r_pkg_restart["force_stopped"] == "com.example.app"
    assert sleeps[-1] == pytest.approx(0.8)

    # Component cold launch without u2 (d=None)
    adb_cmds.clear()
    r_comp = open_target("SER1", None, "com.example.app/.MainActivity", cold=True, sleep_fn=sleeps.append)
    assert r_comp["ok"] is True
    assert r_comp["mode"] == "component"
    assert r_comp["cold_launch"] is True
    assert r_comp["force_stopped"] == "com.example.app"
    assert adb_cmds == [
        ["shell", "am", "force-stop", "com.example.app"],
        ["shell", "am", "start", "-n", "com.example.app/.MainActivity"],
    ]

    # Deeplink ignores force-stop with warning
    adb_cmds.clear()
    r_link = open_target("SER1", None, "myapp://video/123", restart=True, sleep_fn=sleeps.append)
    assert r_link["ok"] is True
    assert r_link["mode"] == "deeplink"
    assert r_link["cold_launch"] is False
    assert r_link["warnings"][0]["code"] == "cold_restart_ignored_for_deeplink"
    assert not any("force-stop" in c for c in adb_cmds)


def test_cli_open_cold_restart_formatting_and_u2_skip(monkeypatch):
    u2_calls: list[str] = []
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "SER1")
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: (u2_calls.append("u2") or ("SER1", MagicMock())))

    def _fake_open(serial, d, target, cold=False, restart=False):
        if "://" in target:
            return {
                "ok": True,
                "mode": "deeplink",
                "target": target,
                "cold_launch": False,
                "restarted": False,
                "warnings": [{"code": "cold_restart_ignored_for_deeplink", "message": "Skipped", "hint": "Use pkg"}],
                "elapsed_ms": 12.0,
            }
        mode = "component" if "/" in target else "package"
        return {
            "ok": True,
            "mode": mode,
            "target": target,
            "cold_launch": bool(cold or restart),
            "restarted": bool(restart),
            "force_stopped": target.split("/", 1)[0] if (cold or restart) else None,
            "elapsed_ms": 15.0,
        }

    monkeypatch.setattr("android_autopilot.cli.open_target", _fake_open)
    runner = CliRunner()

    r_comp = runner.invoke(cli, ["open", "com.example.app/.Main", "--cold"])
    assert r_comp.exit_code == 0
    assert "[component, cold]" in r_comp.output
    assert len(u2_calls) == 0  # component skips u2!

    r_link = runner.invoke(cli, ["open", "myapp://open", "--restart"])
    assert r_link.exit_code == 0
    assert "cold_restart_ignored_for_deeplink" in r_link.output
    assert len(u2_calls) == 0  # deeplink skips u2!

    r_pkg = runner.invoke(cli, ["open", "com.example.app", "--restart"])
    assert r_pkg.exit_code == 0
    assert "[package, restart]" in r_pkg.output
    assert len(u2_calls) == 1


# ---------------------------------------------------------------------------
# Suggestion 4: Bounded dump timeout, snap without u2, tree/observe degradation, daemon env
# ---------------------------------------------------------------------------
def test_dump_ui_tree_detailed_propagates_hierarchy_timeout_immediately(monkeypatch):
    calls: list[float | None] = []

    def _boom_bounded(d, compressed=False, timeout=None, **kw):
        calls.append(timeout)
        raise HierarchyTimeoutError(timeout or 6.0)

    monkeypatch.setattr("android_autopilot.actions.dump_hierarchy_bounded", _boom_bounded)
    set_cached_window_size("TMO1", (1080, 2400))

    with pytest.raises(HierarchyTimeoutError):
        dump_ui_tree_detailed("TMO1", MagicMock(), retries=2, dump_timeout=2.5)
    assert calls == [2.5]  # Never retries on timeout!


def test_cli_snap_without_som_skips_connect_u2(monkeypatch):
    u2_called = []
    snap_calls: list[dict] = []

    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "SER1")
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: (u2_called.append(1) or ("SER1", MagicMock())))

    def _fake_capture(serial, d, **kw):
        snap_calls.append({"serial": serial, "d": d, **kw})
        return {
            "ok": True,
            "path": "/tmp/aap-snap.jpg",
            "original_size": [1080, 2400],
            "output_size": [720, 1600],
            "som": kw.get("som", False),
            "elements": [],
            "warnings": [],
            "elapsed_ms": 40.0,
        }

    monkeypatch.setattr("android_autopilot.vision.capture_snapshot", _fake_capture)
    runner = CliRunner()

    r_plain = runner.invoke(cli, ["snap", "--preset", "fast"])
    assert r_plain.exit_code == 0
    assert len(u2_called) == 0
    assert snap_calls[-1]["d"] is None
    assert snap_calls[-1]["som"] is False

    r_som = runner.invoke(cli, ["snap", "--som", "--dump-timeout", "3.5"])
    assert r_som.exit_code == 0
    assert len(u2_called) == 1
    assert snap_calls[-1]["d"] is not None
    assert snap_calls[-1]["som"] is True
    assert snap_calls[-1]["dump_timeout"] == 3.5


def test_cli_tree_timeout_degrades_with_fallback_snapshot(monkeypatch):
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: ("SER1", MagicMock()))
    seen_timeouts: list[float | None] = []

    def _fake_dump(*args, **kwargs):
        seen_timeouts.append(kwargs.get("dump_timeout"))
        raise HierarchyTimeoutError(kwargs.get("dump_timeout") or 6.0)

    monkeypatch.setattr("android_autopilot.cli.dump_ui_tree_detailed", _fake_dump)
    monkeypatch.setattr(
        "android_autopilot.vision.capture_snapshot",
        lambda serial, d, som=False, **kw: {
            "ok": True,
            "path": "/tmp/fallback-video.jpg",
            "original_size": [1080, 2400],
            "output_size": [1080, 2400],
            "som": False,
        },
    )

    runner = CliRunner()

    # Text mode
    r_txt = runner.invoke(cli, ["tree", "--dump-timeout", "2.0"])
    assert r_txt.exit_code == 1
    assert "hierarchy_timeout" in r_txt.output
    assert "Fallback snapshot: /tmp/fallback-video.jpg" in r_txt.output
    assert "--xy X,Y" in r_txt.output
    assert seen_timeouts[-1] == 2.0

    # JSON mode
    r_json = runner.invoke(cli, ["--json", "tree", "--dump-timeout", "1.5"])
    assert r_json.exit_code == 1
    data = json.loads(r_json.output)
    assert data["ok"] is False
    assert data["error_code"] == "hierarchy_timeout"
    assert data["fallback_snapshot"]["path"] == "/tmp/fallback-video.jpg"
    assert data["warnings"][0]["code"] == "hierarchy_timeout"

    # Snapshot failure must not crash degradation path
    monkeypatch.setattr(
        "android_autopilot.vision.capture_snapshot",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("screencap failed")),
    )
    r_no_snap = runner.invoke(cli, ["--json", "tree"])
    assert r_no_snap.exit_code == 1
    assert json.loads(r_no_snap.output)["fallback_snapshot"] is None


def test_cli_observe_forwards_dump_timeout_and_prints_degraded_warning(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: ("SER1", MagicMock()))

    def _fake_observe(serial, d, **kw):
        seen.append(kw)
        return {
            "ok": True,
            "serial": serial,
            "mode": "tree+snap",
            "degraded": True,
            "error_code": "hierarchy_timeout",
            "rechecked": False,
            "count": 0,
            "elements": [],
            "warnings": [{"code": "hierarchy_timeout", "message": "Timed out after 2.0s", "hint": "Use --xy"}],
            "snapshot": {"path": "/tmp/obs-degraded.jpg", "output_size": [720, 1600], "som": False},
            "elapsed_ms": 2050.0,
        }

    monkeypatch.setattr("android_autopilot.vision.observe_screen", _fake_observe)
    runner = CliRunner()
    res = runner.invoke(cli, ["observe", "--dump-timeout", "2.0"])
    assert res.exit_code == 0
    assert seen[-1]["dump_timeout"] == 2.0
    assert "[WARN] hierarchy_timeout:" in res.output
    assert "/tmp/obs-degraded.jpg" in res.output


def test_entrypoint_and_daemon_propagate_dump_timeout_and_invalidate_on_timeout(monkeypatch):
    sent_payloads: list[dict] = []

    class _FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def settimeout(self, t):
            pass

        def connect(self, p):
            pass

        def sendall(self, data: bytes):
            sent_payloads.append(json.loads(data.decode("utf-8")))

        def recv(self, n):
            return b'{"ok": true, "exit_code": 0, "stdout": "", "stderr": ""}\n'

    monkeypatch.setenv("AAP_DUMP_TIMEOUT", "3.2")
    monkeypatch.setattr("socket.socket", lambda *a, **kw: _FakeSock())
    code = _try_daemon_exec(["tree"])
    assert code == 0
    assert sent_payloads[0]["env"]["AAP_DUMP_TIMEOUT"] == "3.2"

    # Daemon invalidates u2 cache on HierarchyTimeoutError & propagates AAP_DUMP_TIMEOUT
    invalidated: list[int] = []
    seen_env: list[str | None] = []

    import android_autopilot.cli as cli_mod
    import android_autopilot.device as dev_mod

    monkeypatch.setattr(dev_mod, "invalidate_u2", lambda *a, **kw: invalidated.append(1))

    def _fake_main(args=None, prog_name=None, standalone_mode=False):
        import os

        seen_env.append(os.environ.get("AAP_DUMP_TIMEOUT"))
        raise HierarchyTimeoutError(2.5)

    monkeypatch.setattr(cli_mod.cli, "main", _fake_main)
    resp = _execute_cli_argv(["tree"], {"AAP_DUMP_TIMEOUT": "2.5"}, None)
    assert resp["ok"] is False
    assert seen_env == ["2.5"]
    assert len(invalidated) == 1


# ---------------------------------------------------------------------------
# Suggestion 5: Compose `scroll-to` settle bug fix, visible signatures, scale/duration, prep fallback
# ---------------------------------------------------------------------------
def test_scroll_to_element_found_during_settle_does_not_misjudge_end_of_list():
    """Regression test for the settle-loop break bug: when element appears during settle
    even if the hierarchy signature matches before, scroll_to_element must return found=True.
    """
    class _SettleAppearDev:
        def __init__(self):
            self.swipes = 0
            self.dumps = 0

        def window_size(self):
            return (1080, 2400)

        def swipe(self, x1, y1, x2, y2, steps=18, duration=None):
            self.swipes += 1

        def dump_hierarchy(self, compressed=False):
            self.dumps += 1
            return '<hierarchy><node package="com.app" text="StaticRow" bounds="[0,200][1080,400]"/></hierarchy>'

        def __call__(self, **kwargs):
            dev = self

            class _Sel:
                @property
                def exists(self):
                    # Dump 1: pre-swipe signature; Dump 2: post-swipe curr_sig right before settle loop.
                    # Element becomes visible ONLY once the settle loop begins (swipes >= 1 and dumps >= 2).
                    return dev.swipes >= 1 and dev.dumps >= 2

                @property
                def info(self):
                    return {"clickable": True, "bounds": {"left": 100, "top": 500, "right": 900, "bottom": 620}}

                def click(self):
                    pass

            return _Sel()

    dev = _SettleAppearDev()
    res = scroll_to_element(dev, text="LazyItem", max_swipes=1, click_found=True, sleep_fn=lambda _: None)
    assert res["ok"] is True
    assert res["found"] is True
    assert res["swipes"] == 1
    assert res["clicked"] is True


def test_scroll_to_element_ignores_systemui_clock_changes_for_end_detection():
    """Status bar clock / network speed changes in com.android.systemui must NOT reset
    the unchanged-swipe counter.
    """
    class _TickingStatusBarDev:
        def __init__(self):
            self.tick = 0
            self.swipes = 0
            self.swipe_args: list[tuple] = []

        def window_size(self):
            return (1080, 2400)

        def swipe(self, x1, y1, x2, y2, steps=None, duration=None):
            self.swipes += 1
            self.swipe_args.append((x1, y1, x2, y2, steps, duration))

        def dump_hierarchy(self, compressed=False):
            self.tick += 1
            row_text = "RowA" if self.swipes == 0 else "RowB"
            return (
                "<hierarchy>"
                f'<node package="com.android.systemui" text="12:{self.tick:02d}" bounds="[0,0][200,80]"/>'
                f'<node package="com.example.app" text="{row_text}" bounds="[40,300][1040,500]"/>'
                "</hierarchy>"
            )

        def __call__(self, **kwargs):
            return SimpleNamespace(exists=False)

    dev = _TickingStatusBarDev()
    with pytest.raises(RuntimeError, match="Reached end of scrollable area"):
        scroll_to_element(dev, text="NeverThere", max_swipes=8, scale=0.75, sleep_fn=lambda _: None)
    # 1st swipe changes RowA->RowB, 2nd & 3rd keep RowB (despite SystemUI ticking!) -> stops at 3 swipes
    assert dev.swipes == 3
    # Verify smooth steps=18 by default and larger scale=0.75 swipe span
    assert dev.swipe_args[0][4] == 18
    assert abs(dev.swipe_args[0][1] - dev.swipe_args[0][3]) >= int(2400 * 0.70)


def test_scroll_to_element_clickable_ancestor_micro_scrolls_when_unusable(monkeypatch):
    tapped: list[tuple[int, int]] = []
    swipes: list[float] = []
    ancestor_calls: list[tuple] = []

    set_cached_window_size("COMP1", (1080, 2400))
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: tapped.append((x, y)))

    orig_perform_swipe = __import__("android_autopilot.actions", fromlist=["perform_swipe"]).perform_swipe

    def _spy_swipe(d, **kw):
        swipes.append(kw.get("scale", 0.65))
        return orig_perform_swipe(d, **kw)

    monkeypatch.setattr("android_autopilot.actions.perform_swipe", _spy_swipe)

    # First ancestor call returns an off-screen/sliver rect (unusable), second returns centered usable rect
    rects = [[-10, 2450, 1080, 2550], [40, 1100, 1040, 1260]]

    def _fake_ancestor(xml, **kw):
        ancestor_calls.append((kw.get("screen_w"), kw.get("screen_h")))
        return rects[min(len(ancestor_calls) - 1, len(rects) - 1)]

    monkeypatch.setattr("android_autopilot.actions.find_clickable_ancestor_bounds", _fake_ancestor)

    class _ComposeDev:
        def dump_hierarchy(self, compressed=False):
            return '<hierarchy><node package="com.app" text="DeepRow" bounds="[40,1100][1040,1260]"/></hierarchy>'

        def swipe(self, *args, **kwargs):
            pass

        def __call__(self, **kwargs):
            if kwargs.get("clickable") is True:
                return SimpleNamespace(exists=False)
            return SimpleNamespace(
                exists=True,
                info={"clickable": False, "bounds": {"left": 40, "top": 2460, "right": 500, "bottom": 2520}},
            )

    res = scroll_to_element(
        _ComposeDev(),
        text="DeepRow",
        click_found=True,
        serial="COMP1",
        sleep_fn=lambda _: None,
    )
    assert res["ok"] is True
    assert res["clicked"] is True
    assert ancestor_calls[0] == (1080, 2400)
    assert 0.25 in swipes  # micro-scroll triggered!
    assert tapped == [(540, 1180)]


def test_cli_scroll_to_scale_validation_and_prep_restore_fallback_text(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: ("SER1", MagicMock()))
    monkeypatch.setattr(
        "android_autopilot.cli.scroll_to_element",
        lambda d, **kw: (seen.append(kw) or {"ok": True, "found": True, "swipes": 2, "clicked": False, "elapsed_ms": 100.0}),
    )

    runner = CliRunner()
    r_ok = runner.invoke(cli, ["scroll-to", "--text", "About", "--scale", "0.75", "--duration-ms", "350"])
    assert r_ok.exit_code == 0
    assert seen[-1]["scale"] == 0.75
    assert seen[-1]["duration_ms"] == 350

    assert runner.invoke(cli, ["scroll-to", "--text", "About", "--scale", "0.05"]).exit_code == 2
    assert runner.invoke(cli, ["scroll-to", "--text", "About", "--scale", "0.99"]).exit_code == 2

    # prep --restore fallback text header
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "SER1")
    monkeypatch.setattr(
        "android_autopilot.setup_device.prepare_device",
        lambda serial, d, restore=False, **kw: {
            "ok": True,
            "mode": "restore",
            "restored_from_snapshot": False,
            "restored_from_fallback": True,
            "fallback_label": "restored_from_fallback(1.0)",
            "checks": {"window_animation_scale": "restored_from_fallback(1.0)"},
            "elapsed_ms": 12.0,
        },
    )
    r_prep = runner.invoke(cli, ["prep", "--restore"])
    assert r_prep.exit_code == 0
    assert "Prep [restore] OK (restored_from_fallback(1.0))" in r_prep.output


# ---------------------------------------------------------------------------
# Suggestion 6: `daemon status --check` & `batch` snapshots + `--stop-on-opaque`
# ---------------------------------------------------------------------------
def test_cli_daemon_status_check_exit_codes(monkeypatch):
    runner = CliRunner()

    monkeypatch.setattr(
        "android_autopilot.daemon.daemon_status",
        lambda: {"ok": True, "running": False, "socket": "/tmp/aap.sock"},
    )
    assert runner.invoke(cli, ["daemon", "status"]).exit_code == 0
    assert runner.invoke(cli, ["daemon", "status", "--check"]).exit_code == 1
    r_json_stopped = runner.invoke(cli, ["--json", "daemon", "status", "--check"])
    assert r_json_stopped.exit_code == 1
    assert json.loads(r_json_stopped.output)["running"] is False

    monkeypatch.setattr(
        "android_autopilot.daemon.daemon_status",
        lambda: {
            "ok": True,
            "running": True,
            "pid": 1234,
            "uptime_sec": 10.0,
            "requests_served": 3,
            "cached_devices": ["SER1"],
            "socket": "/tmp/aap.sock",
        },
    )
    assert runner.invoke(cli, ["daemon", "status", "--check"]).exit_code == 0
    assert runner.invoke(cli, ["--json", "daemon", "status", "--check"]).exit_code == 0


def test_batch_collects_snapshots_and_stop_on_opaque_aborts_remaining_steps(monkeypatch):
    executed: list[str] = []

    @click.group()
    @click.option("-s", "--serial", default=None)
    @click.option("--json", "as_json", is_flag=True)
    @click.option("--timeout-scale", type=float, default=1.0)
    @click.option("--no-daemon", is_flag=True)
    @click.pass_context
    def dummy_cli(ctx, serial, as_json, timeout_scale, no_daemon):
        ctx.obj = {"as_json": as_json}

    @dummy_cli.command()
    @click.pass_context
    def snapstep(ctx):
        executed.append("snapstep")
        if ctx.obj["as_json"]:
            click.echo(json.dumps({"ok": True, "path": "/tmp/s1.jpg"}))
        else:
            click.echo("Saved: /tmp/s1.jpg (720x1600 from 1080x2400, 30 ms)")

    @dummy_cli.command(name="opaque_no_snap")
    @click.pass_context
    def opaque_no_snap(ctx):
        executed.append("opaque_no_snap")
        if ctx.obj["as_json"]:
            click.echo(json.dumps({"ok": True, "warnings": [{"code": "opaque_ui_surface", "message": "Unity"}]}))
        else:
            click.echo("[WARN] opaque_ui_surface: Unity SurfaceView -> Use snap")

    @dummy_cli.command(name="opaque_with_snap")
    @click.pass_context
    def opaque_with_snap(ctx):
        executed.append("opaque_with_snap")
        if ctx.obj["as_json"]:
            click.echo(
                json.dumps(
                    {
                        "ok": True,
                        "warnings": [{"code": "opaque_ui_surface", "message": "Game"}],
                        "snapshot": {"path": "/tmp/obs-opaque.jpg"},
                    }
                )
            )
        else:
            click.echo(
                "[WARN] opaque_ui_surface: Game\n"
                "# Visual fallback attached: /tmp/obs-opaque.jpg (720x1600, som=False)"
            )

    @dummy_cli.command(name="dangerous_click")
    def dangerous_click():
        executed.append("dangerous_click")
        click.echo("Clicked!")

    auto_snaps: list[str] = []
    monkeypatch.setattr(
        "android_autopilot.vision.capture_snapshot",
        lambda serial, d, som=False, **kw: (auto_snaps.append(serial) or {"ok": True, "path": "/tmp/auto-opaque.jpg"}),
    )

    # Case 1: opaque_ui_surface WITHOUT screenshot -> auto-captures and skips dangerous_click
    executed.clear()
    auto_snaps.clear()
    res1 = run_batch(
        dummy_cli,
        steps=[["snapstep"], ["opaque_no_snap"], ["dangerous_click"]],
        serial="SER1",
        step_json=True,
        stop_on_opaque=True,
    )
    assert res1["ok"] is True
    assert res1["stopped_on_opaque"] is True
    assert res1["stopped_reason"] == "opaque_ui_surface"
    assert res1["stopped_at_step"] == 2
    assert res1["skipped_steps"] == 1
    assert res1["opaque_snapshot"] == "/tmp/auto-opaque.jpg"
    assert res1["snapshots"] == ["/tmp/s1.jpg", "/tmp/auto-opaque.jpg"]
    assert executed == ["snapstep", "opaque_no_snap"]
    assert auto_snaps == ["SER1"]

    # Case 2: opaque_ui_surface WITH existing screenshot -> reuses it, zero extra capture_snapshot
    executed.clear()
    auto_snaps.clear()
    res2 = run_batch(
        dummy_cli,
        steps=[["opaque_with_snap"], ["dangerous_click"]],
        serial="SER1",
        step_json=False,
        stop_on_opaque=True,
    )
    assert res2["stopped_on_opaque"] is True
    assert res2["opaque_snapshot"] == "/tmp/obs-opaque.jpg"
    assert res2["snapshots"] == ["/tmp/obs-opaque.jpg"]
    assert res2["skipped_steps"] == 1
    assert executed == ["opaque_with_snap"]
    assert auto_snaps == []


def test_batch_recognizes_tree_hierarchy_timeout_and_cli_prints_snapshots(monkeypatch):
    @click.group()
    @click.option("-s", "--serial", default=None)
    @click.option("--json", "as_json", is_flag=True)
    @click.option("--timeout-scale", type=float, default=1.0)
    @click.option("--no-daemon", is_flag=True)
    def dummy_cli(serial, as_json, timeout_scale, no_daemon):
        pass

    @dummy_cli.command(name="timeout_tree")
    def timeout_tree():
        click.echo(
            json.dumps(
                {
                    "ok": False,
                    "error_code": "hierarchy_timeout",
                    "error": "UI hierarchy dump timed out after 2.0s",
                    "fallback_snapshot": {"path": "/tmp/tree-tmo.jpg"},
                }
            )
        )
        raise SystemExit(1)

    res = run_batch(
        dummy_cli,
        steps=[["timeout_tree"]],
        serial="SER1",
        step_json=True,
        capture_top_app_on_error=False,
    )
    assert res["ok"] is False
    assert res["results"][0]["error_code"] == "hierarchy_timeout"
    assert res["snapshots"] == ["/tmp/tree-tmo.jpg"]

    # CLI batch text output lists snapshots & stop_on_opaque summary
    monkeypatch.setattr(
        "android_autopilot.batch.run_batch",
        lambda *a, **kw: {
            "ok": True,
            "serial": "SER1",
            "steps_total": 2,
            "steps_passed": 1,
            "elapsed_ms": 88.5,
            "snapshots": ["/tmp/s1.jpg"],
            "stopped_on_opaque": True,
            "stopped_reason": "opaque_ui_surface",
            "stopped_at_step": 1,
            "skipped_steps": 1,
            "opaque_snapshot": "/tmp/s1.jpg",
            "results": [{"step": 1, "cmd": ["observe"], "ok": True, "elapsed_ms": 80.0, "output": "ok"}],
        },
    )
    runner = CliRunner()
    r_cli = runner.invoke(cli, ["batch", "-c", "observe; click --index 1", "--stop-on-opaque"])
    assert r_cli.exit_code == 0
    assert "Stopped on opaque_ui_surface at step 1" in r_cli.output
    assert "/tmp/s1.jpg" in r_cli.output
    assert "88.5 ms" in r_cli.output


# ---------------------------------------------------------------------------
# Suggestion 7: `aap unlock [--pin-env]`, entrypoint exclusion, cheat sheet < 20 lines, key unlock preserved
# ---------------------------------------------------------------------------
def test_entrypoint_excludes_unlock_from_daemon(monkeypatch, tmp_path):
    sock = tmp_path / "aap.sock"
    sock.write_text("")
    monkeypatch.setenv("AAP_DAEMON_SOCKET", str(sock))
    monkeypatch.delenv("AAP_NO_DAEMON", raising=False)

    assert _should_use_daemon(["unlock"]) is False
    assert _should_use_daemon(["unlock", "--pin-env", "TEST_PIN"]) is False
    assert _should_use_daemon(["-s", "SER1", "--json", "unlock", "--pin-env", "TEST_PIN"]) is False
    assert _should_use_daemon(["tree"]) is True


def test_cli_unlock_command_and_no_secret_leakage(monkeypatch):
    monkeypatch.setenv("TEST_UNLOCK_PIN_SECRET", "987654")
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "SER1")

    seen_calls: list[tuple[str, str | None]] = []

    def _fake_unlock(serial, pin_env=None):
        seen_calls.append((serial, pin_env))
        if pin_env == "MISSING_ENV":
            return {
                "ok": False,
                "unlocked": False,
                "reason": "pin_env_missing",
                "message": "Environment variable 'MISSING_ENV' is not set or empty.",
            }
        return {
            "ok": True,
            "unlocked": True,
            "already_unlocked": False,
            "method": "pin_env",
            "message": "Unlocked via pin_env.",
        }

    monkeypatch.setattr("android_autopilot.setup_device.unlock_device", _fake_unlock)
    runner = CliRunner()

    r_ok = runner.invoke(cli, ["unlock", "--pin-env", "TEST_UNLOCK_PIN_SECRET"])
    assert r_ok.exit_code == 0
    assert "Unlock OK" in r_ok.output
    assert "987654" not in r_ok.output

    r_json = runner.invoke(cli, ["--json", "unlock", "--pin-env", "TEST_UNLOCK_PIN_SECRET"])
    assert r_json.exit_code == 0
    assert json.loads(r_json.output)["ok"] is True
    assert "987654" not in r_json.output

    r_fail = runner.invoke(cli, ["unlock", "--pin-env", "MISSING_ENV"])
    assert r_fail.exit_code == 1
    assert "Unlock FAILED (pin_env_missing)" in r_fail.output
    assert "987654" not in r_fail.output

    assert seen_calls == [
        ("SER1", "TEST_UNLOCK_PIN_SECRET"),
        ("SER1", "TEST_UNLOCK_PIN_SECRET"),
        ("SER1", "MISSING_ENV"),
    ]


def test_agent_cheat_sheet_under_20_lines_and_preserves_key_unlock(monkeypatch):
    lines = [ln for ln in AGENT_CHEAT_SHEET.splitlines() if ln.strip()]
    assert len(lines) < 20
    for token in ("--xy", "--keep-ime", "--cold", "--dump-timeout", "--stop-on-opaque", "unlock", "AAP_DUMP_TIMEOUT"):
        assert token in AGENT_CHEAT_SHEET

    # Verify uncommitted `aap key unlock` / `wakeup` behavior is preserved intact
    monkeypatch.setattr(
        "android_autopilot.setup_device.dismiss_non_secure_keyguard",
        lambda serial, send_wakeup=True: {"ok": True, "dismissed": True, "method": "swipe_up"},
    )
    res_unlock = press_key("SER1", None, "unlock")
    assert res_unlock["ok"] is True
    assert res_unlock["key"] == "unlock"


# ---------------------------------------------------------------------------
# QA Regression Tests: ISSUE-H1, ISSUE-M1, ISSUE-M3, M5, M6, M7, M9
# ---------------------------------------------------------------------------
def test_qa_h1_real_cli_tree_and_observe_timeout_invalidate_u2_cache(monkeypatch):
    """ISSUE-H1: Real `cli.main(["tree", ...])` and `cli.main(["observe", ...])` timeout paths
    must invalidate cached u2 connection even though CLI/vision catch HierarchyTimeoutError.
    """
    invalidated: list[str | None] = []
    monkeypatch.setattr("android_autopilot.actions.invalidate_u2", lambda s=None: invalidated.append(s))
    monkeypatch.setattr("android_autopilot.actions.get_cached_window_size", lambda s, d=None: (1080, 2400))

    def _timeout_dump(d, compressed=False, timeout=None, **kw):
        raise HierarchyTimeoutError(timeout or 6.0)

    monkeypatch.setattr("android_autopilot.actions.dump_hierarchy_bounded", _timeout_dump)
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: ("SER_H1", MagicMock(serial="SER_H1")))
    monkeypatch.setattr(
        "android_autopilot.vision.capture_snapshot",
        lambda serial, d=None, **kw: {
            "ok": True,
            "path": "/tmp/h1-fallback.jpg",
            "original_size": [1080, 2400],
            "output_size": [720, 1600],
            "som": False,
            "capture_backend": "adb_screencap",
            "warnings": [],
        },
    )

    # 1. Real cli.main(["tree", ...]) catches HierarchyTimeoutError and exits(1)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(args=["--no-daemon", "--json", "tree", "--dump-timeout", "1.0"], prog_name="aap", standalone_mode=False)
    assert exc_info.value.code == 1
    assert invalidated == ["SER_H1"]

    # 2. Real cli.main(["observe", ...]) catches HierarchyTimeoutError inside observe_screen and returns degraded dict
    invalidated.clear()
    cli.main(args=["--no-daemon", "--json", "observe", "--dump-timeout", "1.0"], prog_name="aap", standalone_mode=False)
    assert invalidated == ["SER_H1"]


def test_qa_m1_tree_settle_propagates_hierarchy_timeout_without_double_wait(monkeypatch):
    """ISSUE-M1: `dump_ui_tree_detailed(..., settle_ms=250)` must propagate HierarchyTimeoutError
    from `_wait_hierarchy_settled` immediately on the first timeout instead of waiting 2x.
    """
    calls: list[float | None] = []
    invalidated: list[str | None] = []

    monkeypatch.setattr("android_autopilot.actions.invalidate_u2", lambda s=None: invalidated.append(s))
    monkeypatch.setattr("android_autopilot.actions.get_cached_window_size", lambda s, d=None: (1080, 2400))

    def _timeout_dump(d, compressed=False, timeout=None, **kw):
        calls.append(timeout)
        raise HierarchyTimeoutError(timeout or 6.0)

    monkeypatch.setattr("android_autopilot.actions.dump_hierarchy_bounded", _timeout_dump)

    with pytest.raises(HierarchyTimeoutError):
        dump_ui_tree_detailed("SER_M1", MagicMock(), settle_ms=250, dump_timeout=1.5)

    assert calls == [1.5]  # Fails fast on the first dump; never double-waits!
    assert invalidated == ["SER_M1"]


def test_qa_m3_wait_input_focused_bounded_and_type_xy_ascii_degrades_without_u2(monkeypatch):
    """ISSUE-M3:
    1) `_wait_input_focused` must return False within bounded timeout when u2 RPC hangs.
    2) `aap type "hello" --xy 500,800` must degrade to ADB tap + input text when `connect_u2` fails.
    """
    import time

    from android_autopilot.actions import _wait_input_focused

    class _HungDev:
        def __call__(self, **kwargs):
            class _HungSel:
                @property
                def exists(self):
                    time.sleep(5.0)
                    return False

            return _HungSel()

    t0 = time.perf_counter()
    focused = _wait_input_focused(_HungDev(), sel=None, timeout=0.15)
    elapsed = time.perf_counter() - t0
    assert focused is False
    assert elapsed < 1.0  # Bounded; never stalls 5s/300s!

    # CLI `aap type "hello" --xy 500,800` degrades when connect_u2 fails
    adb_cmds: list[list[str]] = []
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: (_ for _ in ()).throw(RuntimeError("u2 hung")))
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "SER_M3")
    monkeypatch.setattr("android_autopilot.actions.time.sleep", lambda _: None)
    monkeypatch.setattr(
        "android_autopilot.actions.run_adb",
        lambda args, serial=None, check=False, timeout=30.0: (
            adb_cmds.append(list(args)) or SimpleNamespace(returncode=0, stdout="", stderr="")
        ),
    )

    runner = CliRunner()
    res = runner.invoke(cli, ["--json", "type", "hello world", "--xy", "500,800"])
    assert res.exit_code == 0
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["ascii_fast_path"] is True
    assert payload["focus_confirmed"] is False
    assert ["shell", "input", "tap", "500", "800"] in adb_cmds
    assert ["shell", "input", "text", "hello%sworld"] in adb_cmds


def test_qa_m5_scroll_to_clicks_via_d_click_when_serial_is_none(monkeypatch):
    """M5: When serial is None and clickable ancestor bounds matched (found_sel is None),
    scroll_to_element must call d.click(cx, cy) instead of silently skipping click.
    """
    clicked_xy: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "android_autopilot.actions.find_clickable_ancestor_bounds",
        lambda xml, **kw: [100, 400, 500, 600],
    )

    class _DevNoSerial:
        def window_size(self):
            return (1080, 2400)

        def dump_hierarchy(self, compressed=False):
            return '<hierarchy><node text="Row" bounds="[100,400][500,600]"/></hierarchy>'

        def click(self, x: int, y: int):
            clicked_xy.append((x, y))

        def __call__(self, **kwargs):
            if kwargs.get("clickable") is True:
                return SimpleNamespace(exists=False)
            return SimpleNamespace(
                exists=True,
                info={"clickable": False, "bounds": {"left": 100, "top": 400, "right": 500, "bottom": 600}},
            )

    res = scroll_to_element(_DevNoSerial(), text="Row", click_found=True, serial=None, sleep_fn=lambda _: None)
    assert res["ok"] is True
    assert res["clicked"] is True
    assert clicked_xy == [(300, 500)]


def test_qa_m6_m7_m9_opaque_text_tightening_snap_env_forwarding_and_batch_unlock_bypass(monkeypatch, tmp_path):
    """M6, M7, M9 regressions."""
    from android_autopilot.batch import _has_opaque_surface

    # M6: Plain business text mentioning opaque_ui_surface does NOT trigger stop-on-opaque
    assert _has_opaque_surface({"output": 'text="debug note about opaque_ui_surface"'}) is False
    assert _has_opaque_surface({"output": "[WARN] opaque_ui_surface: Unity SurfaceView"}) is True
    assert _has_opaque_surface({"data": {"warnings": [{"code": "opaque_ui_surface"}]}}) is True

    # M7: Tree fallback snapshot & batch --stop-on-opaque forward AAP_SNAP_PRESET=fast
    monkeypatch.setenv("AAP_SNAP_PRESET", "fast")
    monkeypatch.delenv("AAP_SNAP_MAX_WIDTH", raising=False)
    monkeypatch.delenv("AAP_SNAP_QUALITY", raising=False)

    snap_kwargs: list[dict] = []
    monkeypatch.setattr(
        "android_autopilot.vision.capture_snapshot",
        lambda serial, d=None, **kw: (
            snap_kwargs.append(kw)
            or {"ok": True, "path": "/tmp/fast-fb.jpg", "original_size": [1080, 2400], "output_size": [720, 1600], "som": False}
        ),
    )
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: ("SER_M7", MagicMock()))
    monkeypatch.setattr(
        "android_autopilot.cli.dump_ui_tree_detailed",
        lambda *a, **kw: (_ for _ in ()).throw(HierarchyTimeoutError(2.0)),
    )
    runner = CliRunner()
    r_tree = runner.invoke(cli, ["tree"])
    assert r_tree.exit_code == 1
    assert snap_kwargs[-1]["max_width"] == 720
    assert snap_kwargs[-1]["quality"] == 70

    # Batch --stop-on-opaque auto-snapshot also forwards AAP_SNAP_PRESET=fast
    @click.group()
    @click.option("-s", "--serial", default=None)
    @click.option("--json", "as_json", is_flag=True)
    @click.option("--timeout-scale", type=float, default=1.0)
    @click.option("--no-daemon", is_flag=True)
    def dummy_cli(serial, as_json, timeout_scale, no_daemon):
        pass

    @dummy_cli.command()
    def opaquestep():
        click.echo("[WARN] opaque_ui_surface: Game canvas")

    snap_kwargs.clear()
    res_b = run_batch(dummy_cli, steps=[["opaquestep"]], serial="SER_M7", stop_on_opaque=True)
    assert res_b["stopped_on_opaque"] is True
    assert snap_kwargs[-1]["max_width"] == 720
    assert snap_kwargs[-1]["quality"] == 70

    # M9: Batch containing `unlock` / `--pin-env` bypasses daemon
    sock = tmp_path / "aap.sock"
    sock.write_text("")
    monkeypatch.setenv("AAP_DAEMON_SOCKET", str(sock))
    monkeypatch.delenv("AAP_NO_DAEMON", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    assert _should_use_daemon(["batch", "-c", "open com.app; unlock --pin-env MY_PIN"]) is False
    assert _should_use_daemon(["batch", "-c", '[{"cmd": "unlock", "pin_env": "MY_PIN"}]']) is False
    assert _should_use_daemon(["batch", "-c", "open com.app; tree"]) is True

