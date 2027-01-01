from __future__ import annotations

import io
import json
import os
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from PIL import Image, ImageDraw

from android_autopilot import __version__
from android_autopilot.actions import open_target, perform_click, perform_swipe, press_key
from android_autopilot.batch import _extract_step_snapshots, parse_batch_steps
from android_autopilot.cli import AGENT_CHEAT_SHEET, SNAP_PRESETS, _resolve_snap_options, cli
from android_autopilot.daemon import _execute_cli_argv
from android_autopilot.device import get_cached_fg_app, set_cached_fg_app
from android_autopilot.device_lock import DeviceLockTimeoutError
from android_autopilot.entrypoint import _collect_forwarded_env
from android_autopilot.stream import FrameSlot, StreamManager
from android_autopilot.vision import capture_snapshot, load_guard_reference, load_ref_meta, wait_until_stable


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _scene_image(video_color: tuple[int, int, int], button_color: tuple[int, int, int], size=(540, 1200)) -> Image.Image:
    im = Image.new("RGB", size, (245, 245, 245))
    draw = ImageDraw.Draw(im)
    w, h = size
    draw.rectangle([0, 0, w, int(h * 0.7)], fill=video_color)
    draw.rectangle([int(w * 0.2), int(h * 0.8), int(w * 0.8), int(h * 0.93)], fill=button_color)
    return im


# ---------------------------------------------------------------------------
# 1. --preset agent (540/60) & FrameSlot capture_snapshot + ref meta cache
# ---------------------------------------------------------------------------
def test_agent_preset_and_cheat_sheet_under_20_lines(monkeypatch):
    assert SNAP_PRESETS["agent"] == (540, 60)
    for k in ("AAP_SNAP_PRESET", "AAP_SNAP_MAX_WIDTH", "AAP_SNAP_QUALITY"):
        monkeypatch.delenv(k, raising=False)

    assert _resolve_snap_options(None, None, "agent", 1080, 80) == (540, 60)
    monkeypatch.setenv("AAP_SNAP_PRESET", "agent")
    assert _resolve_snap_options(None, None, None, 1080, 75) == (540, 60)

    lines = [ln for ln in AGENT_CHEAT_SHEET.splitlines() if ln.strip()]
    assert len(lines) < 20
    assert "agent" in AGENT_CHEAT_SHEET
    assert "--guard-ref" in AGENT_CHEAT_SHEET
    assert "--wait-stable" in AGENT_CHEAT_SHEET
    assert "record" in AGENT_CHEAT_SHEET


def test_capture_snapshot_uses_stream_slot_and_caches_ref_meta_without_sidecars(monkeypatch, tmp_path):
    mgr = StreamManager()
    slot = FrameSlot()
    img = _scene_image((30, 30, 30), (37, 99, 235), size=(540, 1200))
    frame = slot.put(_jpeg_bytes(img), screen_size=(1080, 2400), fg_pkg="com.example.shop")

    class _FakeWorker:
        def __init__(self):
            self.slot = slot

        def is_running(self):
            return True

    mgr._workers["STREAM1"] = _FakeWorker()  # type: ignore[assignment]
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: mgr)
    monkeypatch.setattr(
        "android_autopilot.vision.capture_screencap_adb",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not invoke adb screencap when stream_slot fresh")),
    )

    out_path = tmp_path / "snap_from_slot.jpg"
    res = capture_snapshot("STREAM1", d=None, output_path=str(out_path), max_width=540, quality=60, som=False)
    assert res["ok"] is True
    assert res["capture_backend"] == "stream_slot"
    assert res["frame_id"] == frame.frame_id
    assert res["original_size"] == [1080, 2400]
    assert res["output_size"] == [540, 1200]
    assert out_path.is_file()

    # Must NOT pollute user output directory with .meta.json sidecars!
    assert [p.name for p in tmp_path.iterdir()] == ["snap_from_slot.jpg"]

    meta = load_ref_meta(str(out_path))
    assert meta is not None
    assert meta["screen_size"] == [1080, 2400]
    assert meta["fg_app"] == "com.example.shop"
    assert meta["frame_id"] == frame.frame_id


# ---------------------------------------------------------------------------
# 2. --wait-stable convergence, zero-redundant-capture --out & timeout exit 1
# ---------------------------------------------------------------------------
def test_wait_until_stable_polling_converges_and_saves_out_with_zero_extra_capture(monkeypatch, tmp_path):
    empty_mgr = StreamManager()
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: empty_mgr)

    frames = [
        _png_bytes(Image.new("RGB", (540, 1200), (20, 20, 20))),
        _png_bytes(Image.new("RGB", (540, 1200), (140, 140, 140))),
        _png_bytes(Image.new("RGB", (540, 1200), (200, 200, 200))),
        _png_bytes(Image.new("RGB", (540, 1200), (200, 200, 200))),  # converged!
    ]
    calls = {"n": 0}

    def _fake_cap(serial):
        idx = min(calls["n"], len(frames) - 1)
        calls["n"] += 1
        return frames[idx]

    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", _fake_cap)

    out_path = tmp_path / "converged.jpg"
    res = wait_until_stable(
        "DEV_STABLE",
        d=None,
        max_ms=850,
        mad_threshold=1.5,
        out_path=str(out_path),
        sleep_fn=lambda _: None,
    )
    assert res["ok"] is True
    assert res["stable"] is True
    assert res["timed_out"] is False
    assert res["frames_checked"] == 4
    assert calls["n"] == 4  # ZERO extra screenshot after convergence!
    assert res["final_mad"] == 0.0
    assert res["path"] == str(out_path.resolve())
    assert out_path.is_file()


def test_wait_until_stable_via_stream_slot_wait_next(monkeypatch, tmp_path):
    mgr = StreamManager()
    slot = FrameSlot()
    img_a = Image.new("RGB", (360, 640), (30, 30, 30))
    img_b = Image.new("RGB", (360, 640), (180, 180, 180))
    slot.put(_jpeg_bytes(img_a), screen_size=(1080, 1920))

    class _FakeWorker:
        def __init__(self):
            self.slot = slot

        def is_running(self):
            return True

    mgr._workers["STREAM_WS"] = _FakeWorker()  # type: ignore[assignment]
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: mgr)

    def _feed():
        time.sleep(0.03)
        slot.put(_jpeg_bytes(img_b), screen_size=(1080, 1920))
        time.sleep(0.03)
        slot.put(_jpeg_bytes(img_b), screen_size=(1080, 1920))

    t = threading.Thread(target=_feed, daemon=True)
    t.start()
    out_path = tmp_path / "slot_settled.jpg"
    res = wait_until_stable("STREAM_WS", d=None, max_ms=1000, mad_threshold=1.5, out_path=str(out_path))
    t.join(timeout=1.0)

    assert res["ok"] is True
    assert res["stable"] is True
    assert res["source"] == "stream_slot"
    assert res["frames_checked"] == 3
    assert out_path.is_file()


def test_cli_wait_stable_timeout_emits_json_and_exits_1(monkeypatch):
    empty_mgr = StreamManager()
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: empty_mgr)
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "DEV_TO")

    tick = {"n": 0}
    clock_val = {"t": 0.0}

    def _changing_cap(serial):
        v = 20 if (tick["n"] % 2 == 0) else 230
        tick["n"] += 1
        clock_val["t"] += 0.12
        return _png_bytes(Image.new("RGB", (120, 240), (v, v, v)))

    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", _changing_cap)
    monkeypatch.setattr("android_autopilot.vision.time.perf_counter", lambda: clock_val["t"])
    monkeypatch.setattr("android_autopilot.vision.time.sleep", lambda dt: None)

    runner = CliRunner()
    res = runner.invoke(cli, ["--json", "wait", "--wait-stable", "--max-ms", "300", "--mad-threshold", "1.5"])
    assert res.exit_code == 1
    data = json.loads(res.output)
    assert data["ok"] is False
    assert data["stable"] is False
    assert data["timed_out"] is True


# ---------------------------------------------------------------------------
# 3. TOCTOU Guard on click: pass (video motion immune), ROI block, fg-app block, frame_id ref
# ---------------------------------------------------------------------------
def test_click_guard_passes_despite_background_video_motion(monkeypatch, tmp_path):
    empty_mgr = StreamManager()
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: empty_mgr)

    ref_img = _scene_image(video_color=(20, 20, 20), button_color=(37, 99, 235), size=(540, 1200))
    fresh_img = _scene_image(video_color=(245, 245, 245), button_color=(37, 99, 235), size=(1080, 2400))

    # Save ref via capture_snapshot so ref_meta knows screen_size=(1080, 2400)
    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", lambda s: _png_bytes(ref_img.resize((1080, 2400))))
    ref_path = tmp_path / "ref.jpg"
    capture_snapshot("GDEV1", d=None, output_path=str(ref_path), max_width=540, quality=60)

    # Fresh frame has drastic video change at top, static button at bottom (540, 2080)
    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", lambda s: _png_bytes(fresh_img))
    taps: list[tuple[int, int]] = []
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: taps.append((x, y)))
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "GDEV1")

    runner = CliRunner()
    r = runner.invoke(
        cli,
        ["--json", "click", "--xy", "540,2080", "--guard-ref", str(ref_path), "--guard-threshold", "8.0"],
    )
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["ok"] is True
    assert taps == [(540, 2080)]
    assert data["guard"]["passed"] is True
    assert data["guard"]["full_mad"] > 80.0
    assert data["guard"]["roi_mad"] < 2.0


def test_click_guard_blocks_on_roi_change_and_saves_on_change_out_with_zero_taps(monkeypatch, tmp_path):
    empty_mgr = StreamManager()
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: empty_mgr)

    ref_img = _scene_image(video_color=(30, 30, 30), button_color=(37, 99, 235), size=(1080, 2400))
    changed_img = _scene_image(video_color=(30, 30, 30), button_color=(250, 250, 250), size=(1080, 2400))

    ref_path = tmp_path / "ref_btn.jpg"
    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", lambda s: _png_bytes(ref_img))
    capture_snapshot("GDEV2", d=None, output_path=str(ref_path), max_width=540, quality=60)

    cap_calls = {"n": 0}

    def _cap_changed(serial):
        cap_calls["n"] += 1
        return _png_bytes(changed_img)

    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", _cap_changed)
    taps: list[tuple[int, int]] = []
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: taps.append((x, y)))
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "GDEV2")

    on_change = tmp_path / "changed.jpg"
    runner = CliRunner()
    r = runner.invoke(
        cli,
        [
            "--json",
            "click",
            "--xy",
            "540,2080",
            "--guard-ref",
            str(ref_path),
            "--on-change-out",
            str(on_change),
        ],
    )
    assert r.exit_code == 1
    assert taps == []  # Tap MUST be aborted!
    assert cap_calls["n"] == 1  # Reuses already-captured fresh frame for on_change_out!
    data = json.loads(r.output)
    assert data["ok"] is False
    assert data["blocked"] is True
    assert data["error_code"] == "guard_roi_changed"
    assert data["roi_mad"] > 8.0
    assert data["on_change_path"] == str(on_change.resolve())
    assert on_change.is_file()


def test_click_guard_blocks_on_fg_app_changed_and_supports_frame_id_ref(monkeypatch, tmp_path):
    mgr = StreamManager()
    slot = FrameSlot()
    img = _scene_image(video_color=(40, 40, 40), button_color=(37, 99, 235), size=(540, 1200))
    frame = slot.put(_jpeg_bytes(img), screen_size=(1080, 2400), fg_pkg="com.example.checkout")

    class _FakeWorker:
        def __init__(self):
            self.slot = slot

        def is_running(self):
            return True

    mgr._workers["GDEV3"] = _FakeWorker()  # type: ignore[assignment]
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: mgr)
    monkeypatch.setattr(
        "android_autopilot.actions.get_top_activity",
        lambda s: {"package": "com.ad.popup", "activity": "com.ad.popup.InterstitialActivity"},
    )
    taps: list[tuple[int, int]] = []
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: taps.append((x, y)))
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "GDEV3")

    on_change = tmp_path / "fg_changed.jpg"
    runner = CliRunner()
    r = runner.invoke(
        cli,
        [
            "--json",
            "click",
            "--xy",
            "540,2080",
            "--guard-ref",
            frame.frame_id,
            "--on-change-out",
            str(on_change),
        ],
    )
    assert r.exit_code == 1
    assert taps == []
    data = json.loads(r.output)
    assert data["ok"] is False
    assert data["blocked"] is True
    assert data["error_code"] == "guard_fg_app_changed"
    assert data["expected_app"] == "com.example.checkout"
    assert data["current_app"] == "com.ad.popup"
    assert data["expected_pkg"] == "com.example.checkout"
    assert data["actual_pkg"] == "com.ad.popup"
    assert data["frame_id"] == frame.frame_id
    assert on_change.is_file()

    # Also verify cross-platform `--guard-app` CLI alias triggers `guard_fg_app_changed`
    r_alias = runner.invoke(cli, ["--json", "click", "--xy", "540,2080", "--guard-app", "com.example.checkout"])
    assert r_alias.exit_code == 1
    d_alias = json.loads(r_alias.output)
    assert d_alias["error_code"] == "guard_fg_app_changed"
    assert d_alias["expected_app"] == "com.example.checkout"
    assert d_alias["current_app"] == "com.ad.popup"


def test_cli_device_busy_emits_structured_json_and_exits_1(monkeypatch):
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "BUSY_DEV")

    def _raise_busy(*a, **kw):
        raise DeviceLockTimeoutError("BUSY_DEV", 0.5)

    monkeypatch.setattr("android_autopilot.cli.perform_click", _raise_busy)
    runner = CliRunner()
    r = runner.invoke(cli, ["--json", "click", "--xy", "100,200"])
    assert r.exit_code == 1
    data = json.loads(r.output)
    assert data["ok"] is False
    assert data["error_code"] == "device_busy"
    assert data["serial"] == "BUSY_DEV"


def test_click_and_swipe_wait_stable_attach_screenshot(monkeypatch, tmp_path):
    empty_mgr = StreamManager()
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: empty_mgr)
    solid = _png_bytes(Image.new("RGB", (360, 640), (150, 150, 150)))
    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", lambda s: solid)
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda *a, **kw: None)
    monkeypatch.setattr("android_autopilot.actions._adb_swipe", lambda *a, **kw: None)
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "WS_DEV")

    out_click = tmp_path / "after_click.jpg"
    runner = CliRunner()
    r_click = runner.invoke(cli, ["--json", "click", "--xy", "200,300", "--wait-stable", "-o", str(out_click)])
    assert r_click.exit_code == 0, r_click.output
    d_click = json.loads(r_click.output)
    assert d_click["wait_stable"]["stable"] is True
    assert d_click["screenshot"] == str(out_click.resolve())
    assert out_click.is_file()

    out_swipe = tmp_path / "after_swipe.jpg"
    r_swipe = runner.invoke(
        cli,
        ["--json", "swipe", "--from", "100,500", "--to", "100,200", "--duration-ms", "200", "--wait-stable", "-o", str(out_swipe)],
    )
    assert r_swipe.exit_code == 0, r_swipe.output
    d_swipe = json.loads(r_swipe.output)
    assert d_swipe["wait_stable"]["stable"] is True
    assert d_swipe["screenshot"] == str(out_swipe.resolve())
    assert out_swipe.is_file()


# ---------------------------------------------------------------------------
# 4. Daemon env forwarding, daemon --stream & record CLI, batch aliases
# ---------------------------------------------------------------------------
def test_entrypoint_and_daemon_forward_all_aap_env_vars_except_socket_and_nodaemon(monkeypatch):
    monkeypatch.setenv("ANDROID_SERIAL", "SER_ENV")
    monkeypatch.setenv("AAP_LOCK_TIMEOUT", "4.5")
    monkeypatch.setenv("AAP_CUSTOM_FLAG", "yes")
    monkeypatch.setenv("AAP_DAEMON_SOCKET", "/tmp/secret.sock")
    monkeypatch.setenv("AAP_NO_DAEMON", "1")
    monkeypatch.setenv("UNRELATED_SECRET", "do-not-forward")

    forwarded = _collect_forwarded_env()
    assert forwarded["ANDROID_SERIAL"] == "SER_ENV"
    assert forwarded["AAP_LOCK_TIMEOUT"] == "4.5"
    assert forwarded["AAP_CUSTOM_FLAG"] == "yes"
    assert "AAP_DAEMON_SOCKET" not in forwarded
    assert "AAP_NO_DAEMON" not in forwarded
    assert "UNRELATED_SECRET" not in forwarded

    # Verify daemon _execute_cli_argv applies and restores AAP_* overrides cleanly
    monkeypatch.delenv("AAP_LOCK_TIMEOUT", raising=False)
    resp = _execute_cli_argv(
        argv=["-s", "FAKE", "snap"],
        env_overrides={"AAP_SNAP_MAX_WIDTH": "not-an-int", "AAP_LOCK_TIMEOUT": "2.5"},
        cwd=None,
    )
    assert resp["exit_code"] != 0
    assert "AAP_SNAP_MAX_WIDTH" in resp["stderr"]
    assert "AAP_LOCK_TIMEOUT" not in os.environ


def test_cli_daemon_start_stream_and_record_commands(monkeypatch, tmp_path):
    captured_start: dict = {}

    def _fake_start_daemon(**kw):
        captured_start.update(kw)
        return {"ok": True, "running": True, "pid": 4321, "socket": "/tmp/fake.sock", "already_running": False}

    monkeypatch.setattr("android_autopilot.daemon.start_daemon", _fake_start_daemon)
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "DEV_STR")

    runner = CliRunner()
    r = runner.invoke(
        cli,
        ["--json", "daemon", "start", "--stream", "--stream-max-size", "480", "--stream-fps", "12"],
    )
    assert r.exit_code == 0, r.output
    assert captured_start["stream"] is True
    assert captured_start["stream_serial"] == "DEV_STR"
    assert captured_start["stream_max_size"] == 480
    assert captured_start["stream_fps"] == 12

    # record start / status / stop / analyze CLI wiring
    class _FakeRecMgr:
        def start_recording(self, serial, **kw):
            return {"ok": True, "serial": serial, "recording": True, "mode": "stream_tee", "path": str(tmp_path / "r.mp4"), **kw}

        def status(self, serial=None):
            return {"ok": True, "serial": serial, "recording": True, "session": {"mode": "stream_tee", "serial": serial, "path": str(tmp_path / "r.mp4"), "elapsed_ms": 120.0}}

        def stop_recording(self, serial, analyze=None):
            return {
                "ok": True,
                "serial": serial,
                "recording": False,
                "mode": "stream_tee",
                "path": str(tmp_path / "r.mp4"),
                "bytes": 12345,
                "duration_ms": 500.0,
                "analysis": {
                    "frames_analyzed": 10,
                    "transitions_count": 1,
                    "flash_count": 0,
                    "black_frame_count": 0,
                    "white_frame_count": 0,
                    "anomalies_detected": False,
                },
            }

    monkeypatch.setattr("android_autopilot.stream.get_record_manager", lambda: _FakeRecMgr())
    # Default record start options must match cross-platform contract: max_size=540, fps=20
    r_start = runner.invoke(cli, ["--json", "record", "start", "-o", str(tmp_path / "r.mp4")])
    assert r_start.exit_code == 0
    d_start = json.loads(r_start.output)
    assert d_start["mode"] == "stream_tee"
    assert d_start["max_size"] == 540
    assert d_start["fps"] == 20

    r_stat = runner.invoke(cli, ["--json", "-s", "DEV_STR", "record", "status"])
    assert r_stat.exit_code == 0
    assert json.loads(r_stat.output)["recording"] is True

    r_stop = runner.invoke(cli, ["--json", "record", "stop"])
    assert r_stop.exit_code == 0
    assert json.loads(r_stop.output)["analysis"]["frames_analyzed"] == 10

    dummy_mp4 = tmp_path / "offline.mp4"
    dummy_mp4.write_bytes(b"mp4")
    monkeypatch.setattr(
        "android_autopilot.visual_ops.analyze_video_file",
        lambda path, **kw: {
            "ok": True,
            "path": path,
            "frames_analyzed": 20,
            "duration_ms": 1000.0,
            "effective_fps": 20.0,
            "analyze_elapsed_ms": 18.5,
            "transitions_count": 2,
            "transition_events": [],
            "flash_count": 1,
            "flash_events": [],
            "black_frame_count": 0,
            "black_events": [],
            "white_frame_count": 0,
            "white_events": [],
            "anomalies_detected": True,
        },
    )
    r_an = runner.invoke(cli, ["--json", "record", "analyze", str(dummy_mp4)])
    assert r_an.exit_code == 0
    assert json.loads(r_an.output)["anomalies_detected"] is True


def test_cli_daemon_stream_subcommands_and_status_reporting(monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "DEV_STR")
    monkeypatch.setattr("android_autopilot.daemon.is_daemon_running", lambda *a, **kw: True)

    def _fake_send(payload, **kw):
        sent.append(payload)
        act = payload["action"]
        if act == "stream_start":
            return {"ok": True, "serial": payload["serial"], "running": True, "backend": "scrcpy_server"}
        if act == "stream_status":
            return {
                "ok": True,
                "count": 1,
                "streams": {
                    "DEV_STR": {
                        "serial": "DEV_STR",
                        "running": True,
                        "backend": "scrcpy_server",
                        "degraded": False,
                        "frames_received": 42,
                        "max_size": 540,
                        "fps": 15,
                    }
                },
            }
        if act == "stream_stop":
            return {"ok": True, "serial": payload.get("serial"), "stopped": True}
        return {"ok": True}

    monkeypatch.setattr("android_autopilot.daemon.send_daemon_request", _fake_send)
    monkeypatch.setattr(
        "android_autopilot.daemon.daemon_status",
        lambda *a, **kw: {
            "ok": True,
            "running": True,
            "pid": 1234,
            "uptime_sec": 10.5,
            "requests_served": 3,
            "cached_devices": ["DEV_STR"],
            "streams": {"DEV_STR": {"backend": "scrcpy_server"}},
            "recordings": {"DEV_STR": {"mode": "stream_tee"}},
            "socket": "/tmp/aap.sock",
        },
    )

    runner = CliRunner()
    r1 = runner.invoke(cli, ["--json", "daemon", "stream", "start", "--max-size", "540", "--fps", "15"])
    assert r1.exit_code == 0 and json.loads(r1.output)["backend"] == "scrcpy_server"
    assert sent[-1]["action"] == "stream_start"

    r2 = runner.invoke(cli, ["daemon", "stream", "status"])
    assert r2.exit_code == 0 and "scrcpy_server" in r2.output and "frames=42" in r2.output

    r3 = runner.invoke(cli, ["--json", "daemon", "stream", "stop"])
    assert r3.exit_code == 0 and json.loads(r3.output)["stopped"] is True

    r4 = runner.invoke(cli, ["daemon", "status"])
    assert r4.exit_code == 0
    assert "streams=DEV_STR(scrcpy_server)" in r4.output
    assert "recordings=DEV_STR" in r4.output

    # When daemon is not running, `daemon stream start` exits 1 with structured JSON
    monkeypatch.setattr("android_autopilot.daemon.is_daemon_running", lambda *a, **kw: False)
    r5 = runner.invoke(cli, ["--json", "daemon", "stream", "start"])
    assert r5.exit_code == 1
    assert json.loads(r5.output)["error_code"] == "daemon_not_running"


def test_batch_v04_snake_case_flag_aliases():
    payload = json.dumps(
        [
            {"cmd": "snap", "preset": "agent", "output_path": "/tmp/a.jpg"},
            {
                "cmd": "click",
                "xy": [540, 1800],
                "guard_ref": "/tmp/a.jpg",
                "roi_radius": 0.08,
                "guard_threshold": 8.0,
                "on_change_out": "/tmp/chg.jpg",
                "guard_pkg": "com.example.app",
                "wait_stable": True,
                "roi": "0,0.1,1,0.8",
                "max_ms": 850,
                "mad_threshold": 1.5,
                "lock_timeout": 5.0,
                "out": "/tmp/b.jpg",
            },
            {"cmd": "click", "xy": [100, 200], "guard_app": "com.example.app"},
            {"cmd": "record", "args": ["stop", "--no-analyze"]},
        ]
    )
    steps = parse_batch_steps(commands_text=payload)
    assert steps[0] == ["snap", "--preset", "agent", "--out", "/tmp/a.jpg"]
    assert steps[1] == [
        "click",
        "--xy",
        "540,1800",
        "--guard-ref",
        "/tmp/a.jpg",
        "--roi-radius",
        "0.08",
        "--guard-threshold",
        "8.0",
        "--on-change-out",
        "/tmp/chg.jpg",
        "--guard-pkg",
        "com.example.app",
        "--wait-stable",
        "--roi",
        "0,0.1,1,0.8",
        "--max-ms",
        "850",
        "--mad-threshold",
        "1.5",
        "--lock-timeout",
        "5.0",
        "--out",
        "/tmp/b.jpg",
    ]
    assert steps[2] == ["click", "--xy", "100,200", "--guard-app", "com.example.app"]
    assert steps[3] == ["record", "stop", "--no-analyze"]


def test_fg_app_cache_invalidated_on_mutating_actions_and_refreshed_on_snap(monkeypatch, tmp_path):
    class _FakeCompleted:
        returncode = 0
        stdout = "Starting: Intent"
        stderr = ""

    monkeypatch.setattr("android_autopilot.actions.run_adb", lambda *a, **kw: _FakeCompleted())
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda *a, **kw: None)
    monkeypatch.setattr("android_autopilot.actions._adb_swipe", lambda *a, **kw: None)

    # Mutating / navigation actions invalidate cached fg_app
    set_cached_fg_app("FG_DEV", "com.old.app")
    assert get_cached_fg_app("FG_DEV") == "com.old.app"
    open_target("FG_DEV", None, "com.new.app/.MainActivity", sleep_fn=lambda _: None)
    assert get_cached_fg_app("FG_DEV") is None

    set_cached_fg_app("FG_DEV", "com.old.app")
    perform_click("FG_DEV", None, xy=(100, 200))
    assert get_cached_fg_app("FG_DEV") is None

    set_cached_fg_app("FG_DEV", "com.old.app")
    press_key("FG_DEV", None, "back")
    assert get_cached_fg_app("FG_DEV") is None

    set_cached_fg_app("FG_DEV", "com.old.app")
    perform_swipe(None, serial="FG_DEV", from_xy=(100, 500), to_xy=(100, 200), duration_ms=200)
    assert get_cached_fg_app("FG_DEV") is None

    # Snap from live FrameSlot (with fg_pkg=None) queries fresh get_top_activity and stamps BOTH ref_meta and FrameData!
    mgr = StreamManager()
    slot = FrameSlot()
    frame = slot.put(_jpeg_bytes(Image.new("RGB", (360, 640), (100, 120, 140))), screen_size=(1080, 1920))
    assert frame.fg_pkg is None

    class _FakeWorker:
        def __init__(self):
            self.slot = slot

        def is_running(self):
            return True

    mgr._workers["FG_DEV"] = _FakeWorker()  # type: ignore[assignment]
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: mgr)
    monkeypatch.setattr(
        "android_autopilot.inspect.get_top_activity",
        lambda s: {"package": "com.fresh.app", "activity": "com.fresh.app.HomeActivity"},
    )

    out = tmp_path / "fresh.jpg"
    res = capture_snapshot("FG_DEV", d=None, output_path=str(out), max_width=540, quality=60)
    assert res["frame_id"] == frame.frame_id

    # Both <path> ref and <frame_id> ref now carry fresh fg_app
    meta = load_ref_meta(str(out))
    assert meta is not None and meta["fg_app"] == "com.fresh.app"
    ref_by_id = load_guard_reference(frame.frame_id)
    assert ref_by_id["fg_app"] == "com.fresh.app"


def test_cli_daemon_stream_error_reporting_and_lock_timeout_on_all_mutating_cmds(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "DEV_ERR")
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: ("DEV_ERR", object()))

    # 1. `daemon start --stream` reflects stream failure cleanly (exit 1, no misleading `stream=on`)
    monkeypatch.setattr(
        "android_autopilot.daemon.start_daemon",
        lambda **kw: {
            "ok": True,
            "running": True,
            "already_running": True,
            "pid": 1234,
            "socket": "/tmp/aap.sock",
            "stream": {"ok": False, "error": "No online Android device found"},
        },
    )
    r_ds = runner.invoke(cli, ["daemon", "start", "--stream"])
    assert r_ds.exit_code == 1
    assert "stream=on" not in r_ds.output
    assert "stream start failed" in r_ds.output

    # 2. `daemon stream start` prints Error text (not "Stream started") when ok=False
    monkeypatch.setattr("android_autopilot.daemon.is_daemon_running", lambda *a, **kw: True)
    monkeypatch.setattr(
        "android_autopilot.daemon.send_daemon_request",
        lambda *a, **kw: {"ok": False, "error": "device offline"},
    )
    r_st = runner.invoke(cli, ["daemon", "stream", "start"])
    assert r_st.exit_code == 1
    assert "Stream started" not in r_st.output
    assert "device offline" in r_st.output

    # 3. `--lock-timeout` accepted & forwarded on type, scroll-to, key, open
    seen_timeouts: dict[str, float | None] = {}
    monkeypatch.setattr(
        "android_autopilot.cli.perform_type",
        lambda *a, **kw: (seen_timeouts.__setitem__("type", kw.get("lock_timeout")) or {"ok": True, "typed_len": 2, "elapsed_ms": 5.0}),
    )
    monkeypatch.setattr(
        "android_autopilot.cli.scroll_to_element",
        lambda *a, **kw: (seen_timeouts.__setitem__("scroll-to", kw.get("lock_timeout")) or {"ok": True, "swipes": 1, "elapsed_ms": 5.0}),
    )
    monkeypatch.setattr(
        "android_autopilot.cli.press_key",
        lambda *a, **kw: (seen_timeouts.__setitem__("key", kw.get("lock_timeout")) or {"ok": True, "key": "back", "elapsed_ms": 5.0}),
    )
    monkeypatch.setattr(
        "android_autopilot.cli.open_target",
        lambda *a, **kw: (seen_timeouts.__setitem__("open", kw.get("lock_timeout")) or {"ok": True, "mode": "component", "target": "a/.B", "elapsed_ms": 5.0}),
    )

    assert runner.invoke(cli, ["type", "hi", "--lock-timeout", "2.5"]).exit_code == 0
    assert runner.invoke(cli, ["scroll-to", "--text", "X", "--lock-timeout", "3.5"]).exit_code == 0
    assert runner.invoke(cli, ["key", "back", "--lock-timeout", "4.5"]).exit_code == 0
    assert runner.invoke(cli, ["open", "com.a/.B", "--lock-timeout", "5.5"]).exit_code == 0
    assert seen_timeouts == {"type": 2.5, "scroll-to": 3.5, "key": 4.5, "open": 5.5}


def test_batch_extract_step_snapshots_ignores_record_mp4_and_plugin_versions_match():
    assert _extract_step_snapshots({"cmd": ["record", "stop"], "data": {"ok": True, "path": "/tmp/run.mp4"}}) == []
    assert _extract_step_snapshots({"cmd": ["record", "start"], "data": {"ok": True, "path": "/tmp/run.mkv"}}) == []
    assert _extract_step_snapshots({"cmd": ["snap"], "data": {"ok": True, "path": "/tmp/shot.jpg"}}) == ["/tmp/shot.jpg"]

    repo_root = Path(__file__).resolve().parent.parent
    plugin_json = json.loads((repo_root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market_json = json.loads((repo_root / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert __version__ == "0.5.0"
    assert plugin_json["version"] == __version__
    assert market_json["version"] == __version__
    assert market_json["plugins"][0]["version"] == __version__
