from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time

import click
import pytest
from click.testing import CliRunner
from PIL import Image

from android_autopilot.actions import (
    _wait_hierarchy_settled,
    dump_ui_tree_detailed,
    wait_for_condition,
)
from android_autopilot.batch import run_batch
from android_autopilot.cli import AGENT_CHEAT_SHEET, _resolve_snap_options, cli
from android_autopilot.daemon import send_daemon_request, serve_daemon, stop_daemon
from android_autopilot.device import set_cached_window_size
from android_autopilot.diagnostics import detect_partial_opaque_ui
from android_autopilot.entrypoint import _should_use_daemon
from android_autopilot.inspect import get_logcat
from android_autopilot.setup_device import prepare_device
from android_autopilot.ui_tree import compute_tree_quality, parse_hierarchy_with_meta
from android_autopilot.vision import observe_screen


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.now += dt


# ---------------------------------------------------------------------------
# P0-1: `state` and `notifs` honor `--json` & compact text defaults
# ---------------------------------------------------------------------------
def test_p0_1_get_logcat_zero_lines_returns_empty_without_adb(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("run_adb should not be called when lines <= 0")

    monkeypatch.setattr("android_autopilot.inspect.run_adb", _boom)
    assert get_logcat("DEV1", lines=0) == []
    assert get_logcat("DEV1", lines=-5) == []


def test_p0_1_state_text_mode_is_compact_and_skips_logcat_by_default(monkeypatch):
    seen_calls: list[dict] = []

    def _fake_inspect(serial, d, package=None, include_notifications=True, log_lines=15):
        seen_calls.append({"include_notifications": include_notifications, "log_lines": log_lines})
        res = {
            "ok": True,
            "serial": serial,
            "model": "Pixel 9",
            "android_version": "16",
            "sdk": "36",
            "wakefulness": "Awake",
            "screen_size": [1080, 2400],
            "orientation": "portrait",
            "top_app": {"package": "com.example.app", "activity": "com.example.app.MainActivity"},
            "recent_errors": ["01-01 10:00:00.000 E/App: Boom"] if log_lines > 0 else [],
            "elapsed_ms": 42.5,
        }
        if include_notifications:
            res["notifications"] = [{"package": "com.example.app", "title": "Hi"}]
        return res

    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "DEV1")
    monkeypatch.setattr("android_autopilot.cli.inspect_device_state", _fake_inspect)

    runner = CliRunner()

    # 1. Default text mode: compact 3-line summary, log_lines=0
    r_text = runner.invoke(cli, ["state", "--no-notifs"])
    assert r_text.exit_code == 0
    lines = r_text.output.strip().splitlines()
    assert len(lines) == 3
    assert not r_text.output.strip().startswith("{")
    assert "Pixel 9" in lines[0]
    assert "com.example.app/.MainActivity" in lines[1]
    assert "Notifs: skipped" in lines[2]
    assert seen_calls[-1] == {"include_notifications": False, "log_lines": 0}

    # 2. Explicit --log-lines N in text mode prints errors
    r_err = runner.invoke(cli, ["state", "--no-notifs", "--log-lines", "5"])
    assert r_err.exit_code == 0
    assert "E/App: Boom" in r_err.output
    assert seen_calls[-1] == {"include_notifications": False, "log_lines": 5}

    # 3. --json mode preserves full JSON and default log_lines=15
    r_json = runner.invoke(cli, ["--json", "state"])
    assert r_json.exit_code == 0
    parsed = json.loads(r_json.output)
    assert parsed["top_app"]["package"] == "com.example.app"
    assert len(parsed["recent_errors"]) == 1
    assert seen_calls[-1] == {"include_notifications": True, "log_lines": 15}


def test_p0_1_notifs_honors_json_flag_with_compact_text(monkeypatch):
    sample = [
        {
            "package": "com.example.live",
            "flags": "0x2",
            "title": "Delivery",
            "text": "Arriving in 2 min",
            "sub_text": None,
            "short_critical_text": "2 min",
            "promoted_requested": True,
        }
    ]
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "DEV1")
    monkeypatch.setattr("android_autopilot.cli.get_notifications", lambda serial, package=None: sample)

    runner = CliRunner()
    r_text = runner.invoke(cli, ["notifs"])
    assert r_text.exit_code == 0
    assert not r_text.output.strip().startswith("{")
    assert "# 1 active notification(s)" in r_text.output
    assert 'short="2 min"' in r_text.output
    assert "promoted" in r_text.output

    r_json = runner.invoke(cli, ["--json", "notifs"])
    assert r_json.exit_code == 0
    data = json.loads(r_json.output)
    assert data["count"] == 1
    assert data["notifications"][0]["short_critical_text"] == "2 min"

    monkeypatch.setattr("android_autopilot.cli.get_notifications", lambda serial, package=None: [])
    r_empty = runner.invoke(cli, ["notifs", "--pkg", "com.none"])
    assert r_empty.exit_code == 0
    assert "No active notifications for com.none." in r_empty.output


# ---------------------------------------------------------------------------
# P0-2: `prep` snapshots original settings & `prep --restore` restores them
# ---------------------------------------------------------------------------
def test_p0_2_prep_records_and_restores_original_device_settings(monkeypatch, tmp_path):
    monkeypatch.setattr("android_autopilot.setup_device._prep_state_file", lambda s: tmp_path / f"{s}-prep.json")
    monkeypatch.setattr("android_autopilot.setup_device.restore_original_ime", lambda s: None)

    device_settings = {
        "window_animation_scale": "0.5",
        "transition_animation_scale": "0.5",
        "animator_duration_scale": "1.5",
        "stay_on_while_plugged_in": "7",
    }
    adb_history: list[list[str]] = []

    def _fake_adb(args, serial=None, check=True, timeout=30.0):
        adb_history.append(list(args))
        if args[:4] == ["shell", "settings", "get", "global"]:
            key = args[4]
            return type("R", (), {"returncode": 0, "stdout": f"{device_settings[key]}\n", "stderr": ""})()
        if args[:4] == ["shell", "settings", "put", "global"]:
            device_settings[args[4]] = args[5]
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if args[:4] == ["shell", "svc", "power", "stayon"]:
            stay_map = {"true": "15", "usb": "2", "false": "0"}
            device_settings["stay_on_while_plugged_in"] = stay_map.get(args[4], "0")
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)

    # First prep records true original values (0.5 / 0.5 / 1.5 / 7)
    r1 = prepare_device("DEV1", None, disable_animations=True, stay_awake=True, restore=False)
    assert r1["ok"] is True
    assert device_settings["window_animation_scale"] == "0"
    assert device_settings["stay_on_while_plugged_in"] == "15"
    assert ["shell", "svc", "power", "stayon", "true"] in adb_history

    # Second prep MUST NOT overwrite snapshot with 0 / 2
    r2 = prepare_device("DEV1", None, disable_animations=True, stay_awake=True, restore=False)
    assert r2["ok"] is True
    assert r2["snapshot"]["animator_duration_scale"] == "1.5"
    assert r2["snapshot"]["stay_on_while_plugged_in"] == "7"

    # Restore recovers exact original settings and removes snapshot file
    r_rest = prepare_device("DEV1", None, restore=True)
    assert r_rest["ok"] is True
    assert r_rest["restored_from_snapshot"] is True
    assert device_settings == {
        "window_animation_scale": "0.5",
        "transition_animation_scale": "0.5",
        "animator_duration_scale": "1.5",
        "stay_on_while_plugged_in": "7",
    }
    assert not (tmp_path / "DEV1-prep.json").exists()


def test_p0_2_prep_restore_fallback_without_snapshot_and_partial_merge(monkeypatch, tmp_path):
    monkeypatch.setattr("android_autopilot.setup_device._prep_state_file", lambda s: tmp_path / f"{s}-prep.json")
    monkeypatch.setattr("android_autopilot.setup_device.restore_original_ime", lambda s: None)

    device_settings = {
        "window_animation_scale": "1.0",
        "transition_animation_scale": "1.0",
        "animator_duration_scale": "0.75",
        "stay_on_while_plugged_in": "3",
    }
    commands: list[list[str]] = []

    def _fake_adb(args, serial=None, check=True, timeout=30.0):
        commands.append(list(args))
        if args[:4] == ["shell", "settings", "get", "global"]:
            return type("R", (), {"returncode": 0, "stdout": f"{device_settings[args[4]]}\n", "stderr": ""})()
        if args[:4] == ["shell", "settings", "put", "global"]:
            device_settings[args[4]] = args[5]
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if args[:4] == ["shell", "svc", "power", "stayon"]:
            stay_map = {"true": "15", "usb": "2", "false": "0"}
            device_settings["stay_on_while_plugged_in"] = stay_map.get(args[4], "0")
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)

    # Restore with no snapshot falls back to 1.0 & stayon false
    r_fallback = prepare_device("NOSNAP", None, restore=True)
    assert r_fallback["ok"] is True
    assert r_fallback["restored_from_snapshot"] is False
    assert ["shell", "svc", "power", "stayon", "false"] in commands

    # Partial prep (stay_awake only), then full prep merges animation scales without overwriting stay_on
    device_settings["stay_on_while_plugged_in"] = "3"
    device_settings["animator_duration_scale"] = "0.75"
    prepare_device("PARTIAL", None, disable_animations=False, stay_awake=True, restore=False)
    prepare_device("PARTIAL", None, disable_animations=True, stay_awake=True, restore=False)
    r_part = prepare_device("PARTIAL", None, restore=True)
    assert r_part["restored_from_snapshot"] is True
    assert device_settings["stay_on_while_plugged_in"] == "3"
    assert device_settings["animator_duration_scale"] == "0.75"


# ---------------------------------------------------------------------------
# P1-3: `wait --settle` / `--settle-ms` and `tree` mid-transition handling
# ---------------------------------------------------------------------------
def test_p1_3_wait_hierarchy_settled_waits_for_animation_then_returns():
    clock = _FakeClock()

    class _AnimatingDev:
        def __init__(self, frames: list[str]) -> None:
            self.frames = frames
            self.idx = 0

        def dump_hierarchy(self, compressed: bool = False) -> str:
            val = self.frames[min(self.idx, len(self.frames) - 1)]
            self.idx += 1
            return val

    # 3 distinct frames (sliding animation), then stable
    dev = _AnimatingDev(["<f1/>", "<f2/>", "<f3/>", "<f3/>", "<f3/>"])
    settled, elapsed = _wait_hierarchy_settled(dev, settle_ms=200, sleep_fn=clock.sleep, clock_fn=clock)
    assert settled is True
    assert elapsed >= 400.0
    assert dev.idx == 5

    # Perpetually changing screen exits cleanly at max_wait cap
    clock2 = _FakeClock()
    counter = {"n": 0}

    class _LiveTimerDev:
        def dump_hierarchy(self, compressed: bool = False) -> str:
            counter["n"] += 1
            return f"<timer t='{counter['n']}'/>"

    settled2, elapsed2 = _wait_hierarchy_settled(
        _LiveTimerDev(), settle_ms=200, max_wait=0.5, sleep_fn=clock2.sleep, clock_fn=clock2
    )
    assert settled2 is False
    assert elapsed2 >= 500.0


def test_p1_3_wait_for_condition_with_settle_and_cli_u2_routing(monkeypatch):
    clock = _FakeClock()

    class _StableDev:
        def dump_hierarchy(self, compressed: bool = False) -> str:
            return "<hierarchy><node text='Ready'/></hierarchy>"

    monkeypatch.setattr(
        "android_autopilot.actions.get_top_activity",
        lambda s: {"package": "com.example.app", "activity": "com.example.app.TargetActivity"},
    )
    res = wait_for_condition(
        "DEV1",
        _StableDev(),
        activity="TargetActivity",
        settle=True,
        sleep_fn=clock.sleep,
        clock_fn=clock,
    )
    assert res["ok"] is True
    assert res["settled"] is True
    assert res["settle_ms"] == 250

    # CLI connects u2 when --settle is passed with --activity, but skips u2 without --settle
    u2_connects: list[str] = []
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "DEV1")
    monkeypatch.setattr(
        "android_autopilot.cli.connect_u2",
        lambda s: (u2_connects.append("u2") or ("DEV1", _StableDev())),
    )
    monkeypatch.setattr(
        "android_autopilot.cli.wait_for_condition",
        lambda *args, **kwargs: {"ok": True, "elapsed_ms": 120.0, **({"settled": True} if kwargs.get("settle") else {})},
    )

    runner = CliRunner()
    r_plain = runner.invoke(cli, ["wait", "--activity", "Target"])
    assert r_plain.exit_code == 0
    assert len(u2_connects) == 0

    r_settle = runner.invoke(cli, ["wait", "--activity", "Target", "--settle"])
    assert r_settle.exit_code == 0
    assert "(settled)" in r_settle.output
    assert len(u2_connects) == 1


def test_p1_3_tree_retries_when_only_systemui_visible_and_warns_if_still_transitioning(monkeypatch):
    monkeypatch.setattr("android_autopilot.actions.time.sleep", lambda _: None)
    monkeypatch.setattr("android_autopilot.actions.save_tree_cache", lambda *_: None)
    set_cached_window_size("TRANS1", (1080, 2400))

    # Mid-transition XML: 6 SystemUI status bar nodes on-screen + 6 offscreen app nodes sliding in
    sysui_nodes = "".join(
        f'<node package="com.android.systemui" text="sys{i}" clickable="false" enabled="true" bounds="[{i*100},0][{(i+1)*100},60]" />'
        for i in range(6)
    )
    offscreen_nodes = "".join(
        f'<node package="com.example.app" text="Item{i}" clickable="true" enabled="true" bounds="[1200,{200+i*120}][2200,{300+i*120}]" />'
        for i in range(6)
    )
    mid_xml = f"<hierarchy>{sysui_nodes}{offscreen_nodes}</hierarchy>"
    settled_xml = (
        f"<hierarchy>{sysui_nodes}"
        + "".join(
            f'<node package="com.example.app" text="Item{i}" clickable="true" enabled="true" bounds="[40,{200+i*120}][1040,{300+i*120}]" />'
            for i in range(6)
        )
        + "</hierarchy>"
    )

    class _SeqDev:
        def __init__(self, xmls: list[str]) -> None:
            self.xmls = xmls
            self.calls = 0

        def dump_hierarchy(self, compressed: bool = False) -> str:
            val = self.xmls[min(self.calls, len(self.xmls) - 1)]
            self.calls += 1
            return val

    # Recovers on 2nd retry -> full app tree, 0 transition_in_progress warnings
    dev_ok = _SeqDev([mid_xml, mid_xml, settled_xml])
    res_ok = dump_ui_tree_detailed("TRANS1", dev_ok)
    assert dev_ok.calls == 3
    assert res_ok["meta"]["app_elements_count"] == 6
    assert res_ok["meta"]["transition_in_progress"] is False
    assert all(w["code"] != "transition_in_progress" for w in res_ok["warnings"])

    # Still mid-transition after retries -> surfaces `transition_in_progress` warning
    dev_stuck = _SeqDev([mid_xml])
    res_stuck = dump_ui_tree_detailed("TRANS1", dev_stuck)
    assert dev_stuck.calls == 4  # initial + 3 retries
    assert res_stuck["meta"]["transition_in_progress"] is True
    assert any(w["code"] == "transition_in_progress" for w in res_stuck["warnings"])


# ---------------------------------------------------------------------------
# P1-4: `observe` delayed recheck & text-rich icon exemption for partial_opaque_ui
# ---------------------------------------------------------------------------
def test_p1_4_observe_rechecks_loading_webview_before_snapping(monkeypatch, tmp_path):
    monkeypatch.setattr("android_autopilot.actions.save_tree_cache", lambda *_: None)
    set_cached_window_size("WV1", (1080, 2400))

    blank_wv_xml = """<hierarchy>
      <node class="android.webkit.WebView" package="com.example.app" bounds="[0,100][1080,2300]" enabled="true" />
    </hierarchy>"""
    loaded_wv_xml = """<hierarchy>
      <node class="android.webkit.WebView" package="com.example.app" bounds="[0,100][1080,2300]" enabled="true">
        <node class="android.view.View" package="com.example.app" text="Order Details" bounds="[40,140][900,240]" enabled="true" />
        <node class="android.widget.Button" package="com.example.app" text="Confirm" clickable="true" bounds="[40,300][500,420]" enabled="true" />
      </node>
    </hierarchy>"""

    class _LoadingDev:
        def __init__(self) -> None:
            self.dumps = 0
            self.shots = 0

        def dump_hierarchy(self, compressed: bool = False) -> str:
            self.dumps += 1
            return blank_wv_xml if self.dumps == 1 else loaded_wv_xml

        def screenshot(self):
            self.shots += 1
            return Image.new("RGB", (1080, 2400), (255, 255, 255))

    sleeps: list[float] = []
    dev = _LoadingDev()
    res = observe_screen(
        "WV1",
        dev,
        output_path=str(tmp_path / "out.jpg"),
        recheck_delay_ms=400,
        sleep_fn=sleeps.append,
    )
    assert res["rechecked"] is True
    assert res["mode"] == "tree"
    assert res["snapshot"] is None
    assert dev.dumps == 2
    assert dev.shots == 0
    assert sleeps == [0.4]


def test_p1_4_text_rich_webview_with_small_unlabeled_icons_avoids_forced_snap(monkeypatch, tmp_path):
    monkeypatch.setattr("android_autopilot.actions.save_tree_cache", lambda *_: None)
    set_cached_window_size("WV2", (1080, 2400))

    # Rendered WebView: 8 readable semantic text nodes + 3 small unlabeled top/bottom icon buttons + 1 labeled CTA
    texts = "".join(
        f'<node class="android.view.View" package="com.example.app" text="Paragraph line {i}" clickable="false" enabled="true" bounds="[40,{300+i*120}][1000,{380+i*120}]" />'
        for i in range(8)
    )
    xml = f"""<hierarchy>
      <node class="android.webkit.WebView" package="com.example.app" bounds="[0,0][1080,2400]" enabled="true">
        <node class="android.widget.ImageView" package="com.example.app" clickable="true" enabled="true" bounds="[20,80][120,180]" />
        <node class="android.widget.ImageView" package="com.example.app" clickable="true" enabled="true" bounds="[820,80][920,180]" />
        <node class="android.widget.ImageView" package="com.example.app" clickable="true" enabled="true" bounds="[940,80][1040,180]" />
        <node class="android.widget.Button" package="com.example.app" text="Submit" clickable="true" enabled="true" bounds="[100,2000][980,2120]" />
        {texts}
      </node>
    </hierarchy>"""

    elems, _ = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(1080, 2400))
    quality = compute_tree_quality(xml, elems, screen_size=(1080, 2400))
    assert quality["clickable_count"] == 4
    assert quality["anonymous_clickable_count"] == 3
    assert quality["small_anonymous_clickable_count"] == 3
    assert quality["labeled_text_count"] >= 8

    warn = detect_partial_opaque_ui(quality)
    assert warn is not None
    assert warn["code"] == "unlabeled_icons_only"

    class _Dev:
        def __init__(self) -> None:
            self.shots = 0

        def dump_hierarchy(self, compressed: bool = False) -> str:
            return xml

        def screenshot(self):
            self.shots += 1
            return Image.new("RGB", (1080, 2400), (240, 240, 240))

    dev = _Dev()
    obs = observe_screen("WV2", dev, output_path=str(tmp_path / "wv2.jpg"), sleep_fn=lambda _: None)
    assert obs["mode"] == "tree"
    assert obs["snapshot"] is None
    assert dev.shots == 0


def test_p1_4_large_anonymous_cards_still_trigger_partial_opaque():
    # Even with surrounding header texts, large anonymous feed cards MUST still trigger partial_opaque_ui
    headers = "".join(
        f'<node class="android.widget.TextView" package="com.shop" text="Tab {i}" bounds="[{i*150},60][{(i+1)*150},120]" enabled="true" />'
        for i in range(7)
    )
    cards = "".join(
        f'<node class="android.view.View" package="com.shop" clickable="true" enabled="true" bounds="[20,{200+i*420}][1060,{580+i*420}]" />'
        for i in range(4)
    )
    xml = f"<hierarchy>{headers}{cards}</hierarchy>"
    elems, _ = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(1080, 2400))
    quality = compute_tree_quality(xml, elems, screen_size=(1080, 2400))
    assert quality["large_anonymous_clickable_count"] == 4
    warn = detect_partial_opaque_ui(quality)
    assert warn is not None and warn["code"] == "partial_opaque_ui"


# ---------------------------------------------------------------------------
# P2-5: `batch` help documents `sleep` and failures include `top_app`
# ---------------------------------------------------------------------------
def test_p2_5_batch_help_documents_sleep_and_failure_reports_top_app(monkeypatch):
    runner = CliRunner()
    h = runner.invoke(cli, ["batch", "--help"])
    assert h.exit_code == 0
    assert "sleep <seconds>" in h.output

    @click.group()
    @click.option("-s", "--serial", default=None)
    @click.option("--json", "as_json", is_flag=True)
    @click.option("--timeout-scale", type=float, default=1.0)
    @click.option("--no-daemon", is_flag=True)
    def dummy_cli(serial, as_json, timeout_scale, no_daemon):
        pass

    @dummy_cli.command()
    def failstep():
        raise RuntimeError("wait timed out")

    monkeypatch.setattr(
        "android_autopilot.inspect.get_top_activity",
        lambda s: {"package": "com.example.app", "activity": "com.example.app.LoginActivity"},
    )
    res = run_batch(dummy_cli, steps=[["failstep"]], serial="DEV1")
    assert res["ok"] is False
    assert res["results"][0]["top_app"] == {
        "package": "com.example.app",
        "activity": "com.example.app.LoginActivity",
    }
    assert res["top_app"]["activity"] == "com.example.app.LoginActivity"

    # Also verify CLI text rendering includes Top app line
    monkeypatch.setattr("android_autopilot.batch.run_batch", lambda *a, **kw: res)
    r_cli = runner.invoke(cli, ["batch", "-c", "failstep"])
    assert r_cli.exit_code == 1
    assert "Top app: com.example.app/.LoginActivity" in r_cli.output


# ---------------------------------------------------------------------------
# P2-6: `--preset fast` / env presets & `--agent-help`
# ---------------------------------------------------------------------------
def test_p2_6_snap_preset_and_env_precedence(monkeypatch):
    for key in ("AAP_SNAP_PRESET", "AAP_SNAP_MAX_WIDTH", "AAP_SNAP_QUALITY"):
        monkeypatch.delenv(key, raising=False)

    # Defaults
    assert _resolve_snap_options(None, None, None, 1080, 80) == (1080, 80)
    assert _resolve_snap_options(None, None, None, 1080, 75) == (1080, 75)

    # CLI --preset fast
    assert _resolve_snap_options(None, None, "fast", 1080, 80) == (720, 70)

    # Env AAP_SNAP_PRESET=fast
    monkeypatch.setenv("AAP_SNAP_PRESET", "fast")
    assert _resolve_snap_options(None, None, None, 1080, 80) == (720, 70)

    # Env explicit width/quality override AAP_SNAP_PRESET
    monkeypatch.setenv("AAP_SNAP_MAX_WIDTH", "640")
    monkeypatch.setenv("AAP_SNAP_QUALITY", "65")
    assert _resolve_snap_options(None, None, None, 1080, 80) == (640, 65)

    # CLI --preset standard overrides env vars
    assert _resolve_snap_options(None, None, "standard", 1080, 75) == (1080, 75)

    # Explicit CLI --max-width / --quality have highest precedence
    assert _resolve_snap_options(900, 85, "fast", 1080, 80) == (900, 85)


def test_p2_6_agent_help_is_under_20_lines_and_bypasses_daemon():
    lines = [ln for ln in AGENT_CHEAT_SHEET.splitlines() if ln.strip()]
    assert len(lines) < 20
    assert _should_use_daemon(["--agent-help"]) is False

    runner = CliRunner()
    res = runner.invoke(cli, ["--agent-help"])
    assert res.exit_code == 0
    out_lines = [ln for ln in res.output.splitlines() if ln.strip()]
    assert len(out_lines) < 20
    assert "AAP_SNAP_MAX_WIDTH" in res.output
    assert "--settle" in res.output
    assert "sleep <sec>" in res.output


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets require POSIX")
def test_p2_6_daemon_forwards_snap_env_vars():
    with tempfile.TemporaryDirectory() as tmpdir:
        sock_path = os.path.join(tmpdir, "env-aap.sock")
        t = threading.Thread(target=serve_daemon, kwargs={"socket_path": sock_path, "idle_timeout": 30}, daemon=True)
        t.start()

        deadline = time.perf_counter() + 5.0
        while not os.path.exists(sock_path) and time.perf_counter() < deadline:
            time.sleep(0.05)
        assert os.path.exists(sock_path)

        try:
            # Verify invalid env var propagated through daemon triggers BadParameter in CLI
            resp = send_daemon_request(
                {
                    "action": "exec",
                    "argv": ["-s", "FAKE", "snap"],
                    "env": {"AAP_SNAP_MAX_WIDTH": "not-an-int"},
                    "cwd": tmpdir,
                },
                socket_path=sock_path,
            )
            assert resp["exit_code"] != 0
            assert "AAP_SNAP_MAX_WIDTH" in resp["stderr"]
        finally:
            stop_daemon(sock_path)
            t.join(timeout=3.0)
