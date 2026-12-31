from __future__ import annotations

import io
import json
import socket
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from android_autopilot.device import (
    _ORIGINAL_IME_MEM,
    capture_screencap_adb,
    restore_original_ime,
)
from android_autopilot.setup_device import prepare_device, unlock_device
from android_autopilot.ui_tree import (
    DEFAULT_DUMP_TIMEOUT,
    HierarchyTimeoutError,
    UiElement,
    dump_hierarchy_bounded,
    extract_visible_node_signatures,
    find_clickable_ancestor_bounds,
    get_default_dump_timeout,
)
from android_autopilot.vision import capture_snapshot, observe_screen


def _make_png_bytes(width: int = 320, height: int = 640, color: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. ui_tree: Bounded dump_hierarchy & HierarchyTimeoutError
# ---------------------------------------------------------------------------
def test_get_default_dump_timeout_env_parsing(monkeypatch):
    monkeypatch.delenv("AAP_DUMP_TIMEOUT", raising=False)
    assert get_default_dump_timeout() == DEFAULT_DUMP_TIMEOUT == 6.0

    monkeypatch.setenv("AAP_DUMP_TIMEOUT", "3.5")
    assert get_default_dump_timeout() == 3.5

    for invalid in ("", "abc", "0", "-2.5", "nan", "inf"):
        monkeypatch.setenv("AAP_DUMP_TIMEOUT", invalid)
        assert get_default_dump_timeout() == DEFAULT_DUMP_TIMEOUT


def test_dump_hierarchy_bounded_real_u2_uses_jsonrpc_directly(monkeypatch):
    calls: list[tuple] = []

    def _fake_jsonrpc(dev, port, method, params, timeout=10.0, print_request=False):
        calls.append((dev, port, method, params, timeout, print_request))
        return "<hierarchy><node text='ok'/></hierarchy>"

    monkeypatch.setattr("uiautomator2.core._jsonrpc_call", _fake_jsonrpc)

    class _FakeRealU2:
        _dev = object()
        _device_server_port = 9008
        settings = {"max_depth": 50}

        def dump_hierarchy(self, **kwargs):
            raise AssertionError("Should bypass Device.dump_hierarchy and call _jsonrpc_call directly")

    d = _FakeRealU2()
    xml = dump_hierarchy_bounded(d, compressed=True, max_depth=30, timeout=4.2)
    assert "<node text='ok'/>" in xml
    assert len(calls) == 1
    assert calls[0] == (d._dev, 9008, "dumpWindowHierarchy", [True, 30], 4.2, False)

    # Default max_depth pulls from d.settings["max_depth"]
    dump_hierarchy_bounded(d, compressed=False, timeout=2.5)
    assert calls[-1][3] == [False, 50]
    assert calls[-1][4] == 2.5


def test_dump_hierarchy_bounded_real_u2_converts_timeouts_only(monkeypatch):
    from uiautomator2.exceptions import HTTPError, HTTPTimeoutError

    class _FakeRealU2:
        _dev = object()
        _device_server_port = 9008

    d = _FakeRealU2()

    for exc_factory in (
        lambda: HTTPTimeoutError("HTTP request timeout: timed out"),
        lambda: socket.timeout("read timed out"),
        lambda: TimeoutError("deadline exceeded"),
        lambda: HTTPError("HTTP request failed: connection timeout"),
    ):
        monkeypatch.setattr(
            "uiautomator2.core._jsonrpc_call",
            lambda *a, _f=exc_factory, **kw: (_ for _ in ()).throw(_f()),
        )
        with pytest.raises(HierarchyTimeoutError) as ei:
            dump_hierarchy_bounded(d, timeout=1.5)
        assert ei.value.timeout == 1.5
        assert ei.value.code == "hierarchy_timeout"
        assert isinstance(ei.value, TimeoutError)

    # Non-timeout errors must propagate unchanged
    monkeypatch.setattr(
        "uiautomator2.core._jsonrpc_call",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("device offline")),
    )
    with pytest.raises(RuntimeError, match="device offline"):
        dump_hierarchy_bounded(d, timeout=1.5)


def test_dump_hierarchy_bounded_recovers_once_on_non_timeout_u2_disconnect(monkeypatch):
    from uiautomator2.exceptions import HTTPError, HTTPTimeoutError, UiAutomationNotConnectedError

    class _RecoverableU2:
        _dev = object()
        _device_server_port = 9008
        settings = {"max_depth": 50}

        def __init__(self) -> None:
            self.events: list[str] = []

        def stop_uiautomator(self) -> None:
            self.events.append("stop")

        def start_uiautomator(self) -> None:
            self.events.append("start")

    # 1. UiAutomationNotConnectedError triggers one stop+start recovery and succeeds on retry
    d1 = _RecoverableU2()
    calls1: list[float] = []

    def _rpc_recover(dev, port, method, params, timeout=10.0, print_request=False):
        calls1.append(timeout)
        if len(calls1) == 1:
            raise UiAutomationNotConnectedError("UiAutomation not connected")
        return "<hierarchy><node text='recovered'/></hierarchy>"

    monkeypatch.setattr("uiautomator2.core._jsonrpc_call", _rpc_recover)
    xml = dump_hierarchy_bounded(d1, timeout=3.2)
    assert "recovered" in xml
    assert d1.events == ["stop", "start"]
    assert calls1 == [3.2, 3.2]

    # 2. Non-timeout HTTPError triggers at most ONE recovery; if retry also fails, propagates without looping
    d2 = _RecoverableU2()
    calls2 = {"n": 0}

    def _rpc_always_refused(dev, port, method, params, timeout=10.0, print_request=False):
        calls2["n"] += 1
        raise HTTPError("HTTP request failed: Connection refused")

    monkeypatch.setattr("uiautomator2.core._jsonrpc_call", _rpc_always_refused)
    with pytest.raises(HTTPError, match="Connection refused"):
        dump_hierarchy_bounded(d2, timeout=2.5)
    assert d2.events == ["stop", "start"]
    assert calls2["n"] == 2  # initial + single retry only

    # 3. Timeout errors MUST NEVER trigger stop/start restart
    d3 = _RecoverableU2()
    monkeypatch.setattr(
        "uiautomator2.core._jsonrpc_call",
        lambda *a, **kw: (_ for _ in ()).throw(HTTPTimeoutError("HTTP request timeout: timed out")),
    )
    with pytest.raises(HierarchyTimeoutError):
        dump_hierarchy_bounded(d3, timeout=1.5)
    assert d3.events == []

    # 4. If stop_uiautomator raises and retry times out, still converts retry timeout to HierarchyTimeoutError
    class _BrokenStopU2(_RecoverableU2):
        def stop_uiautomator(self) -> None:
            self.events.append("stop_err")
            raise RuntimeError("stop failed")

    d4 = _BrokenStopU2()
    calls4 = {"n": 0}

    def _rpc_disconnect_then_timeout(dev, port, method, params, timeout=10.0, print_request=False):
        calls4["n"] += 1
        if calls4["n"] == 1:
            raise UiAutomationNotConnectedError("dead")
        raise HTTPTimeoutError("read timed out")

    monkeypatch.setattr("uiautomator2.core._jsonrpc_call", _rpc_disconnect_then_timeout)
    with pytest.raises(HierarchyTimeoutError) as ei:
        dump_hierarchy_bounded(d4, timeout=2.0)
    assert ei.value.timeout == 2.0
    assert d4.events == ["stop_err", "start"]
    assert calls4["n"] == 2


def test_dump_hierarchy_bounded_mock_thread_timeout_and_compatibility():
    # 1. Hanging mock raises HierarchyTimeoutError promptly without blocking on thread join
    class _HangingDev:
        def dump_hierarchy(self, compressed: bool = False) -> str:
            time.sleep(5.0)
            return "<hierarchy/>"

    t0 = time.perf_counter()
    with pytest.raises(HierarchyTimeoutError) as ei:
        dump_hierarchy_bounded(_HangingDev(), timeout=0.08)
    elapsed = time.perf_counter() - t0
    assert ei.value.code == "hierarchy_timeout"
    assert ei.value.timeout == 0.08
    assert elapsed < 0.6

    # 2. Compatible with no-arg mock, compressed-only mock, max_depth mock, and MagicMock
    class _NoArgDev:
        def dump_hierarchy(self) -> str:
            return "<hierarchy><node text='noarg'/></hierarchy>"

    class _FullArgDev:
        def __init__(self) -> None:
            self.seen: tuple = ()

        def dump_hierarchy(self, compressed: bool = False, max_depth: int | None = None) -> str:
            self.seen = (compressed, max_depth)
            return "<hierarchy><node text='full'/></hierarchy>"

    assert "noarg" in dump_hierarchy_bounded(_NoArgDev(), compressed=True, max_depth=20, timeout=1.0)

    full = _FullArgDev()
    assert "full" in dump_hierarchy_bounded(full, compressed=True, max_depth=25, timeout=1.0)
    assert full.seen == (True, 25)

    magic = MagicMock()
    magic.dump_hierarchy.return_value = "<hierarchy><node text='magic'/></hierarchy>"
    assert "magic" in dump_hierarchy_bounded(magic, timeout=1.0)


# ---------------------------------------------------------------------------
# 2. ui_tree: Compose lazy-list visible signatures & clickable ancestor hardening
# ---------------------------------------------------------------------------
def test_extract_visible_node_signatures_filters_sysui_zero_offscreen_and_dedupes():
    xml = """<hierarchy rotation="0">
      <node class="android.widget.FrameLayout" package="com.app" bounds="[0,0][1080,2400]">
        <node class="android.widget.TextView" package="com.android.systemui" text="12:00" resource-id="com.android.systemui:id/clock" bounds="[20,10][120,50]" />
        <node class="android.view.View" package="com.app" text="" content-desc="" resource-id="" bounds="[0,100][1080,200]" />
        <node class="android.widget.TextView" package="com.app" text="ZeroArea" bounds="[100,100][100,100]" />
        <node class="android.widget.TextView" package="com.app" text="OffscreenNeg" bounds="[-300,100][-10,200]" />
        <node class="android.widget.TextView" package="com.app" text="OffscreenRight" bounds="[1200,100][1800,200]" />
        <node class="android.widget.TextView" package="com.app" text="Item A" resource-id="com.app:id/title" bounds="[40,200][800,300]" />
        <node class="android.widget.TextView" package="com.app" text="Item A" resource-id="com.app:id/title" bounds="[40,320][800,420]" />
        <node class="android.widget.ImageView" package="com.app" content-desc="Favorite" bounds="[820,200][920,300]" />
      </node>
    </hierarchy>"""

    sigs = extract_visible_node_signatures(xml, exclude_system_ui=True)
    assert sigs == (
        "com.app:id/title|Item A||TextView",
        "||Favorite|ImageView",
    )

    sigs_with_sysui = extract_visible_node_signatures(xml, exclude_system_ui=False)
    assert any("12:00" in s for s in sigs_with_sysui)

    assert extract_visible_node_signatures("") == ()
    assert extract_visible_node_signatures("<broken xml") == ()


def test_find_clickable_ancestor_bounds_filters_degenerate_and_clips_to_viewport():
    xml = """<hierarchy>
      <node class="android.widget.FrameLayout" clickable="true" bounds="[0,200][1080,500]">
        <!-- Degenerate 2px clickable child should be skipped in favor of parent -->
        <node class="android.view.View" clickable="true" bounds="[100,250][102,252]">
          <node class="android.widget.TextView" text="TinyChild" clickable="false" bounds="[100,250][400,320]" />
        </node>
        <!-- Off-screen clickable child should be skipped in favor of parent -->
        <node class="android.view.View" clickable="true" bounds="[1200,250][1600,350]">
          <node class="android.widget.TextView" text="OffscreenClick" clickable="false" bounds="[1210,260][1500,340]" />
        </node>
      </node>
      <!-- Partially off-screen bottom card should be clipped into screen_h=2400 -->
      <node class="android.widget.LinearLayout" clickable="true" bounds="[0,2200][1080,2600]">
        <node class="android.widget.TextView" text="BottomCard" clickable="false" bounds="[40,2240][600,2350]" />
      </node>
      <!-- Barely peeking 2px clickable card should be rejected -->
      <node class="android.widget.LinearLayout" clickable="true" bounds="[0,2398][1080,2600]">
        <node class="android.widget.TextView" text="PeekingCard" clickable="false" bounds="[40,2400][600,2500]" />
      </node>
    </hierarchy>"""

    assert find_clickable_ancestor_bounds(xml, text="TinyChild", screen_w=1080, screen_h=2400) == [0, 200, 1080, 500]
    assert find_clickable_ancestor_bounds(xml, text="OffscreenClick", screen_w=1080, screen_h=2400) == [0, 200, 1080, 500]
    assert find_clickable_ancestor_bounds(xml, text="BottomCard", screen_w=1080, screen_h=2400) == [0, 2200, 1080, 2400]
    assert find_clickable_ancestor_bounds(xml, text="PeekingCard", screen_w=1080, screen_h=2400) is None
    # Backward compatibility without screen_w/screen_h
    assert find_clickable_ancestor_bounds(xml, text="BottomCard") == [0, 2200, 1080, 2600]


# ---------------------------------------------------------------------------
# 3. device: capture_screencap_adb & restore_original_ime fallback
# ---------------------------------------------------------------------------
def test_capture_screencap_adb_success_and_failures(monkeypatch):
    png = _make_png_bytes()
    seen_cmds: list[list[str]] = []

    monkeypatch.setattr("android_autopilot.device.find_adb", lambda: "/usr/bin/adb")

    def _ok_run(cmd, capture_output=True, timeout=10.0, check=False):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout=png, stderr=b"")

    monkeypatch.setattr("android_autopilot.device.subprocess.run", _ok_run)
    data = capture_screencap_adb("SER123", timeout=7.5)
    assert data == png
    assert seen_cmds == [["/usr/bin/adb", "-s", "SER123", "exec-out", "screencap", "-p"]]

    # Non-zero exit code -> RuntimeError
    monkeypatch.setattr(
        "android_autopilot.device.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stdout=b"", stderr=b"device not found"),
    )
    with pytest.raises(RuntimeError, match="exit 1"):
        capture_screencap_adb("SER123")

    # Corrupted / non-PNG output -> RuntimeError
    monkeypatch.setattr(
        "android_autopilot.device.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=b"not a png", stderr=b""),
    )
    with pytest.raises(RuntimeError, match="invalid PNG"):
        capture_screencap_adb("SER123")

    # TimeoutExpired -> RuntimeError
    def _timeout_run(*a, **kw):
        raise subprocess.TimeoutExpired(cmd=["adb"], timeout=5.0)

    monkeypatch.setattr("android_autopilot.device.subprocess.run", _timeout_run)
    with pytest.raises(RuntimeError, match="timed out"):
        capture_screencap_adb("SER123", timeout=5.0)


def test_restore_original_ime_fallback_to_system_ime(monkeypatch, tmp_path):
    _ORIGINAL_IME_MEM.clear()
    monkeypatch.setattr("android_autopilot.device._ime_state_file", lambda s: tmp_path / f"{s}.ime")

    # Case 1: Default fallback_to_system_ime=False returns None when no snapshot exists
    monkeypatch.setattr(
        "android_autopilot.device.run_adb",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not run adb when fallback disabled")),
    )
    assert restore_original_ime("NOSNAP_IME") is None

    # Case 2: Current IME is AdbKeyboard + fallback_to_system_ime=True -> restores first system IME
    cmds: list[list[str]] = []

    def _fake_adb_adbkb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        if args == ["shell", "settings", "get", "secure", "default_input_method"]:
            return SimpleNamespace(returncode=0, stdout="com.github.uiautomator/.FastInputIME\n", stderr="")
        if args == ["shell", "ime", "list", "-s"]:
            return SimpleNamespace(
                returncode=0,
                stdout="com.android.adbkeyboard/.AdbIME\ncom.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.device.run_adb", _fake_adb_adbkb)
    restored = restore_original_ime("NOSNAP_IME", fallback_to_system_ime=True)
    assert restored == "com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME"
    assert ["shell", "ime", "set", "com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME"] in cmds

    # Case 3: Current IME is already a normal system IME -> returns None without switching
    cmds.clear()

    def _fake_adb_normal(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        if args == ["shell", "settings", "get", "secure", "default_input_method"]:
            return SimpleNamespace(returncode=0, stdout="com.sohu.inputmethod.sogou/.SogouIME\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.device.run_adb", _fake_adb_normal)
    assert restore_original_ime("NOSNAP_IME", fallback_to_system_ime=True) is None
    assert not any("ime" in c for c in cmds)


# ---------------------------------------------------------------------------
# 4. vision: zero-u2 capture_snapshot & HierarchyTimeoutError degradation
# ---------------------------------------------------------------------------
def test_capture_snapshot_d_none_uses_adb_screencap_without_u2(monkeypatch, tmp_path):
    png = _make_png_bytes(1440, 3200, (50, 150, 200))
    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", lambda s: png)

    out = tmp_path / "plain.jpg"
    res = capture_snapshot("SER1", d=None, output_path=str(out), max_width=720, quality=75, som=False)
    assert res["ok"] is True
    assert res["capture_backend"] == "adb_screencap"
    assert res["degraded"] is False
    assert res["original_size"] == [1440, 3200]
    assert res["output_size"] == [720, 1600]
    assert out.exists()


def test_capture_snapshot_u2_screenshot_failure_falls_back_to_adb(monkeypatch, tmp_path):
    png = _make_png_bytes(1080, 2400, (80, 80, 200))
    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", lambda s: png)

    class _BrokenShotDev:
        def screenshot(self):
            raise TimeoutError("u2 screenshot stalled")

    res = capture_snapshot("SER1", d=_BrokenShotDev(), output_path=str(tmp_path / "fb.jpg"), som=False)
    assert res["ok"] is True
    assert res["capture_backend"] == "adb_screencap"


def test_capture_snapshot_som_timeout_degrades_gracefully(monkeypatch, tmp_path):
    seen_timeout: list[float | None] = []

    def _timeout_dump(serial, d, *, dump_timeout=None, **kwargs):
        seen_timeout.append(dump_timeout)
        raise HierarchyTimeoutError(dump_timeout or 2.5)

    monkeypatch.setattr("android_autopilot.vision.dump_ui_tree_detailed", _timeout_dump)

    class _OkShotDev:
        def screenshot(self):
            return Image.new("RGB", (1080, 2400), (240, 240, 240))

    out = tmp_path / "som_degraded.jpg"
    res = capture_snapshot(
        "SER1",
        d=_OkShotDev(),
        output_path=str(out),
        som=True,
        dump_timeout=2.5,
    )
    assert seen_timeout == [2.5]
    assert res["ok"] is True
    assert res["degraded"] is True
    assert res["error_code"] == "hierarchy_timeout"
    assert res["som_elements"] == 0
    assert res["elements_count"] == 0
    assert res["elements"] == []
    assert out.exists()
    assert any(w["code"] == "hierarchy_timeout" and "hint" in w for w in res["warnings"])


def test_observe_screen_timeout_skips_recheck_and_attaches_adb_screenshot(monkeypatch, tmp_path):
    png = _make_png_bytes(1080, 2400, (40, 180, 90))
    adb_shot_calls: list[str] = []
    seen_timeouts: list[float | None] = []

    def _fake_adb_cap(serial):
        adb_shot_calls.append(serial)
        return png

    def _timeout_dump(serial, d, *, dump_timeout=None, **kwargs):
        seen_timeouts.append(dump_timeout)
        raise HierarchyTimeoutError(dump_timeout or 4.0)

    monkeypatch.setattr("android_autopilot.vision.capture_screencap_adb", _fake_adb_cap)
    monkeypatch.setattr("android_autopilot.vision.dump_ui_tree_detailed", _timeout_dump)

    class _SlowDev:
        def screenshot(self):
            raise AssertionError("Should prefer lightweight adb screencap when adb succeeds")

    sleeps: list[float] = []
    out = tmp_path / "obs_timeout.jpg"
    res = observe_screen(
        "LIVE1",
        _SlowDev(),
        output_path=str(out),
        recheck_delay_ms=400,
        sleep_fn=sleeps.append,
        dump_timeout=4.0,
    )
    assert sleeps == []  # Skipped 400ms recheck!
    assert seen_timeouts == [4.0]
    assert adb_shot_calls == ["LIVE1"]
    assert res["ok"] is True
    assert res["degraded"] is True
    assert res["error_code"] == "hierarchy_timeout"
    assert res["rechecked"] is False
    assert res["count"] == 0
    assert res["elements"] == []
    assert res["snapshot"] is not None
    assert res["snapshot"]["path"] == str(out.resolve())
    assert res["snapshot"]["som"] is False
    assert res["snapshot"]["capture_backend"] == "adb_screencap"
    assert out.exists()
    warn = next(w for w in res["warnings"] if w["code"] == "hierarchy_timeout")
    assert "aap click --xy X,Y" in warn["message"]
    assert "hint" in warn


def test_observe_screen_timeout_falls_back_to_u2_if_adb_screencap_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "android_autopilot.vision.capture_screencap_adb",
        lambda s: (_ for _ in ()).throw(RuntimeError("adb screencap error")),
    )
    monkeypatch.setattr(
        "android_autopilot.vision.dump_ui_tree_detailed",
        lambda *a, **kw: (_ for _ in ()).throw(HierarchyTimeoutError(3.0)),
    )

    class _FallbackDev:
        def __init__(self) -> None:
            self.shots = 0

        def screenshot(self):
            self.shots += 1
            return Image.new("RGB", (1080, 2400), (200, 100, 50))

    dev = _FallbackDev()
    res = observe_screen("LIVE2", dev, output_path=str(tmp_path / "fb.jpg"), sleep_fn=lambda _: None, dump_timeout=3.0)
    assert dev.shots == 1
    assert res["degraded"] is True
    assert res["error_code"] == "hierarchy_timeout"
    assert res["snapshot"]["capture_backend"] == "u2"


# ---------------------------------------------------------------------------
# 5. setup_device: prep --restore fallback metadata & unlock_device security
# ---------------------------------------------------------------------------
def test_prepare_device_restore_fallback_marks_metadata_and_recovers_ime(monkeypatch, tmp_path):
    monkeypatch.setattr("android_autopilot.setup_device._prep_state_file", lambda s: tmp_path / f"{s}.json")
    ime_calls: list[tuple[str, bool]] = []

    def _fake_restore_ime(serial: str, fallback_to_system_ime: bool = False):
        ime_calls.append((serial, fallback_to_system_ime))
        return "com.google.android.inputmethod.latin/.LatinIME" if fallback_to_system_ime else None

    monkeypatch.setattr("android_autopilot.setup_device.restore_original_ime", _fake_restore_ime)
    monkeypatch.setattr(
        "android_autopilot.setup_device.run_adb",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    res = prepare_device("DEV_FALLBACK", None, restore=True)
    assert res["ok"] is True
    assert res["restored_from_snapshot"] is False
    assert res["restored_from_fallback"] is True
    assert res["fallback_label"] == "restored_from_fallback(1.0)"
    assert res["checks"]["window_animation_scale"] == "restored_from_fallback(1.0)"
    assert res["checks"]["ime"] == "restored(com.google.android.inputmethod.latin/.LatinIME)"
    assert ime_calls == [("DEV_FALLBACK", True)]

    # With snapshot present: restored_from_fallback is False
    snap_file = tmp_path / "DEV_SNAP.json"
    snap_file.write_text(json.dumps({"window_animation_scale": "0.5", "stay_on_while_plugged_in": "0"}), encoding="utf-8")
    res_snap = prepare_device("DEV_SNAP", None, restore=True)
    assert res_snap["restored_from_snapshot"] is True
    assert res_snap["restored_from_fallback"] is False
    assert "fallback_label" not in res_snap


def test_unlock_device_already_unlocked_is_idempotent(monkeypatch):
    cmds: list[list[str]] = []

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        return SimpleNamespace(
            returncode=0,
            stdout="mWakefulness=Awake\nshowing=false\nCredentialType: PIN\ndeviceLocked=0\n",
            stderr="",
        )

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)
    res = unlock_device("DEV1", sleep_fn=lambda _: None)
    assert res["ok"] is True
    assert res["unlocked"] is True
    assert res["already_unlocked"] is True
    assert res["method"] == "already_unlocked"
    assert isinstance(res["elapsed_ms"], int) and res["elapsed_ms"] >= 0
    assert len(cmds) == 1  # Only the read-only state query!


def test_unlock_device_non_secure_delegates_to_dismiss(monkeypatch):
    monkeypatch.setattr(
        "android_autopilot.setup_device._query_keyguard_state",
        lambda s: {
            "wakefulness": "Asleep",
            "keyguard_showing": True,
            "credential_type": "NONE",
            "device_locked": False,
            "keyguard_secure": False,
        },
    )
    called: list[str] = []
    monkeypatch.setattr(
        "android_autopilot.setup_device.dismiss_non_secure_keyguard",
        lambda s, send_wakeup=True, sleep_fn=time.sleep: (
            called.append(s) or {"ok": True, "dismissed": True, "method": "swipe_up"}
        ),
    )

    res = unlock_device("DEV_SWIPE", sleep_fn=lambda _: None)
    assert called == ["DEV_SWIPE"]
    assert res["ok"] is True
    assert res["unlocked"] is True
    assert res["method"] == "swipe_up"
    assert res["keyguard_secure"] is False
    assert isinstance(res["elapsed_ms"], int) and res["elapsed_ms"] >= 0


def test_unlock_device_secure_validation_and_pattern_rejection(monkeypatch):
    def _mock_state(cred_type: str):
        monkeypatch.setattr(
            "android_autopilot.setup_device._query_keyguard_state",
            lambda s: {
                "wakefulness": "Awake",
                "keyguard_showing": True,
                "credential_type": cred_type,
                "device_locked": True,
                "keyguard_secure": True,
            },
        )

    _mock_state("PIN")
    # 1. No pin_env provided on PIN lock -> secure_lockscreen + elapsed_ms
    r_none = unlock_device("DEV_SEC", pin_env=None, sleep_fn=lambda _: None)
    assert r_none["ok"] is False
    assert r_none["unlocked"] is False
    assert r_none["reason"] == "secure_lockscreen"
    assert r_none["keyguard_secure"] is True
    assert isinstance(r_none["elapsed_ms"], int) and r_none["elapsed_ms"] >= 0

    # 2. Invalid env var name (e.g. accidental raw PIN) -> rejected & NOT echoed
    r_bad = unlock_device("DEV_SEC", pin_env="987654", sleep_fn=lambda _: None)
    assert r_bad["ok"] is False
    assert r_bad["reason"] == "pin_env_missing"
    assert "987654" not in json.dumps(r_bad)
    assert isinstance(r_bad["elapsed_ms"], int) and r_bad["elapsed_ms"] >= 0

    # 3. Missing env var
    monkeypatch.delenv("AAP_TEST_PIN_MISSING", raising=False)
    r_miss = unlock_device("DEV_SEC", pin_env="AAP_TEST_PIN_MISSING", sleep_fn=lambda _: None)
    assert r_miss["ok"] is False
    assert r_miss["reason"] == "pin_env_missing"
    assert isinstance(r_miss["elapsed_ms"], int) and r_miss["elapsed_ms"] >= 0

    # 4. Pattern lock refused IMMEDIATELY even without pin_env (no misleading --pin-env prompt)
    _mock_state("PATTERN")
    r_pat_no_env = unlock_device("DEV_SEC", pin_env=None, sleep_fn=lambda _: None)
    assert r_pat_no_env["ok"] is False
    assert r_pat_no_env["reason"] == "unsupported_credential_type"
    assert isinstance(r_pat_no_env["elapsed_ms"], int) and r_pat_no_env["elapsed_ms"] >= 0

    # 5. Pattern lock also refused when pin_env is set (and never leaks PIN)
    monkeypatch.setenv("AAP_TEST_PIN", "1357")
    r_pat = unlock_device("DEV_SEC", pin_env="AAP_TEST_PIN", sleep_fn=lambda _: None)
    assert r_pat["ok"] is False
    assert r_pat["reason"] == "unsupported_credential_type"
    assert "1357" not in json.dumps(r_pat)
    assert isinstance(r_pat["elapsed_ms"], int) and r_pat["elapsed_ms"] >= 0


def test_unlock_device_secure_pin_success_and_zero_leak(monkeypatch):
    secret_pin = "482916"
    monkeypatch.setenv("AAP_MY_SECRET_PIN", secret_pin)

    cmds: list[list[str]] = []
    queries = {"n": 0}

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        if len(args) >= 2 and "CredentialType:" in args[1]:
            queries["n"] += 1
            showing = "showing=true" if queries["n"] == 1 else "showing=false"
            return SimpleNamespace(
                returncode=0,
                stdout=f"mWakefulness=Asleep\n{showing}\nCredentialType: PIN\ndeviceLocked=1\n",
                stderr="",
            )
        if args == ["shell", "wm", "size"]:
            return SimpleNamespace(returncode=0, stdout="Physical size: 1080x2400\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)
    res = unlock_device("DEV_PIN", pin_env="AAP_MY_SECRET_PIN", sleep_fn=lambda _: None)
    assert res["ok"] is True
    assert res["unlocked"] is True
    assert res["already_unlocked"] is False
    assert res["method"] == "pin_env"
    assert isinstance(res["elapsed_ms"], int) and res["elapsed_ms"] >= 0
    # Secret PIN must NEVER appear in return payload
    assert secret_pin not in json.dumps(res)

    # Verify digits were injected via safe KEYCODE_0..KEYCODE_9 + single KEYCODE_ENTER
    keyevents = [c[3] for c in cmds if c[:3] == ["shell", "input", "keyevent"]]
    assert keyevents[0] == "KEYCODE_WAKEUP"
    assert keyevents[1:7] == [f"KEYCODE_{d}" for d in secret_pin]
    assert keyevents[7] == "KEYCODE_ENTER"
    assert keyevents.count("KEYCODE_ENTER") == 1


def test_unlock_device_secure_failure_never_retries_and_never_leaks(monkeypatch):
    secret_pwd = "S3cr3t;rm -rf /"
    monkeypatch.setenv("AAP_MY_SECRET_PWD", secret_pwd)

    cmds: list[list[str]] = []

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        if len(args) >= 2 and "CredentialType:" in args[1]:
            # Always stays locked to verify NO retries occur
            return SimpleNamespace(
                returncode=0,
                stdout="mWakefulness=Awake\nshowing=true\nCredentialType: PASSWORD\ndeviceLocked=1\n",
                stderr="",
            )
        if args == ["shell", "wm", "size"]:
            return SimpleNamespace(returncode=0, stdout="Physical size: 1080x2400\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)
    res = unlock_device("DEV_PWD", pin_env="AAP_MY_SECRET_PWD", sleep_fn=lambda _: None)
    assert res["ok"] is False
    assert res["unlocked"] is False
    assert res["method"] == "pin_env"
    assert res["reason"] == "unlock_failed"
    assert isinstance(res["elapsed_ms"], int) and res["elapsed_ms"] >= 0
    assert secret_pwd not in json.dumps(res)
    assert "S3cr3t" not in json.dumps(res)

    # Strictly 1 unlock attempt (1 input text + 1 KEYCODE_ENTER), zero retries!
    text_cmds = [c for c in cmds if c[:3] == ["shell", "input", "text"]]
    enter_cmds = [c for c in cmds if c == ["shell", "input", "keyevent", "KEYCODE_ENTER"]]
    assert len(text_cmds) == 1
    assert len(enter_cmds) == 1
    # Verify shell metacharacters are safely single-quoted by shlex.quote
    assert text_cmds[0][3].startswith("'") and text_cmds[0][3].endswith("'")
