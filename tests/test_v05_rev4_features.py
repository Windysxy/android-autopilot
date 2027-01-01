from __future__ import annotations

import collections
import io
import json
import os
import queue
import socket
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import click
import pytest
from click.testing import CliRunner
from PIL import Image

from android_autopilot import __version__
from android_autopilot.actions import (
    perform_click,
    perform_swipe,
    perform_type,
    scroll_to_element,
)
from android_autopilot.annotator import _draw_frame_overlays, annotate_recording
from android_autopilot.batch import BatchStep, parse_batch_steps, run_batch
from android_autopilot.cli import AGENT_CHEAT_SHEET, cli
from android_autopilot.daemon import (
    daemon_pid_path,
    daemon_socket_path,
    execute_daemon_exec,
)
from android_autopilot.device import (
    get_cached_fg_app,
    get_cached_window_size,
    invalidate_device_caches,
    set_cached_fg_app,
    set_cached_window_size,
)
from android_autopilot.diagnostics import (
    check_scrcpy_readiness,
    detect_u2_android17_push_issue,
)
from android_autopilot.entrypoint import (
    _collect_forwarded_env,
    _daemon_socket_path,
    extract_session_from_argv,
    normalize_session_name,
)
from android_autopilot.inspect import (
    parse_display_size_output,
    parse_top_activity_output,
)
from android_autopilot.stream import (
    FrameSlot,
    RecordManager,
    ScrcpyController,
    StreamManager,
    _record_state_path,
    discover_scrcpy_server,
    generate_scid,
    normalize_scid,
    parse_scrcpy_codec_meta_bytes,
)
from android_autopilot.ui_tree import (
    UiElement,
    cache_path_for,
    parse_hierarchy_with_meta,
    save_tree_cache,
)
from android_autopilot.vision import wait_until_stable


class _FakeControlSocket:
    """In-memory bidirectional socket stub exercising the real ScrcpyController wire protocol."""

    def __init__(self, *, fail_on_send_call: Optional[int] = None) -> None:
        self.sent_chunks: list[bytes] = []
        self.sent_all = bytearray()
        self._send_calls = 0
        self._fail_on_send_call = fail_on_send_call
        self._send_lock = threading.Lock()
        self._recv_queue: queue.Queue[Optional[bytes]] = queue.Queue()
        self._recv_buf = bytearray()
        self._timeout: Optional[float] = 0.5
        self.closed = False

    def setsockopt(self, *args: Any, **kwargs: Any) -> None:
        pass

    def settimeout(self, timeout: Optional[float]) -> None:
        self._timeout = timeout

    def feed_device_bytes(self, data: bytes) -> None:
        self._recv_queue.put(data)

    def sendall(self, data: bytes) -> None:
        with self._send_lock:
            if self.closed:
                raise OSError("Socket is closed")
            self._send_calls += 1
            if self._fail_on_send_call is not None and self._send_calls == self._fail_on_send_call:
                raise OSError("Simulated send failure")
            self.sent_chunks.append(bytes(data))
            self.sent_all.extend(data)

    def recv(self, n: int) -> bytes:
        if self._recv_buf:
            out = bytes(self._recv_buf[:n])
            del self._recv_buf[:n]
            return out
        if self.closed:
            return b""
        try:
            item = self._recv_queue.get(timeout=self._timeout if self._timeout is not None else 0.5)
        except queue.Empty as exc:
            raise socket.timeout("timed out") from exc
        if item is None:
            return b""
        self._recv_buf.extend(item)
        out = bytes(self._recv_buf[:n])
        del self._recv_buf[:n]
        return out

    def shutdown(self, how: int) -> None:
        self.closed = True
        self._recv_queue.put(None)

    def close(self) -> None:
        self.closed = True
        self._recv_queue.put(None)


def _jpeg_bytes(color: tuple[int, int, int] = (40, 80, 120), size: tuple[int, int] = (180, 320)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Bundled scrcpy-server-5.0.1.jar, LICENSE/NOTICE & discovery priority
# ---------------------------------------------------------------------------
def test_bundled_scrcpy_assets_and_discovery_priority(monkeypatch, tmp_path):
    assets_dir = Path(__file__).resolve().parent.parent / "src" / "android_autopilot" / "assets"
    jar_file = assets_dir / "scrcpy-server-5.0.1.jar"
    license_file = assets_dir / "LICENSE-APACHE-2.0"
    notice_file = assets_dir / "NOTICE"

    assert jar_file.is_file() and jar_file.stat().st_size > 100_000
    assert license_file.is_file() and "Apache License" in license_file.read_text(encoding="utf-8")
    assert notice_file.is_file() and "scrcpy" in notice_file.read_text(encoding="utf-8").lower()

    # Default prefers bundled scrcpy-server-5.0.1.jar over host PATH
    monkeypatch.delenv("AAP_SCRCPY_SERVER_JAR", raising=False)
    jar_path, version, caps = discover_scrcpy_server()
    assert jar_path is not None and Path(jar_path).resolve() == jar_file.resolve()
    assert version == "5.0.1"
    assert caps["control"] is True

    # AAP_SCRCPY_SERVER_JAR overrides bundled jar
    custom_jar = tmp_path / "scrcpy-server-5.2.0.jar"
    custom_jar.write_bytes(jar_file.read_bytes())
    monkeypatch.setenv("AAP_SCRCPY_SERVER_JAR", str(custom_jar))
    jar_override, ver_override, _ = discover_scrcpy_server()
    assert jar_override == str(custom_jar)
    assert ver_override == "5.2.0"


# ---------------------------------------------------------------------------
# 2. SCID 31-bit ceiling & scrcpy codec meta header (5.x 16B & 3.x 12B)
# ---------------------------------------------------------------------------
def test_scid_always_within_signed_31bit_range():
    for _ in range(200):
        scid = generate_scid()
        assert len(scid) == 8
        val = int(scid, 16)
        assert 0 <= val <= 0x7FFFFFFF

    assert normalize_scid("ffffffff") == "7fffffff"
    assert normalize_scid("80000001") == "00000001"
    assert normalize_scid(0xDEADBEEF) == "5eadbeef"
    assert int(normalize_scid("deadbeef"), 16) <= 0x7FFFFFFF


def test_parse_scrcpy_codec_meta_bytes_5x_and_legacy_3x():
    h264 = 0x68323634

    # scrcpy 5.x 16-byte header: (codec_id, flags, video_w, video_h)
    raw_5x = struct.pack(">IIII", h264, 0, 540, 1200)
    codec, flags, vw, vh, consumed = parse_scrcpy_codec_meta_bytes(raw_5x, major_version=5)
    assert (codec, flags, vw, vh, consumed) == (h264, 0, 540, 1200, 16)

    # Legacy scrcpy 3.x 12-byte header: (codec_id, video_w, video_h)
    raw_3x = struct.pack(">III", h264, 720, 1600)
    codec3, flags3, vw3, vh3, consumed3 = parse_scrcpy_codec_meta_bytes(raw_3x, major_version=3)
    assert (codec3, flags3, vw3, vh3, consumed3) == (h264, 0, 720, 1600, 12)

    with pytest.raises(ValueError):
        parse_scrcpy_codec_meta_bytes(struct.pack(">IIII", 0x12345678, 0, 540, 1200), major_version=5)


# ---------------------------------------------------------------------------
# 3. ScrcpyController: PositionMapper scaling/rotation, ACTION_CANCEL,
#    inject_text + MAX_TEXT_BYTES, set_clipboard_paste + ACK + 300ms restore
# ---------------------------------------------------------------------------
def test_scrcpy_controller_position_mapping_rotation_and_cancel():
    fake_sock = _FakeControlSocket()
    ctrl = ScrcpyController("CTRL_DEV", fake_sock, (540, 1200))  # type: ignore[arg-type]
    try:
        # Tap physical (540, 1200) on 1080x2400 -> video (270, 600) on 540x1200
        assert ctrl.tap(540, 1200, 1080, 2400, duration_ms=0) is True
        assert len(fake_sock.sent_chunks) == 2

        down = struct.unpack(">BBqiiHHHII", fake_sock.sent_chunks[0])
        up = struct.unpack(">BBqiiHHHII", fake_sock.sent_chunks[1])
        assert down[0] == ScrcpyController.TYPE_INJECT_TOUCH_EVENT
        assert down[1] == ScrcpyController.ACTION_DOWN
        assert (down[3], down[4], down[5], down[6]) == (270, 600, 540, 1200)
        assert up[1] == ScrcpyController.ACTION_UP
        assert (up[3], up[4], up[5], up[6]) == (270, 600, 540, 1200)

        # Rotate device -> video becomes 1200x540
        ctrl.update_video_size(1200, 540)
        assert ctrl.video_size == (1200, 540)
        fake_sock.sent_chunks.clear()
        assert ctrl.tap(1200, 540, 2400, 1080, duration_ms=0) is True
        rot_down = struct.unpack(">BBqiiHHHII", fake_sock.sent_chunks[0])
        assert (rot_down[3], rot_down[4], rot_down[5], rot_down[6]) == (600, 270, 1200, 540)
    finally:
        ctrl.close()

    # ACTION_CANCEL emitted when UP fails mid-gesture
    fail_sock = _FakeControlSocket(fail_on_send_call=2)
    ctrl_err = ScrcpyController("CTRL_ERR", fail_sock, (540, 1200))  # type: ignore[arg-type]
    try:
        ok = ctrl_err.tap(540, 1200, 1080, 2400, duration_ms=0)
        assert ok is False
        # Call 1 = DOWN, Call 2 = failed UP, Call 3 = ACTION_CANCEL recovery!
        assert len(fail_sock.sent_chunks) == 2
        cancel_pkt = struct.unpack(">BBqiiHHHII", fail_sock.sent_chunks[1])
        assert cancel_pkt[1] == ScrcpyController.ACTION_CANCEL
    finally:
        ctrl_err.close()

    # ACTION_CANCEL emitted on close() if a pointer is still active
    close_sock = _FakeControlSocket()
    ctrl_close = ScrcpyController("CTRL_CLS", close_sock, (540, 1200))  # type: ignore[arg-type]
    ctrl_close._active_pointers[0] = (100, 200, 540, 1200)
    ctrl_close.close()
    assert len(close_sock.sent_chunks) == 1
    assert struct.unpack(">BBqiiHHHII", close_sock.sent_chunks[0])[1] == ScrcpyController.ACTION_CANCEL


def test_scrcpy_controller_inject_text_and_clipboard_paste_ack_restore():
    fake_sock = _FakeControlSocket()
    ctrl = ScrcpyController("CTRL_TXT", fake_sock, (540, 1200))  # type: ignore[arg-type]
    try:
        # 1. inject_text valid ASCII
        assert ctrl.inject_text("hello") is True
        pkt = fake_sock.sent_chunks[-1]
        msg_type, length = struct.unpack(">BI", pkt[:5])
        assert msg_type == ScrcpyController.TYPE_INJECT_TEXT
        assert length == 5
        assert pkt[5:] == b"hello"

        # 2. MAX_TEXT_BYTES (>256 KiB) rejected immediately
        oversized = "a" * (ScrcpyController.MAX_TEXT_BYTES + 1)
        with pytest.raises(ValueError, match="MAX_TEXT_BYTES"):
            ctrl.inject_text(oversized)
        with pytest.raises(ValueError, match="MAX_TEXT_BYTES"):
            ctrl.set_clipboard_paste(oversized)

        # 3. set_clipboard_paste with clear=True, ACK_CLIPBOARD matching & 300ms delayed restore
        fake_sock.sent_chunks.clear()

        def _send_ack_soon() -> None:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                for ch in list(fake_sock.sent_chunks):
                    if ch and ch[0] == ScrcpyController.TYPE_SET_CLIPBOARD:
                        _, seq, paste_flag, _ = struct.unpack(">BQBI", ch[:14])
                        if paste_flag == 1:
                            ack = struct.pack(">BQ", ScrcpyController.DEVICE_MSG_TYPE_ACK_CLIPBOARD, seq)
                            fake_sock.feed_device_bytes(ack)
                            return
                time.sleep(0.01)

        ack_t = threading.Thread(target=_send_ack_soon, daemon=True)
        ack_t.start()

        res = ctrl.set_clipboard_paste(
            "你好世界",
            clear=True,
            restore_delay_s=0.30,
            backup_clipboard="previous_clip",
            ack_timeout_s=1.0,
        )
        ack_t.join(timeout=1.0)

        assert res["ok"] is True
        assert res["acked"] is True
        assert res["ack_ms"] is not None
        assert res["restore_scheduled"] is True

        # Verify Ctrl+A (keycode 29 with META_CTRL) and DEL (keycode 67) preceded SET_CLIPBOARD
        first_chunk = fake_sock.sent_chunks[0]
        kc_down = struct.unpack(">BBiii", first_chunk[:14])
        assert kc_down[0] == ScrcpyController.TYPE_INJECT_KEYCODE
        assert kc_down[2] == 29
        assert (kc_down[4] & 0x1000) != 0

        second_chunk = fake_sock.sent_chunks[1]
        del_down = struct.unpack(">BBiii", second_chunk[:14])
        assert del_down[2] == 67

        clip_chunk = fake_sock.sent_chunks[2]
        c_type, c_seq, c_paste, c_len = struct.unpack(">BQBI", clip_chunk[:14])
        assert c_type == ScrcpyController.TYPE_SET_CLIPBOARD
        assert c_paste == 1
        assert clip_chunk[14 : 14 + c_len].decode("utf-8") == "你好世界"

        # Wait for 300ms delayed restore packet (paste=0, backup text)
        deadline = time.monotonic() + 1.2
        restored = False
        while time.monotonic() < deadline:
            if len(fake_sock.sent_chunks) >= 4:
                r_chunk = fake_sock.sent_chunks[3]
                r_type, _, r_paste, r_len = struct.unpack(">BQBI", r_chunk[:14])
                if r_type == ScrcpyController.TYPE_SET_CLIPBOARD and r_paste == 0:
                    assert r_chunk[14 : 14 + r_len].decode("utf-8") == "previous_clip"
                    restored = True
                    break
            time.sleep(0.02)
        assert restored is True
    finally:
        ctrl.close()


# ---------------------------------------------------------------------------
# 4. FrameSlot.stream_alive + wait_until_stable static screen zero-fallback
# ---------------------------------------------------------------------------
def test_wait_until_stable_static_live_stream_converges_without_adb_fallback(monkeypatch):
    mgr = StreamManager()
    slot = FrameSlot()
    slot.set_stream_alive(True)
    slot.put(_jpeg_bytes((120, 120, 120)), screen_size=(1080, 2400))

    class _FakeWorker:
        def __init__(self) -> None:
            self.slot = slot

        def is_running(self) -> bool:
            return True

    mgr._workers["STATIC_DEV"] = _FakeWorker()  # type: ignore[assignment]
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: mgr)
    monkeypatch.setattr(
        "android_autopilot.vision.capture_screencap_adb",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Must NOT fall back to adb_screencap while stream_alive=True")),
    )
    # Force wait_next to return None immediately (simulating zero new H.264 frames on static screen)
    monkeypatch.setattr(slot, "wait_next", lambda after_seq, timeout_s: None)

    res = wait_until_stable("STATIC_DEV", d=None, max_ms=500, mad_threshold=1.5)
    assert res["ok"] is True
    assert res["stable"] is True
    assert res["final_mad"] == 0.0
    assert res["source"] == "stream_slot"
    assert res["frames_checked"] == 1


# ---------------------------------------------------------------------------
# 5. -S / --session isolation across entrypoint, cli, daemon, ui_tree & stream
# ---------------------------------------------------------------------------
def test_session_isolation_across_entrypoint_daemon_cli_tree_and_record(monkeypatch):
    monkeypatch.delenv("AAP_DAEMON_SOCKET", raising=False)
    monkeypatch.delenv("AAP_SESSION", raising=False)

    # Normalization rules
    assert normalize_session_name("  work_1-test!@#  ") == "work_1-test"
    assert len(normalize_session_name("a" * 50)) == 32
    assert normalize_session_name("") == ""

    # Default (no session) keeps existing paths 100% unchanged
    default_ep_sock = _daemon_socket_path("")
    default_dm_sock = daemon_socket_path()
    assert default_ep_sock == default_dm_sock
    assert default_dm_sock.endswith(f"android-autopilot-daemon-{os.getuid()}.sock")
    assert daemon_pid_path() == f"{default_dm_sock}.pid"

    # Named session isolates daemon socket, pid, ui_tree cache, and record state
    sess_ep_sock = _daemon_socket_path("agent_alpha")
    sess_dm_sock = daemon_socket_path("agent_alpha")
    assert sess_ep_sock == sess_dm_sock
    assert sess_dm_sock.endswith(f"android-autopilot-daemon-{os.getuid()}-agent_alpha.sock")
    assert sess_dm_sock != default_dm_sock
    assert daemon_pid_path("agent_alpha") == f"{sess_dm_sock}.pid"

    assert extract_session_from_argv(["-S", "agent_alpha", "tree", "-i"]) == "agent_alpha"
    assert extract_session_from_argv(["--session=agent-beta", "click", "--xy", "1,2"]) == "agent-beta"
    assert extract_session_from_argv(["tree", "-S", "ignored_after_cmd"]) == ""

    fwd = _collect_forwarded_env(session="agent_alpha")
    assert fwd["AAP_SESSION"] == "agent_alpha"

    # ui_tree cache path & record state path isolation
    assert cache_path_for("SER1", session="").name == "SER1-last-tree.json"
    assert cache_path_for("SER1", session="agent_alpha").name == "SER1-agent_alpha-last-tree.json"
    assert _record_state_path("SER1", session="").name == "SER1.json"
    assert _record_state_path("SER1", session="agent_alpha").name == "SER1-agent_alpha.json"

    # CLI -S propagates to daemon_status(session=...) and restores env cleanly after invocation
    seen_sessions: list[Optional[str]] = []
    monkeypatch.setattr(
        "android_autopilot.daemon.daemon_status",
        lambda session=None, **kw: (
            seen_sessions.append(session)
            or {"ok": True, "running": False, "socket": daemon_socket_path(session)}
        ),
    )
    runner = CliRunner()
    r = runner.invoke(cli, ["-S", "qa_team", "daemon", "status"])
    assert r.exit_code == 0, r.output
    assert seen_sessions == ["qa_team"]
    assert "AAP_SESSION" not in os.environ


# ---------------------------------------------------------------------------
# 6. Multi-display isolation: ui_tree XML, inspect top_activity & display_size, device caches
# ---------------------------------------------------------------------------
def test_multidisplay_xml_inspect_and_device_cache_isolation():
    xml = (
        '<hierarchy rotation="0">'
        '  <node index="0" display-id="0" package="com.main" class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">'
        '    <node index="0" display-id="0" text="MainBtn" clickable="true" enabled="true" package="com.main" class="android.widget.Button" bounds="[100,100][400,220]" />'
        "  </node>"
        '  <node index="1" display-id="11" package="com.ext" class="android.widget.FrameLayout" bounds="[0,0][1920,1080]">'
        '    <node index="0" display-id="11" text="ExtBtn" clickable="true" enabled="true" package="com.ext" class="android.widget.Button" bounds="[200,200][500,320]" />'
        "  </node>"
        "</hierarchy>"
    )
    elems_d0, meta_d0 = parse_hierarchy_with_meta(xml, display_id=0, screen_size=(1080, 2400))
    assert [e.text for e in elems_d0] == ["MainBtn"]
    assert meta_d0["display_filtered"] == 2

    elems_d11, meta_d11 = parse_hierarchy_with_meta(xml, display_id=11, screen_size=(1920, 1080))
    assert [e.text for e in elems_d11] == ["ExtBtn"]
    assert meta_d11["display_filtered"] == 2

    # Android 17 dumpsys activity activities lists Display #11 BEFORE Display #0
    dumpsys_act = """
  Display #11 (activities from top to bottom):
    topResumedActivity=ActivityRecord{aaaa u0 com.ext.desk/.DeskActivity t99}
  Display #0 (activities from top to bottom):
    topResumedActivity=ActivityRecord{bbbb u0 com.main.app/.HomeActivity t12}
"""
    assert parse_top_activity_output(dumpsys_act, display_id=0) == {
        "package": "com.main.app",
        "activity": "com.main.app.HomeActivity",
    }
    assert parse_top_activity_output(dumpsys_act, display_id=11) == {
        "package": "com.ext.desk",
        "activity": "com.ext.desk.DeskActivity",
    }

    # parse_display_size_output strictly picks requested display_id (never falls back to Display 0)
    win_displays = """
  Display: mDisplayId=0
    init=1080x2400 440dpi cur=1080x2400 app=1080x2400
  Display: mDisplayId=11
    init=1920x1080 240dpi cur=1920x1080 app=1920x1080
"""
    assert parse_display_size_output(win_displays, 0) == (1080, 2400)
    assert parse_display_size_output(win_displays, 11) == (1920, 1080)
    assert parse_display_size_output(win_displays, 99) == (0, 0)

    # device.py (serial, display_id) cache isolation
    invalidate_device_caches("MD_DEV")
    set_cached_window_size("MD_DEV", (1080, 2400), display_id=0)
    set_cached_window_size("MD_DEV", (1920, 1080), display_id=11)
    assert get_cached_window_size("MD_DEV", display_id=0) == (1080, 2400)
    assert get_cached_window_size("MD_DEV", display_id=11) == (1920, 1080)

    set_cached_fg_app("MD_DEV", "com.main.app", display_id=0)
    set_cached_fg_app("MD_DEV", "com.ext.desk", display_id=11)
    assert get_cached_fg_app("MD_DEV", display_id=0) == "com.main.app"
    assert get_cached_fg_app("MD_DEV", display_id=11) == "com.ext.desk"
    invalidate_device_caches("MD_DEV")


# ---------------------------------------------------------------------------
# 7. diagnostics.py: Android 17 u2 >= 3.17.0 push error & check_scrcpy_readiness
# ---------------------------------------------------------------------------
def test_diagnostics_android17_u2_compat_and_scrcpy_readiness(monkeypatch):
    diag = detect_u2_android17_push_issue(
        sdk=36,
        u2_version="3.17.0",
        error_text="RuntimeError: Failed to push u2dir/u2.apk to device",
    )
    assert diag is not None
    assert diag["code"] == "u2_android17_incompatible"
    assert "<3.17.0" in diag["hint"]

    # Older Android API (<36) should not trigger Android 17 issue
    assert detect_u2_android17_push_issue(sdk=34, u2_version="3.17.0", error_text="u2dir/u2.apk") is None

    monkeypatch.delenv("AAP_SCRCPY_SERVER_JAR", raising=False)
    readiness = check_scrcpy_readiness()
    assert readiness["ok"] is True
    assert readiness["scrcpy_control_ready"] is True
    assert readiness["source"] == "bundled"
    assert readiness["version"] == "5.0.1"


# ---------------------------------------------------------------------------
# 8. batch.py structured `fallbacks` step execution
# ---------------------------------------------------------------------------
def test_batch_structured_fallbacks_primary_fails_fallback_succeeds():
    @click.group()
    @click.option("-s", "--serial", default=None)
    @click.option("--json", "as_json", is_flag=True)
    @click.option("--timeout-scale", type=float, default=1.0)
    @click.option("--no-daemon", is_flag=True)
    def dummy_cli(serial, as_json, timeout_scale, no_daemon):
        pass

    @dummy_cli.command()
    @click.option("--label", default=None)
    @click.option("--xy", default=None)
    def click_op(label, xy):
        if label == "MissingBtn":
            raise RuntimeError("Target element not found")
        click.echo(f"clicked:{label or xy}")

    dummy_cli.add_command(click_op, name="click")

    raw_json = json.dumps(
        [
            {
                "cmd": "click",
                "label": "MissingBtn",
                "fallbacks": [
                    {"xy": [540, 1200]},
                ],
            }
        ]
    )
    steps = parse_batch_steps(commands_text=raw_json)
    assert isinstance(steps[0], BatchStep)
    assert steps[0] == ["click", "--label", "MissingBtn"]
    assert steps[0].fallbacks == [["click", "--xy", "540,1200"]]

    res = run_batch(dummy_cli, steps=steps, serial="FB_DEV", capture_top_app_on_error=False)
    assert res["ok"] is True
    assert res["steps_passed"] == 1
    entry = res["results"][0]
    assert entry["ok"] is True
    assert entry["fallback_used"] == 0
    assert entry["executed_cmd"] == ["click", "--xy", "540,1200"]
    assert "clicked:540,1200" in entry["output"]


# ---------------------------------------------------------------------------
# 9. actions.py: ScrcpyController fast path + _adb_tap fallback (never d.click)
#    + 4-tier perform_type + perform_swipe + telemetry
# ---------------------------------------------------------------------------
def test_actions_click_and_scroll_to_route_to_scrcpy_then_adb_never_u2_click(monkeypatch):
    mgr = StreamManager()
    events: list[tuple[str, Any]] = []
    rec_events: list[dict[str, Any]] = []

    class _FakeCtrl:
        is_alive = True
        video_size = (540, 1200)

        def __init__(self, succeed: bool = True) -> None:
            self._succeed = succeed

        def tap(self, x: int, y: int, pw: int, ph: int, duration_ms: int = 10) -> bool:
            events.append(("ctrl.tap", (x, y, pw, ph)))
            return self._succeed

        def long_press(self, x: int, y: int, pw: int, ph: int, duration_ms: int = 650) -> bool:
            events.append(("ctrl.long_press", (x, y, pw, ph)))
            return self._succeed

        def swipe(self, x1: int, y1: int, x2: int, y2: int, pw: int, ph: int, duration_ms: int = 250, steps: int = 12) -> bool:
            events.append(("ctrl.swipe", (x1, y1, x2, y2, pw, ph, duration_ms)))
            return self._succeed

    ctrl_box = {"ctrl": _FakeCtrl(succeed=True)}

    class _FakeWorker:
        def is_running(self) -> bool:
            return True

        def get_controller(self):
            return ctrl_box["ctrl"]

    mgr._workers["ACT_DEV"] = _FakeWorker()  # type: ignore[assignment]
    set_cached_window_size("ACT_DEV", (1080, 2400), display_id=0)
    monkeypatch.setattr("android_autopilot.stream.get_stream_manager", lambda: mgr)
    monkeypatch.setattr(
        "android_autopilot.actions._adb_tap",
        lambda serial, x, y, long_press=False: events.append(("adb_tap", (x, y, long_press))),
    )
    monkeypatch.setattr(
        "android_autopilot.stream.get_record_manager",
        lambda: SimpleNamespace(record_action_event=lambda s, ev: rec_events.append(ev)),
    )

    # 1. --xy with d=None routes to ScrcpyController
    r_xy = perform_click("ACT_DEV", None, xy=(300, 600))
    assert r_xy["ok"] is True
    assert r_xy["input_backend"] == "scrcpy_control"
    assert events[-1] == ("ctrl.tap", (300, 600, 1080, 2400))

    # 2. --index with d=None routes to ScrcpyController
    elem = UiElement(
        index=1,
        role="button",
        resource_id="pkg:id/ok",
        text="Confirm",
        content_desc="",
        package="pkg",
        class_name="android.widget.Button",
        bounds=[100, 200, 300, 400],
        center=[200, 300],
        clickable=True,
        long_clickable=False,
        scrollable=False,
        checkable=False,
        checked=False,
        editable=False,
        enabled=True,
        focused=False,
        label="Confirm",
    )
    save_tree_cache("ACT_DEV", [elem])
    r_idx = perform_click("ACT_DEV", None, index=1, long_press=True)
    assert r_idx["ok"] is True
    assert r_idx["input_backend"] == "scrcpy_control"
    assert events[-1] == ("ctrl.long_press", (200, 300, 1080, 2400))

    # 3. Semantic click & scroll_to_element --click NEVER call d.click()
    class _StrictDevice:
        def window_size(self):
            return (1080, 2400)

        def click(self, *a, **kw):
            raise AssertionError("d.click() must NEVER be called!")

        def dump_hierarchy(self, compressed=False):
            return '<hierarchy><node text="Save" clickable="true" bounds="[400,800][600,900]"/></hierarchy>'

        def __call__(self, **kwargs):
            return SimpleNamespace(
                exists=True,
                info={"clickable": True, "bounds": {"left": 400, "top": 800, "right": 600, "bottom": 900}},
            )

    monkeypatch.setattr("android_autopilot.actions.get_cached_anim_scale", lambda s: 0.0)
    r_sem = perform_click("ACT_DEV", _StrictDevice(), text="Save")
    assert r_sem["ok"] is True
    assert r_sem["input_backend"] == "scrcpy_control"
    assert events[-1] == ("ctrl.tap", (500, 850, 1080, 2400))

    r_scroll = scroll_to_element(_StrictDevice(), text="Save", click_found=True, serial="ACT_DEV", sleep_fn=lambda _: None)
    assert r_scroll["ok"] is True and r_scroll["clicked"] is True
    assert events[-1] == ("ctrl.tap", (500, 850, 1080, 2400))

    # 4. Swipe routes to ScrcpyController
    r_swipe = perform_swipe(None, serial="ACT_DEV", from_xy=(500, 1800), to_xy=(500, 600), duration_ms=200)
    assert r_swipe["ok"] is True
    assert r_swipe["input_backend"] == "scrcpy_control"
    assert events[-1] == ("ctrl.swipe", (500, 1800, 500, 600, 1080, 2400, 200))

    # 5. Controller failure falls back cleanly to _adb_tap (never d.click())
    ctrl_box["ctrl"] = _FakeCtrl(succeed=False)
    r_fb = perform_click("ACT_DEV", _StrictDevice(), text="Save")
    assert r_fb["ok"] is True
    assert r_fb["input_backend"] == "adb_input"
    assert events[-1] == ("adb_tap", (500, 850, False))

    # 6. Action telemetry emitted for click & swipe
    assert any(ev["cmd"] == "click" and ev["status"] == "ok" for ev in rec_events)
    assert any(ev["cmd"] == "swipe" and ev["from_xy"] == [500, 1800] for ev in rec_events)

    # 7. Guard-blocked click ALSO emits action telemetry (guard_fg_app_changed)
    monkeypatch.setattr(
        "android_autopilot.actions.get_top_activity",
        lambda s: {"package": "com.other.popup", "activity": "com.other.popup.Ad"},
    )
    r_blk = perform_click("ACT_DEV", None, xy=(300, 600), guard_pkg="com.expected.app")
    assert r_blk["ok"] is False and r_blk["error_code"] == "guard_fg_app_changed"
    assert any(ev["cmd"] == "click" and ev["status"] == "guard_fg_app_changed" and ev["blocked"] is True for ev in rec_events)
    invalidate_device_caches("ACT_DEV")


def test_actions_4tier_perform_type_scrcpy_inject_and_clipboard_paste(monkeypatch):
    mgr = StreamManager()
    calls: list[tuple[str, Any]] = []

    class _FakeCtrl:
        is_alive = True
        last_device_clipboard = "saved_clip"

        def inject_text(self, text: str) -> bool:
            calls.append(("inject_text", text))
            return True

        def set_clipboard_paste(
            self,
            text: str,
            clear: bool = False,
            restore_delay_s: float = 0.30,
            backup_clipboard: Optional[str] = None,
        ) -> dict[str, Any]:
            calls.append(("set_clipboard_paste", (text, clear, restore_delay_s, backup_clipboard)))
            return {"ok": True, "acked": True, "ack_ms": 14.2, "seq": 1, "bytes": len(text.encode()), "restore_scheduled": True}

    ctrl = _FakeCtrl()

    class _FakeWorker:
        def is_running(self) -> bool:
            return True

        def get_controller(self):
            return ctrl

    mgr._workers["TYP_DEV"] = _FakeWorker()  # type: ignore[assignment]
    monkeypatch.setattr("android_autopilot.stream.get_stream_manager", lambda: mgr)
    monkeypatch.setattr(
        "android_autopilot.actions.run_adb",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should not invoke adb input when ScrcpyController succeeds")),
    )

    # Tier 1: pure safe ASCII -> scrcpy_inject_text
    r_ascii = perform_type("TYP_DEV", None, content="hello 123")
    assert r_ascii["ok"] is True
    assert r_ascii["method"] == "scrcpy_inject_text"
    assert r_ascii["ascii_fast_path"] is True
    assert calls[-1] == ("inject_text", "hello 123")

    # Tier 3: Unicode when set_text unavailable (e.g. Compose / WebView / d=None) -> scrcpy_clipboard_paste
    class _NoSetTextDev:
        clipboard = "u2_clip"

        def __call__(self, **kwargs):
            return SimpleNamespace(exists=False, count=0)

        def send_keys(self, *a, **kw):
            raise AssertionError("Should not fall back to AdbKeyboard when scrcpy clipboard paste succeeds")

    r_uni = perform_type("TYP_DEV", _NoSetTextDev(), content="中文搜索", clear=True)
    assert r_uni["ok"] is True
    assert r_uni["method"] == "scrcpy_clipboard_paste"
    assert r_uni["scrcpy_clipboard_paste"] is True
    assert r_uni["ack_ms"] == 14.2
    assert calls[-1] == ("set_clipboard_paste", ("中文搜索", True, 0.30, "saved_clip"))


# ---------------------------------------------------------------------------
# 10. annotator.py + daemon.py out-of-exec_lock `record stop` annotation handoff
# ---------------------------------------------------------------------------
def test_daemon_record_stop_runs_offline_annotation_outside_exec_lock(monkeypatch, tmp_path):
    dummy_mp4 = tmp_path / "demo.mp4"
    dummy_mp4.write_bytes(b"fake-mp4-data")

    exec_lock = threading.Lock()
    lock_state_during_annotate: list[bool] = []
    seen_job: dict[str, Any] = {}

    class _FakeRecMgr:
        def stop_recording_split(self, serial: str, analyze=None, annotate=None):
            payload = {
                "ok": True,
                "serial": serial,
                "recording": False,
                "mode": "stream_tee",
                "path": str(dummy_mp4),
                "bytes": 13,
                "duration_ms": 420.0,
                "analysis": {
                    "frames_analyzed": 12,
                    "transitions_count": 1,
                    "flash_count": 0,
                    "black_frame_count": 0,
                    "white_frame_count": 0,
                },
            }
            job = {
                "raw_mp4": str(dummy_mp4),
                "out_mp4": None,
                "written_frames": [{"idx": 0, "frame_id": "frm_000001_aaaaaa", "ts": 100.0}],
                "action_events": [{"cmd": "click", "xy": [540, 1200], "status": "ok", "ts": 100.0}],
                "temporal_anomalies": [],
                "fps": 15,
                "screen_size": (1080, 2400),
            }
            return payload, job

    def _fake_annotate(**job):
        # CRITICAL INVARIANT: exec_lock MUST be released before offline Pillow+ffmpeg runs!
        lock_state_during_annotate.append(exec_lock.locked())
        seen_job.update(job)
        return {
            "ok": True,
            "raw_path": job["raw_mp4"],
            "path": job["raw_mp4"],
            "frames_total": 12,
            "frames_annotated": 7,
            "events_mapped": 1,
            "anomalies_mapped": 0,
            "bytes": 98765,
            "elapsed_ms": 45.2,
        }

    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "ANN_DEV")
    monkeypatch.setattr("android_autopilot.stream.get_record_manager", lambda: _FakeRecMgr())
    monkeypatch.setattr("android_autopilot.annotator.annotate_recording", _fake_annotate)

    # JSON output mode
    resp_json = execute_daemon_exec(
        argv=["--json", "record", "stop"],
        env_overrides={},
        cwd=None,
        exec_lock=exec_lock,
    )
    assert resp_json["ok"] is True
    assert resp_json["exit_code"] == 0
    assert lock_state_during_annotate == [False]
    data = json.loads(resp_json["stdout"])
    assert data["annotated"] is True
    assert data["bytes"] == 98765
    assert data["annotation"]["frames_annotated"] == 7
    assert seen_job["fps"] == 15

    # Human text output mode includes annotated_frames and elapsed_ms
    resp_text = execute_daemon_exec(
        argv=["record", "stop"],
        env_overrides={},
        cwd=None,
        exec_lock=exec_lock,
    )
    assert resp_text["ok"] is True
    assert lock_state_during_annotate == [False, False]
    assert "annotated_frames=7" in resp_text["stdout"]
    assert "45.2 ms" in resp_text["stdout"]


def test_annotator_overlay_drawing_and_graceful_missing_file(tmp_path):
    # Overlay rendering draws ripples, bounds, guard ROI, and anomaly badge cleanly onto a frame
    from PIL import ImageFont

    img = Image.new("RGB", (360, 640), (20, 20, 20))
    before_bytes = img.tobytes()
    font = ImageFont.load_default()
    out = _draw_frame_overlays(
        img,
        active_events=[
            (
                {
                    "cmd": "click",
                    "status": "guard_roi_changed",
                    "error_code": "guard_roi_changed",
                    "blocked": True,
                    "xy": [540, 1200],
                    "bounds": [400, 1100, 680, 1300],
                    "guard_roi": [450, 1110, 630, 1290],
                    "index": 3,
                    "label": "Pay",
                },
                0.5,
            )
        ],
        active_anomalies=[({"type": "flash", "frame": 4}, True)],
        sx=360 / 1080.0,
        sy=640 / 2400.0,
        font_small=font,
        font_banner=font,
    )
    assert out.tobytes() != before_bytes

    # Non-destructive failure when input MP4 is missing
    missing_res = annotate_recording(
        str(tmp_path / "does_not_exist.mp4"),
        None,
        written_frames=[],
        action_events=[],
    )
    assert missing_res["ok"] is False
    assert "missing" in missing_res["error"].lower()


def test_cli_daemon_status_shows_control_ready_and_agent_help_updated(monkeypatch):
    monkeypatch.setattr(
        "android_autopilot.daemon.daemon_status",
        lambda *a, **kw: {
            "ok": True,
            "running": True,
            "pid": 2222,
            "uptime_sec": 5.0,
            "requests_served": 1,
            "cached_devices": ["DEV1"],
            "streams": {"DEV1": {"backend": "scrcpy_server", "control_ready": True}},
            "recordings": {},
            "socket": "/tmp/aap.sock",
        },
    )
    runner = CliRunner()
    r = runner.invoke(cli, ["daemon", "status"])
    assert r.exit_code == 0, r.output
    assert "control_ready=True" in r.output

    lines = [ln for ln in AGENT_CHEAT_SHEET.splitlines() if ln.strip()]
    assert len(lines) < 20
    assert "-S SESSION" in AGENT_CHEAT_SHEET
    assert "--annotate" in AGENT_CHEAT_SHEET
    assert "AAP_SESSION" in AGENT_CHEAT_SHEET
    assert __version__ == "0.5.0"
