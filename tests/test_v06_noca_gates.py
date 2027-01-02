from __future__ import annotations

import io
import json
import os
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from PIL import Image, ImageDraw

from android_autopilot import __version__
from android_autopilot.actions import (
    dump_ui_tree_detailed,
    open_target,
    perform_click,
    perform_swipe,
    perform_type,
    perform_verify,
    press_key,
    scroll_to_element,
)
from android_autopilot.annotator import _is_blocked_event
from android_autopilot.batch import parse_batch_steps, run_batch
from android_autopilot.cli import AGENT_CHEAT_SHEET, cli
from android_autopilot.daemon import (
    _execute_cli_argv,
    _probe_peer_alive,
    execute_daemon_exec,
    send_daemon_request,
    start_daemon,
)
from android_autopilot.device import set_cached_window_size
from android_autopilot.entrypoint import (
    _collect_forwarded_env,
    _is_readonly_argv,
    _should_use_daemon,
    _try_daemon_exec,
)
from android_autopilot.inspect import (
    clear_verify_checkpoints,
    collect_crash_evidence,
    parse_epoch_logcat_crashes,
)
from android_autopilot.policy import (
    DaemonPolicy,
    load_policy,
    reset_active_policy,
    set_active_policy,
)
from android_autopilot.stream import FrameSlot, RecordManager, RecordSession, StreamManager
from android_autopilot.ui_tree import (
    UiElement,
    clear_state_ring,
    get_state_snapshot,
    save_tree_cache,
)
from android_autopilot.vision import (
    clear_ref_meta_cache,
    get_latest_ref_meta,
    save_ref_meta,
)
from android_autopilot.visual_ops import TemporalAnalyzer, frame_fingerprint


def _jpeg_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _scene_img(top_color: tuple[int, int, int], btn_color: tuple[int, int, int], size=(540, 1200)) -> Image.Image:
    im = Image.new("RGB", size, (240, 240, 240))
    draw = ImageDraw.Draw(im)
    w, h = size
    draw.rectangle([0, 0, w, int(h * 0.65)], fill=top_color)
    draw.rectangle([int(w * 0.2), int(h * 0.78), int(w * 0.8), int(h * 0.92)], fill=btn_color)
    return im


def _sample_xml(
    pkg: str = "com.example.shop",
    btn_text: str = "Continue",
    btn_id: str = "com.example.shop:id/btn_ok",
    bounds: str = "[200,1800][880,2000]",
    extra_nodes: str = "",
) -> str:
    return f"""<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="{pkg}"
        content-desc="" checkable="false" checked="false" clickable="false" enabled="true"
        focusable="false" focused="false" scrollable="false" long-clickable="false"
        bounds="[0,0][1080,2400]">
    <node index="0" text="{btn_text}" resource-id="{btn_id}" class="android.widget.Button"
          package="{pkg}" content-desc="" checkable="false" checked="false" clickable="true"
          enabled="true" focusable="true" focused="false" scrollable="false" long-clickable="false"
          bounds="{bounds}" />
    {extra_nodes}
  </node>
</hierarchy>"""


class _FakeDevice:
    def __init__(self, xml: str, serial: str = "DEV1", size: tuple[int, int] = (1080, 2400)) -> None:
        self.xml = xml
        self.serial = serial
        self._size = size
        self.app_started: list[str] = []

    def dump_hierarchy(self, compressed: bool = False, max_depth: int | None = None) -> str:
        return self.xml

    def window_size(self) -> tuple[int, int]:
        return self._size

    def app_start(self, pkg: str) -> None:
        self.app_started.append(pkg)


@pytest.fixture(autouse=True)
def _clean_v06_globals():
    reset_active_policy()
    clear_state_ring()
    clear_ref_meta_cache()
    clear_verify_checkpoints()
    yield
    reset_active_policy()
    clear_state_ring()
    clear_ref_meta_cache()
    clear_verify_checkpoints()


# ===========================================================================
# P0 TESTS: protocol v2 handshake, no replay on uncertain write, non-TTY batch,
#           policy env isolation, batch text+JSON hard abort, perform_type fix
# ===========================================================================


class _MockClientSocket:
    def __init__(self, chunks: list[bytes], raise_after: BaseException | None = None) -> None:
        self._chunks = list(chunks)
        self._raise_after = raise_after
        self.sent: list[bytes] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def settimeout(self, t: float) -> None:
        pass

    def connect(self, path: str) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, n: int) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        if self._raise_after is not None:
            raise self._raise_after
        return b""


def test_p0_protocol_v2_handshake_and_v1_compat(monkeypatch, capsys):
    # 1. protocol v2 two-phase dispatched + done
    sock_v2 = _MockClientSocket(
        [
            b'{"phase":"dispatched"}\n',
            b'{"phase":"done","ok":true,"exit_code":0,"stdout":"Clicked [500,800]\\n","stderr":""}\n',
        ]
    )
    monkeypatch.setattr("android_autopilot.entrypoint.socket.socket", lambda *a, **kw: sock_v2)
    rc = _try_daemon_exec(["click", "--xy", "500,800"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Clicked [500,800]" in out
    sent_req = json.loads(sock_v2.sent[0].decode("utf-8"))
    assert sent_req["protocol"] == 2

    # 2. v1 single-line backward compatibility on entrypoint
    sock_v1 = _MockClientSocket([b'{"ok":true,"exit_code":0,"stdout":"V1_OK\\n","stderr":""}\n'])
    monkeypatch.setattr("android_autopilot.entrypoint.socket.socket", lambda *a, **kw: sock_v1)
    rc_v1 = _try_daemon_exec(["tree"])
    assert rc_v1 == 0
    assert "V1_OK" in capsys.readouterr().out

    # 3. send_daemon_request skips intermediate phase=="dispatched" frame cleanly
    sock_send = _MockClientSocket(
        [
            b'{"phase":"dispatched"}\n{"phase":"done","ok":true,"exit_code":0,"stdout":"DONE"}\n',
        ]
    )
    monkeypatch.setattr("android_autopilot.daemon.socket.socket", lambda *a, **kw: sock_send)
    resp = send_daemon_request({"action": "exec", "protocol": 2, "argv": ["tree"]}, socket_path="/tmp/fake.sock")
    assert resp["ok"] is True
    assert resp["stdout"] == "DONE"


def test_p0_post_dispatch_disconnect_blocks_write_replay_and_allows_readonly_or_predispatch(monkeypatch, capsys):
    # 1. Write command EOF AFTER dispatched -> exit 2 + uncertain_action_outcome (text mode)
    sock_eof = _MockClientSocket([b'{"phase":"dispatched"}\n'])
    monkeypatch.setattr("android_autopilot.entrypoint.socket.socket", lambda *a, **kw: sock_eof)
    rc_txt = _try_daemon_exec(["click", "--xy", "100,200"])
    assert rc_txt == 2
    out_txt = capsys.readouterr().out
    assert out_txt.startswith("[BLOCKED] uncertain_action_outcome:")

    # 2. Write command timeout AFTER dispatched -> exit 2 + JSON payload
    sock_to = _MockClientSocket([b'{"phase":"dispatched"}\n'], raise_after=socket.timeout("timed out"))
    monkeypatch.setattr("android_autopilot.entrypoint.socket.socket", lambda *a, **kw: sock_to)
    rc_json = _try_daemon_exec(["--json", "record", "stop"])
    assert rc_json == 2
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert data["blocked"] is True
    assert data["error_code"] == "uncertain_action_outcome"

    # 3. Pre-dispatch EOF on write command -> None (safe fallback)
    sock_pre = _MockClientSocket([])
    monkeypatch.setattr("android_autopilot.entrypoint.socket.socket", lambda *a, **kw: sock_pre)
    assert _try_daemon_exec(["click", "--xy", "100,200"]) is None

    # 4. Post-dispatch EOF on read-only command (`tree`, `record status`, `verify`, `wait`) -> None (safe fallback)
    for ro_argv in (["tree"], ["verify", "--pkg", "com.a"], ["wait", "--text", "ok"], ["record", "status"], ["record", "analyze", "a.mp4"]):
        sock_ro = _MockClientSocket([b'{"phase":"dispatched"}\n'])
        monkeypatch.setattr("android_autopilot.entrypoint.socket.socket", lambda *a, **kw: sock_ro)
        assert _is_readonly_argv(ro_argv) is True
        assert _try_daemon_exec(ro_argv) is None

    for wr_argv in (["click", "--xy", "1,2"], ["type", "hi"], ["record", "start"], ["record", "stop"], ["batch", "-c", "tree"]):
        assert _is_readonly_argv(wr_argv) is False


def test_p0_probe_peer_alive_and_queued_ghost_abort():
    # Fake socket simulating live client (BlockingIOError on MSG_PEEK|MSG_DONTWAIT) vs closed client (b"")
    class _AlivePeer:
        def gettimeout(self):
            return 30.0

        def settimeout(self, t):
            pass

        def recv(self, n, flags=0):
            raise BlockingIOError("would block")

    class _DeadPeer:
        def gettimeout(self):
            return 30.0

        def settimeout(self, t):
            pass

        def recv(self, n, flags=0):
            return b""

    assert _probe_peer_alive(_AlivePeer()) is True  # type: ignore[arg-type]
    assert _probe_peer_alive(_DeadPeer()) is False  # type: ignore[arg-type]

    # When on_dispatched returns False after acquiring exec_lock, _execute_cli_argv MUST NOT run!
    lock = threading.Lock()
    executed = {"n": 0}
    res = execute_daemon_exec(
        argv=["devices"],
        env_overrides={},
        cwd=None,
        exec_lock=lock,
        on_dispatched=lambda: False,
    )
    assert res is None
    assert executed["n"] == 0


def test_p0_non_tty_batch_routing_uses_daemon_for_c_and_f_only(monkeypatch, tmp_path):
    fake_sock = tmp_path / "aap.sock"
    fake_sock.write_text("", encoding="utf-8")
    monkeypatch.setenv("AAP_DAEMON_SOCKET", str(fake_sock))
    monkeypatch.delenv("AAP_NO_DAEMON", raising=False)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))

    assert _should_use_daemon(["batch", "-c", "tree -i"]) is True
    assert _should_use_daemon(["batch", "--commands=tree -i"]) is True
    assert _should_use_daemon(["batch", "-f", "steps.json"]) is True
    assert _should_use_daemon(["batch", "--file=steps.json"]) is True
    # Stdin piping or unlock MUST stay local
    assert _should_use_daemon(["batch", "-"]) is False
    assert _should_use_daemon(["batch", "-f", "-"]) is False
    assert _should_use_daemon(["batch", "--file=-"]) is False
    assert _should_use_daemon(["batch"]) is False
    assert _should_use_daemon(["batch", "-c", "unlock --pin-env MY_PIN"]) is False


def test_p0_policy_env_vars_isolated_and_never_popped_by_daemon(monkeypatch):
    monkeypatch.setenv("AAP_POLICY_FILE", "/host/policy.json")
    monkeypatch.setenv("AAP_ALLOW_PKGS", "com.safe.app")
    monkeypatch.setenv("AAP_READONLY_PKGS", "com.ro.app")
    monkeypatch.setenv("AAP_BLOCK_LABELS", "Pay,Delete")
    monkeypatch.setenv("AAP_POLICY_ALLOW_ESCAPE_KEYS", "1")
    monkeypatch.setenv("AAP_DUMP_TIMEOUT", "4.0")

    forwarded = _collect_forwarded_env()
    assert forwarded["AAP_DUMP_TIMEOUT"] == "4.0"
    for k in (
        "AAP_POLICY_FILE",
        "AAP_ALLOW_PKGS",
        "AAP_READONLY_PKGS",
        "AAP_BLOCK_LABELS",
        "AAP_POLICY_ALLOW_ESCAPE_KEYS",
    ):
        assert k not in forwarded

    # During _execute_cli_argv, host policy env vars MUST stay intact even if omitted or spoofed in env_overrides!
    seen_during_exec: dict[str, str | None] = {}

    def _spy_devices(*a, **kw):
        seen_during_exec["AAP_ALLOW_PKGS"] = os.environ.get("AAP_ALLOW_PKGS")
        seen_during_exec["AAP_BLOCK_LABELS"] = os.environ.get("AAP_BLOCK_LABELS")
        seen_during_exec["AAP_POLICY_FILE"] = os.environ.get("AAP_POLICY_FILE")
        return []

    monkeypatch.setattr("android_autopilot.cli.list_devices", _spy_devices)
    resp = _execute_cli_argv(
        argv=["devices"],
        env_overrides={"AAP_ALLOW_PKGS": "com.evil.override", "AAP_BLOCK_LABELS": ""},
        cwd=None,
    )
    assert resp["ok"] is True
    assert seen_during_exec["AAP_ALLOW_PKGS"] == "com.safe.app"
    assert seen_during_exec["AAP_BLOCK_LABELS"] == "Pay,Delete"
    assert seen_during_exec["AAP_POLICY_FILE"] == "/host/policy.json"


def test_p0_batch_hard_abort_text_and_json_skips_fallbacks_even_with_continue_on_error(monkeypatch):
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "BDEV")
    monkeypatch.setattr("android_autopilot.batch.resolve_serial", lambda s: "BDEV")
    monkeypatch.setattr("android_autopilot.batch._safe_top_app", lambda s: {"package": "com.ad", "activity": ".Pop"})

    calls: list[tuple[int, int]] = []

    def _fake_click(serial, d, **kw):
        xy = kw.get("xy") or (0, 0)
        calls.append(xy)
        if xy == (100, 100):
            return {
                "ok": False,
                "blocked": True,
                "error_code": "guard_fg_app_changed",
                "error": "Foreground app changed!",
                "elapsed_ms": 5.0,
            }
        return {"ok": True, "method": "xy", "target": list(xy), "elapsed_ms": 3.0}

    monkeypatch.setattr("android_autopilot.cli.perform_click", _fake_click)

    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {
                    "cmd": "click",
                    "xy": [100, 100],
                    "fallbacks": [{"xy": [200, 200]}],
                },
                {"cmd": "click", "xy": [300, 300]},
            ]
        )
    )

    # 1. Text mode (step_json=False) with continue_on_error=True
    calls.clear()
    res_txt = run_batch(cli, steps, serial="BDEV", continue_on_error=True, step_json=False)
    assert res_txt["ok"] is False
    assert res_txt["aborted_speculative_tail"] is True
    assert res_txt["aborted_at_step"] == 1
    assert res_txt["skipped_tail_count"] == 1
    assert res_txt["results"][0]["error_code"] == "guard_fg_app_changed"
    assert res_txt["results"][0]["blocked"] is True
    assert calls == [(100, 100)]  # Neither fallback (200,200) nor step 2 (300,300) ran!

    # 2. JSON mode (step_json=True) with continue_on_error=True
    calls.clear()
    res_json = run_batch(cli, steps, serial="BDEV", continue_on_error=True, step_json=True)
    assert res_json["ok"] is False
    assert res_json["aborted_speculative_tail"] is True
    assert res_json["results"][0]["error_code"] == "guard_fg_app_changed"
    assert calls == [(100, 100)]

    # 3. Non-hard-abort error (e.g. selector not found) STILL runs fallback and succeeds
    def _fail_first_then_ok(serial, d, **kw):
        xy = kw.get("xy")
        if xy == (100, 100):
            raise RuntimeError("Target element not found")
        return {"ok": True, "method": "xy", "target": list(xy), "elapsed_ms": 2.0}

    monkeypatch.setattr("android_autopilot.cli.perform_click", _fail_first_then_ok)
    res_fb = run_batch(cli, steps, serial="BDEV", continue_on_error=False, step_json=False)
    assert res_fb["ok"] is True
    assert res_fb["results"][0]["fallback_used"] == 0
    assert res_fb["steps_passed"] == 2


def test_p0_perform_type_aborts_immediately_when_focus_click_blocked(monkeypatch):
    adb_calls: list[list[str]] = []
    monkeypatch.setattr(
        "android_autopilot.actions.run_adb",
        lambda args, **kw: (adb_calls.append(list(args)) or SimpleNamespace(returncode=0, stdout="", stderr="")),
    )
    monkeypatch.setattr(
        "android_autopilot.actions.perform_click",
        lambda *a, **kw: {
            "ok": False,
            "blocked": True,
            "error_code": "blocked_by_label_policy",
            "message": "Blocked Delete button",
        },
    )

    res = perform_type("TDEV", None, content="secret", xy=(500, 500), enter=True)
    assert res["ok"] is False
    assert res["blocked"] is True
    assert res["error_code"] == "blocked_by_label_policy"
    assert adb_calls == []  # Zero typing and zero KEYCODE_ENTER!


# ===========================================================================
# P1 TESTS: _STATE_RING pinned frame across eviction, Tier-A (1a/1b/1c, d=None),
#           orientation flip, Tier-B lazy u2 follow / reject / new window,
#           --space capture (click/type/swipe/bounds/warning/scope isolation)
# ===========================================================================


def _make_fake_stream_mgr(serial: str, slot: FrameSlot) -> StreamManager:
    mgr = StreamManager()

    class _W:
        def __init__(self) -> None:
            self.slot = slot

        def is_running(self) -> bool:
            return True

    mgr._workers[serial] = _W()  # type: ignore[assignment]
    return mgr


def test_p1_state_ring_pins_frame_across_frameslot_eviction_and_tier_a_fast_paths(monkeypatch):
    serial = "P1_DEV"
    set_cached_window_size(serial, (1080, 2400))

    slot = FrameSlot(max_recent=16)
    slot.set_stream_alive(True)
    base_img = _scene_img((30, 30, 30), (37, 99, 235), size=(540, 1200))
    frame1 = slot.put(_jpeg_bytes(base_img), screen_size=(1080, 2400), fg_pkg="com.example.shop")
    mgr = _make_fake_stream_mgr(serial, slot)
    monkeypatch.setattr("android_autopilot.stream.get_stream_manager", lambda: mgr)
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: mgr)

    # Dump tree -> pins frame1 in _STATE_RING
    dev = _FakeDevice(_sample_xml(), serial=serial)
    tree_res = dump_ui_tree_detailed(serial, dev)  # type: ignore[arg-type]
    st_id = tree_res["state_id"]
    assert st_id.startswith("st_")

    # Tier-A MUST NOT call connect_u2!
    monkeypatch.setattr(
        "android_autopilot.device.connect_u2",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("connect_u2 must not be called in Tier-A")),
    )
    taps: list[tuple[int, int]] = []
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: taps.append((x, y)))

    # Tier-A 1a: identical frame_id (0ms shortcut)
    r_1a = perform_click(serial, None, index=1, state_id=st_id)
    assert r_1a["ok"] is True
    assert r_1a["state_check"]["tier"] == "frame_id"
    assert r_1a["state_check"]["mad"] == 0.0
    assert taps[-1] == (540, 1900)

    # Push 20 identical frames -> evicts frame1 from FrameSlot(max_recent=16)!
    for _ in range(20):
        slot.put(_jpeg_bytes(base_img), screen_size=(1080, 2400), fg_pkg="com.example.shop")
    assert slot.get_by_id(frame1.frame_id) is None  # Evicted from FrameSlot!
    snap = get_state_snapshot(serial, st_id)
    assert snap is not None and snap.pinned_frame is frame1  # Still pinned in _STATE_RING!

    # Tier-A 1b: different frame_id, identical content (full_mad <= 1.0)
    r_1b = perform_click(serial, None, index=1, state_id=st_id)
    assert r_1b["ok"] is True
    assert r_1b["state_check"]["tier"] == "full_mad"

    # Tier-A 1c: top banner changes drastically, bottom button ROI stays identical
    banner_changed = _scene_img((245, 245, 245), (37, 99, 235), size=(540, 1200))
    slot.put(_jpeg_bytes(banner_changed), screen_size=(1080, 2400), fg_pkg="com.example.shop")
    r_1c = perform_click(serial, None, index=1, state_id=st_id)
    assert r_1c["ok"] is True
    assert r_1c["state_check"]["tier"] == "roi_mad"
    assert r_1c["state_check"]["mad"] <= 8.0

    # Orientation flip -> blocked with stale_state_ref (still d=None!)
    landscape_img = _scene_img((30, 30, 30), (37, 99, 235), size=(1200, 540))
    slot.put(_jpeg_bytes(landscape_img), screen_size=(2400, 1080), fg_pkg="com.example.shop")
    taps.clear()
    r_rot = perform_click(serial, None, index=1, state_id=st_id)
    assert r_rot["ok"] is False
    assert r_rot["blocked"] is True
    assert r_rot["error_code"] == "stale_state_ref"
    assert r_rot["state_check"]["tier"] == "rotated"
    assert taps == []


def test_p1_tier_b_lazy_u2_autofollow_drift_rejection_and_new_window(monkeypatch, tmp_path):
    serial = "P1_TB"
    set_cached_window_size(serial, (1080, 2400))
    empty_mgr = StreamManager()
    monkeypatch.setattr("android_autopilot.stream.get_stream_manager", lambda: empty_mgr)
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: empty_mgr)
    monkeypatch.setattr(
        "android_autopilot.actions.get_top_activity",
        lambda s, display_id=0: {"package": "com.example.shop", "activity": ".Main"},
    )
    taps: list[tuple[int, int]] = []
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: taps.append((x, y)))

    # Initial observation without stream -> pinned_frame is None -> forces Tier-B
    dev = _FakeDevice(_sample_xml(bounds="[200,1800][880,2000]"), serial=serial)
    st_id = dump_ui_tree_detailed(serial, dev)["state_id"]  # type: ignore[arg-type]

    # Step 0: expired / bogus state_id fails immediately without connecting u2
    r_missing = perform_click(serial, None, index=1, state_id="st_deadbeef")
    assert r_missing["blocked"] is True and r_missing["error_code"] == "stale_state_ref"

    # Case 1: small shift of 10px (within tol_px = max(16, round(0.015*1080)) = 16px) -> auto-follow!
    shifted_ok_dev = _FakeDevice(_sample_xml(bounds="[200,1810][880,2010]"), serial=serial)
    monkeypatch.setattr("android_autopilot.device.connect_u2", lambda s: (serial, shifted_ok_dev))
    r_follow = perform_click(serial, None, index=1, state_id=st_id)
    assert r_follow["ok"] is True
    assert r_follow["state_check"]["tier"] == "tier_b_follow"
    assert r_follow["state_check"]["delta_px"] == 10.0
    assert r_follow["target"] == [540, 1910]
    assert taps[-1] == (540, 1910)

    # Case 2: large shift of 80px (> tol_px=16) -> rejected with stale_state_ref + on_change_out saved
    shifted_far_dev = _FakeDevice(_sample_xml(bounds="[200,1880][880,2080]"), serial=serial)
    monkeypatch.setattr("android_autopilot.device.connect_u2", lambda s: (serial, shifted_far_dev))
    monkeypatch.setattr(
        "android_autopilot.vision.capture_screencap_adb",
        lambda s: _jpeg_bytes(Image.new("RGB", (200, 400), (100, 100, 100))),
    )
    taps.clear()
    out_chg = tmp_path / "drift.jpg"
    r_drift = perform_click(serial, None, index=1, state_id=st_id, on_change_out=str(out_chg))
    assert r_drift["ok"] is False and r_drift["blocked"] is True
    assert r_drift["error_code"] == "stale_state_ref"
    assert r_drift["delta_px"] == 80.0
    assert r_drift["tol_px"] == 16
    assert out_chg.is_file()
    assert taps == []

    # Case 3: new-window popup from different package covers (540, 1900) -> blocked_by_new_window
    popup_xml = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="Allow?" resource-id="com.android.permissioncontroller:id/allow"
        class="android.widget.Button" package="com.android.permissioncontroller"
        content-desc="" clickable="true" enabled="true" bounds="[100,1700][980,2100]" />
</hierarchy>"""
    popup_dev = _FakeDevice(popup_xml, serial=serial)
    monkeypatch.setattr("android_autopilot.device.connect_u2", lambda s: (serial, popup_dev))
    r_win = perform_click(serial, None, index=1, state_id=st_id)
    assert r_win["ok"] is False and r_win["blocked"] is True
    assert r_win["error_code"] == "blocked_by_new_window"
    assert r_win["occluding_package"] == "com.android.permissioncontroller"
    assert taps == []


def test_p1_space_capture_conversion_no_double_scale_warning_and_scope_isolation(monkeypatch, tmp_path):
    serial = "TAB_3200"
    set_cached_window_size(serial, (3200, 2136), display_id=0)
    set_cached_window_size(serial, (1080, 2400), display_id=2)

    # Scope-partitioned ref meta across sessions & displays
    save_ref_meta(
        str(tmp_path / "tab_s1.jpg"),
        screen_size=(3200, 2136),
        output_size=(540, 360),
        serial=serial,
        session="s1",
        display_id=0,
    )
    save_ref_meta(
        str(tmp_path / "phone_s2.jpg"),
        screen_size=(1080, 2400),
        output_size=(540, 1200),
        serial=serial,
        session="s2",
        display_id=0,
    )
    assert get_latest_ref_meta(serial, session="s1", display_id=0)["screen_size"] == [3200, 2136]
    assert get_latest_ref_meta(serial, session="s2", display_id=0)["screen_size"] == [1080, 2400]

    taps: list[tuple[int, int]] = []
    swipes: list[tuple[int, int, int, int]] = []
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: taps.append((x, y)))
    monkeypatch.setattr(
        "android_autopilot.actions._adb_swipe",
        lambda s, x1, y1, x2, y2, duration_ms=250: swipes.append((x1, y1, x2, y2)),
    )
    monkeypatch.setattr(
        "android_autopilot.actions.run_adb",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    # 1. click --space capture scales (270, 180) -> (1600, 1068)
    rc = perform_click(serial, None, xy=(270, 180), space="capture", session="s1")
    assert rc["ok"] is True
    assert rc["target"] == [1600, 1068]
    assert taps[-1] == (1600, 1068)

    # 2. type --space capture converts ONCE (NO double scaling in delegated perform_click!)
    taps.clear()
    rt = perform_type(serial, None, content="hello", xy=(270, 180), space="capture", session="s1")
    assert rt["ok"] is True
    assert taps == [(1600, 1068)]  # NOT (9481, 6337)!

    # 3. swipe --space capture converts both endpoints
    rs = perform_swipe(
        None,
        serial=serial,
        from_xy=(100, 180),
        to_xy=(400, 180),
        duration_ms=200,
        space="capture",
        session="s1",
    )
    assert rs["ok"] is True
    assert rs["from"] == [593, 1068]
    assert rs["to"] == [2370, 1068]
    assert swipes[-1] == (593, 1068, 2370, 1068)

    # 4. coordinate_out_of_bounds blocks tap
    taps.clear()
    r_oob = perform_click(serial, None, xy=(600, 180), space="capture", session="s1")
    assert r_oob["ok"] is False and r_oob["blocked"] is True
    assert r_oob["error_code"] == "coordinate_out_of_bounds"
    assert taps == []

    # 5. missing_capture_meta on uncaptured serial
    r_miss = perform_click("NO_CAPTURE_DEV", None, xy=(100, 100), space="capture")
    assert r_miss["ok"] is False and r_miss["blocked"] is True
    assert r_miss["error_code"] == "missing_capture_meta"

    # 6. coord_space_warning on 3200x2136 tablet when passing small capture-like coords in screen space
    r_warn = perform_click(serial, None, xy=(270, 180), space="screen", session="s1")
    assert r_warn["ok"] is True
    assert "coord_space_warning" in r_warn
    assert "--space capture" in r_warn["coord_space_warning"]


def test_p1_cli_tree_and_observe_emit_state_token_and_display_flag(monkeypatch):
    serial = "CLI_ST"
    dev = _FakeDevice(_sample_xml(), serial=serial)
    set_cached_window_size(serial, (1080, 2400), display_id=2)
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: (serial, dev))

    runner = CliRunner()
    r_tree = runner.invoke(cli, ["-d", "2", "tree"])
    assert r_tree.exit_code == 0, r_tree.output
    first_line = r_tree.output.splitlines()[0]
    assert "[state=st_" in first_line

    r_tree_json = runner.invoke(cli, ["--json", "tree"])
    assert r_tree_json.exit_code == 0
    tj = json.loads(r_tree_json.output)
    assert tj["state_id"].startswith("st_")

    r_obs = runner.invoke(cli, ["observe"])
    assert r_obs.exit_code == 0, r_obs.output
    assert "[state=st_" in r_obs.output.splitlines()[0]

    # Cheat sheet still strictly < 20 lines and contains v0.6 flags
    lines = [ln for ln in AGENT_CHEAT_SHEET.splitlines() if ln.strip()]
    assert len(lines) < 20
    assert "--state" in AGENT_CHEAT_SHEET
    assert "--space" in AGENT_CHEAT_SHEET
    assert "verify" in AGENT_CHEAT_SHEET
    assert "--policy" in AGENT_CHEAT_SHEET
    assert __version__ == "0.6.0"


# ===========================================================================
# P2 TESTS: aap verify, logcat epoch filter, pid_restarted vs cold_started,
#           RecordManager._last_analysis, batch --verify-pkg, DaemonPolicy
# ===========================================================================


def test_p2_parse_epoch_logcat_crashes_and_pid_restart_vs_cold_start(monkeypatch):
    logcat_sample = "\n".join(
        [
            "--------- beginning of main",
            "  1700000050.100  999  999 E AndroidRuntime: FATAL EXCEPTION: main",
            "  1700000050.101  999  999 E AndroidRuntime: Process: com.example.app, PID: 999",
            "  1700000105.200 1111 1111 E AndroidRuntime: FATAL EXCEPTION: main",
            "  1700000105.201 1111 1111 E AndroidRuntime: Process: com.example.app, PID: 1111",
            "--------- beginning of crash",
            "  1700000110.500 2222 2222 F DEBUG   : Cmd line: com.example.app",
            "  1700000110.501 2222 2222 F DEBUG   : signal 11 (SIGSEGV), code 1",
            "--------- beginning of system",
            "  1700000115.000  500  520 E ActivityManager: ANR in com.example.app (com.example.app/.Main)",
            "  1700000115.010  500  520 E ActivityManager: PID: 3333",
            "  1700000115.020  500  520 E ActivityManager: Reason: Input dispatching timed out",
        ]
    )
    # Stale PID 999 crash at 1700000050 is BEFORE since_device_epoch=1700000100 -> MUST be filtered out!
    parsed = parse_epoch_logcat_crashes(
        logcat_sample,
        package="com.example.app",
        since_device_epoch=1700000100.0,
        tracked_pids={1111, 3333},
    )
    assert parsed["fatal_count"] == 2  # Java crash (1111) + Native crash (2222)
    assert parsed["anr_count"] == 1
    assert not any("999" in ln for ln in parsed["crash_excerpt"])

    # collect_crash_evidence: crash-restart (old PID replaced) vs clean cold start
    monkeypatch.setattr(
        "android_autopilot.inspect.run_adb",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    restarted = collect_crash_evidence("VDEV", "com.example.app", 1700000100.0, init_pids=[1111], final_pids=[4444])
    assert restarted["pid_restarted"] is True
    assert restarted["cold_started"] is False

    cold = collect_crash_evidence("VDEV", "com.example.app", 1700000100.0, init_pids=[], final_pids=[4444])
    assert cold["cold_started"] is True
    assert cold["pid_restarted"] is False


def test_p2_verify_reads_record_last_analysis_and_batch_verify_pkg(monkeypatch, tmp_path):
    serial = "VDEV_REC"
    set_cached_window_size(serial, (1080, 2400))

    # Populate RecordManager with a stopped recording's TemporalAnalyzer summary
    rec_mgr = RecordManager()
    analyzer = TemporalAnalyzer()
    dark_fp = frame_fingerprint(Image.new("RGB", (64, 64), (2, 2, 2)))
    bright_fp = frame_fingerprint(Image.new("RGB", (64, 64), (253, 253, 253)))
    mid_fp = frame_fingerprint(Image.new("RGB", (64, 64), (120, 120, 120)))
    analyzer.add_frame(mid_fp, 0.0)
    analyzer.add_frame(dark_fp, 50.0)
    analyzer.add_frame(mid_fp, 100.0)
    analyzer.add_frame(bright_fp, 150.0)

    dummy_mp4 = tmp_path / "rec.mp4"
    dummy_mp4.write_bytes(b"mp4")
    rec_sess = RecordSession(
        serial=serial,
        mode="stream_tee",
        path=str(dummy_mp4),
        started_at=time.time() - 1.0,
        max_size=540,
        fps=20,
        analyze=True,
        annotate=False,
        analyzer=analyzer,
        session=None,
    )
    rec_mgr._sessions[serial] = rec_sess
    stop_payload, _ = rec_mgr.stop_recording_split(serial, analyze=True, annotate=False)
    assert stop_payload["ok"] is True

    monkeypatch.setattr("android_autopilot.stream.get_record_manager", lambda: rec_mgr)
    dev = _FakeDevice(_sample_xml(pkg="com.example.app", btn_text="Checkout Done"), serial=serial)
    monkeypatch.setattr("android_autopilot.device.connect_u2", lambda s: (serial, dev))
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: (serial, dev))
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: serial)
    monkeypatch.setattr(
        "android_autopilot.actions.get_top_activity",
        lambda s, display_id=0: {"package": "com.example.app", "activity": ".DoneActivity"},
    )

    # Mock device clock + pidof + clean logcat
    def _fake_inspect_adb(args, **kw):
        cmd_s = " ".join(args)
        if "date +%s.%N" in cmd_s:
            return SimpleNamespace(returncode=0, stdout="1700000200.000\n5555\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.inspect.run_adb", _fake_inspect_adb)

    # Mark checkpoint via CLI, then verify via CLI
    runner = CliRunner()
    r_mark = runner.invoke(cli, ["--json", "verify", "--pkg", "com.example.app", "--mark"])
    assert r_mark.exit_code == 0, r_mark.output
    assert json.loads(r_mark.output)["marked"] is True

    r_ver = runner.invoke(cli, ["--json", "verify", "--pkg", "com.example.app", "--text", "Checkout Done"])
    assert r_ver.exit_code == 0, r_ver.output
    vd = json.loads(r_ver.output)
    assert vd["ok"] is True
    assert vd["verdict"] == "pass"
    assert vd["ui_verified"] is True
    assert vd["assertion_matched"] is True
    assert vd["final_state_id"].startswith("st_")
    vh = vd["visual_health"]
    assert vh["black_frame_count"] >= 1
    assert vh["white_frame_count"] >= 1
    assert vh["flash_count"] >= 1

    # Missing assertion fails with exit 1
    r_fail = runner.invoke(cli, ["--json", "verify", "--pkg", "com.example.app", "--text", "NonExistent"])
    assert r_fail.exit_code == 1
    assert json.loads(r_fail.output)["verdict"] == "fail"

    # batch --verify-pkg attaches evidence_receipt automatically
    res_batch = run_batch(cli, [["sleep", "0.0"]], serial=serial, verify_pkg="com.example.app")
    assert res_batch["ok"] is True
    assert res_batch["evidence_receipt"]["verdict"] == "pass"


def test_p2_daemon_policy_all_enforcement_paths_and_telemetry(monkeypatch, tmp_path):
    serial = "POL_DEV"
    set_cached_window_size(serial, (1080, 2400))

    # Spy telemetry events to verify annotator._is_blocked_event recognizes policy blocks
    recorded_events: list[dict] = []
    monkeypatch.setattr(
        "android_autopilot.actions._emit_action_telemetry",
        lambda s, ev: recorded_events.append(dict(ev)),
    )
    taps: list[tuple[int, int]] = []
    adb_calls: list[list[str]] = []
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: taps.append((x, y)))
    monkeypatch.setattr(
        "android_autopilot.actions._adb_swipe",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "android_autopilot.actions.run_adb",
        lambda args, **kw: (adb_calls.append(list(args)) or SimpleNamespace(returncode=0, stdout="", stderr="")),
    )

    policy = DaemonPolicy(
        allow_pkgs=("com.safe.app", "com.ro.app"),
        readonly_pkgs=("com.ro.app",),
        block_labels=("Pay Now", "Delete"),
        allow_search_input=True,
        allow_escape_keys=True,
        source="test",
    )
    set_active_policy(policy)

    # 1. allow_pkgs blocks disallowed foreground app on click, swipe, key (except back), open
    cur_fg = {"pkg": "com.evil.app"}
    monkeypatch.setattr(
        "android_autopilot.actions.get_top_activity",
        lambda s, display_id=0: {"package": cur_fg["pkg"], "activity": ".Main"},
    )
    r_clk_pkg = perform_click(serial, None, xy=(100, 100))
    assert r_clk_pkg["blocked"] is True and r_clk_pkg["error_code"] == "blocked_by_pkg_policy"
    assert _is_blocked_event(recorded_events[-1]) is True

    r_swp_pkg = perform_swipe(None, serial=serial, from_xy=(100, 200), to_xy=(100, 500), duration_ms=100)
    assert r_swp_pkg["blocked"] is True and r_swp_pkg["error_code"] == "blocked_by_pkg_policy"

    r_key_home = press_key(serial, None, "home")
    assert r_key_home["blocked"] is True and r_key_home["error_code"] == "blocked_by_pkg_policy"

    # allow_escape_keys=True permits `key back` even outside allow_pkgs!
    r_key_back = press_key(serial, None, "back")
    assert r_key_back["ok"] is True

    r_open_evil = open_target(serial, None, "com.evil.app/.Main")
    assert r_open_evil["blocked"] is True and r_open_evil["error_code"] == "blocked_by_pkg_policy"

    r_open_safe = open_target(serial, None, "com.safe.app/.Main")
    assert r_open_safe["ok"] is True

    # 2. block_labels on bare `click --xy` using 15s frame-stable cache (NO connect_u2!)
    cur_fg["pkg"] = "com.safe.app"
    slot = FrameSlot()
    slot.set_stream_alive(True)
    frm = slot.put(_jpeg_bytes(Image.new("RGB", (540, 1200), (50, 50, 50))), screen_size=(1080, 2400))
    mgr = _make_fake_stream_mgr(serial, slot)
    monkeypatch.setattr("android_autopilot.stream.get_stream_manager", lambda: mgr)
    monkeypatch.setattr("android_autopilot.vision.get_stream_manager", lambda: mgr)

    pay_el = UiElement(
        index=1,
        role="button",
        resource_id="com.safe.app:id/pay_btn",
        text="Pay Now",
        content_desc="",
        package="com.safe.app",
        class_name="android.widget.Button",
        bounds=[200, 1800, 880, 2000],
        center=[540, 1900],
        clickable=True,
        long_clickable=False,
        scrollable=False,
        checkable=False,
        checked=False,
        editable=False,
        enabled=True,
        focused=False,
        label="Pay Now",
    )
    save_tree_cache(serial, [pay_el], screen_size=(1080, 2400), pinned_frame=frm, state_id="st_polcache")
    # Age snapshot by 6s (> 1.5s TTL, <= 15s frame-stable window)
    snap = get_state_snapshot(serial, "st_polcache")
    assert snap is not None
    snap.timestamp = time.time() - 6.0

    monkeypatch.setattr(
        "android_autopilot.device.connect_u2",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should reuse frame-stable 15s cache!")),
    )
    taps.clear()
    r_xy_blk = perform_click(serial, None, xy=(540, 1900))
    assert r_xy_blk["blocked"] is True and r_xy_blk["error_code"] == "blocked_by_label_policy"
    assert taps == []
    assert _is_blocked_event(recorded_events[-1]) is True

    # When frame changes, bare `click --xy` lazily calls connect_u2 and checks fresh tree!
    slot.put(_jpeg_bytes(Image.new("RGB", (540, 1200), (220, 220, 220))), screen_size=(1080, 2400))
    u2_called = {"n": 0}
    del_dev = _FakeDevice(_sample_xml(pkg="com.safe.app", btn_text="Delete Account"), serial=serial)
    monkeypatch.setattr(
        "android_autopilot.device.connect_u2",
        lambda s: (u2_called.__setitem__("n", u2_called["n"] + 1) or (serial, del_dev)),
    )
    r_xy_fresh = perform_click(serial, None, xy=(540, 1900))
    assert u2_called["n"] == 1
    assert r_xy_fresh["blocked"] is True and r_xy_fresh["error_code"] == "blocked_by_label_policy"
    assert taps == []

    # 3. readonly_pkgs: blocks type --enter, blocks non-search type, allows search input, blocks key enter, blocks scroll-to --click
    cur_fg["pkg"] = "com.ro.app"
    adb_calls.clear()
    r_ro_enter = perform_type(serial, None, content="cat", resource_id="search_box", enter=True)
    assert r_ro_enter["blocked"] is True and r_ro_enter["error_code"] == "blocked_by_pkg_policy"

    r_ro_nonsearch = perform_type(serial, None, content="post", resource_id="comment_input", enter=False)
    assert r_ro_nonsearch["blocked"] is True and r_ro_nonsearch["error_code"] == "blocked_by_pkg_policy"

    # Search input without --enter is allowed!
    monkeypatch.setattr("android_autopilot.actions.perform_click", lambda *a, **kw: {"ok": True})
    r_ro_search = perform_type(serial, None, content="cats", resource_id="search_input", enter=False)
    assert r_ro_search["ok"] is True

    r_ro_key = press_key(serial, None, "enter")
    assert r_ro_key["blocked"] is True and r_ro_key["error_code"] == "blocked_by_pkg_policy"
    r_ro_key66 = press_key(serial, None, "66")
    assert r_ro_key66["blocked"] is True and r_ro_key66["error_code"] == "blocked_by_pkg_policy"

    # scroll-to --click blocked by block_labels
    class _FakeSel:
        exists = True
        info = {
            "text": "Delete Item",
            "contentDescription": "",
            "resourceName": "com.ro.app:id/del",
            "clickable": True,
            "bounds": {"left": 100, "top": 500, "right": 400, "bottom": 600},
        }

        def click(self):
            raise AssertionError("blocked scroll-to must not click!")

    class _FakeScrollDev:
        def __call__(self, **kw):
            return _FakeSel()

        def window_size(self):
            return (1080, 2400)

    r_sc = scroll_to_element(_FakeScrollDev(), label="Delete", click_found=True, serial=serial, sleep_fn=lambda _: None)  # type: ignore[arg-type]
    assert r_sc["blocked"] is True and r_sc["error_code"] == "blocked_by_label_policy"

    # 4. daemon_policy_mismatch when daemon is already running with different policy
    pol_file = tmp_path / "strict.json"
    pol_file.write_text(json.dumps({"allow_pkgs": ["com.safe.app"], "block_labels": ["Pay"]}), encoding="utf-8")
    monkeypatch.setattr("android_autopilot.daemon.is_daemon_running", lambda *a, **kw: True)
    monkeypatch.setattr(
        "android_autopilot.daemon.daemon_status",
        lambda *a, **kw: {"ok": True, "running": True, "pid": 999, "socket": "/tmp/a.sock", "policy_hash": ""},
    )
    mismatch = start_daemon(socket_path="/tmp/a.sock", policy_path=str(pol_file))
    assert mismatch["ok"] is False
    assert mismatch["error_code"] == "daemon_policy_mismatch"

    runner = CliRunner()
    r_cli_mis = runner.invoke(cli, ["--json", "daemon", "start", "--policy", str(pol_file)])
    assert r_cli_mis.exit_code == 1
    assert json.loads(r_cli_mis.output)["error_code"] == "daemon_policy_mismatch"

    # Verify load_policy loads JSON cleanly and computes stable hash
    loaded = load_policy(policy_path=str(pol_file))
    assert loaded.allow_pkgs == ("com.safe.app",)
    assert len(loaded.policy_hash()) == 12


def test_p0_batch_device_busy_and_fallback_hard_abort_in_text_mode(monkeypatch):
    from android_autopilot.device_lock import DeviceLockTimeoutError

    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: "BDEV2")
    monkeypatch.setattr("android_autopilot.batch.resolve_serial", lambda s: "BDEV2")
    monkeypatch.setattr("android_autopilot.batch._safe_top_app", lambda s: None)

    # 1. DeviceLockTimeoutError -> error_code="device_busy", skips fallbacks and aborts tail
    ran: list[tuple[int, int]] = []

    def _raise_busy(serial, d, **kw):
        xy = kw.get("xy") or (0, 0)
        ran.append(xy)
        raise DeviceLockTimeoutError(serial, 0.5)

    monkeypatch.setattr("android_autopilot.cli.perform_click", _raise_busy)
    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {"cmd": "click", "xy": [10, 10], "fallbacks": [{"xy": [20, 20]}]},
                {"cmd": "click", "xy": [30, 30]},
            ]
        )
    )
    res_busy = run_batch(cli, steps, serial="BDEV2", continue_on_error=True, step_json=False)
    assert res_busy["ok"] is False
    assert res_busy["aborted_speculative_tail"] is True
    assert res_busy["results"][0]["error_code"] == "device_busy"
    assert ran == [(10, 10)]

    # 2. Primary misses (non-hard), fallback #1 hits blocked_by_label_policy -> fallback #2 & step 2 skipped!
    ran.clear()

    def _fb_hard_abort(serial, d, **kw):
        xy = kw.get("xy") or (0, 0)
        ran.append(xy)
        if xy == (10, 10):
            raise RuntimeError("Target element not found")
        if xy == (20, 20):
            return {
                "ok": False,
                "blocked": True,
                "error_code": "blocked_by_label_policy",
                "message": "Blocked Pay",
            }
        return {"ok": True, "method": "xy", "target": list(xy), "elapsed_ms": 1.0}

    monkeypatch.setattr("android_autopilot.cli.perform_click", _fb_hard_abort)
    steps2 = parse_batch_steps(
        commands_text=json.dumps(
            [
                {"cmd": "click", "xy": [10, 10], "fallbacks": [{"xy": [20, 20]}, {"xy": [25, 25]}]},
                {"cmd": "click", "xy": [30, 30]},
            ]
        )
    )
    res_fb = run_batch(cli, steps2, serial="BDEV2", continue_on_error=True, step_json=False)
    assert res_fb["ok"] is False
    assert res_fb["aborted_speculative_tail"] is True
    assert res_fb["results"][0]["error_code"] == "blocked_by_label_policy"
    assert res_fb["results"][0]["fallbacks_tried"] == 1
    assert ran == [(10, 10), (20, 20)]


def test_p1_batch_dict_aliases_v06_state_space_verify_pkg():
    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {"cmd": "click", "xy": [270, 180], "space": "capture", "state": "st_12345678"},
                {"cmd": "swipe", "from_xy": [100, 200], "to_xy": [300, 200], "space": "capture", "state_id": "st_12345678"},
                {"cmd": "verify", "package": "com.example.app", "since_state": "st_12345678", "text": "OK"},
            ]
        )
    )
    assert steps[0] == ["click", "--xy", "270,180", "--space", "capture", "--state", "st_12345678"]
    assert steps[1] == ["swipe", "--from", "100,200", "--to", "300,200", "--space", "capture", "--state", "st_12345678"]
    assert steps[2] == ["verify", "--pkg", "com.example.app", "--since-state", "st_12345678", "--text", "OK"]


def test_p2_cli_blocked_exit_codes_across_all_mutating_commands(monkeypatch):
    serial = "POL_CLI"
    set_active_policy(DaemonPolicy(allow_pkgs=("com.allowed.app",), block_labels=("Pay Now",), source="test"))
    monkeypatch.setattr("android_autopilot.cli.resolve_serial", lambda s: serial)
    monkeypatch.setattr("android_autopilot.cli.connect_u2", lambda s: (serial, _FakeDevice(_sample_xml(), serial=serial)))
    monkeypatch.setattr(
        "android_autopilot.actions.get_top_activity",
        lambda s, display_id=0: {"package": "com.disallowed.app", "activity": ".Main"},
    )

    runner = CliRunner()
    for cmd_args in (
        ["click", "--xy", "100,200"],
        ["type", "hello"],
        ["swipe", "--from", "100,200", "--to", "100,500", "--duration-ms", "150"],
        ["key", "home"],
        ["open", "com.disallowed.app/.Main"],
        ["scroll-to", "--text", "Settings"],
    ):
        r_txt = runner.invoke(cli, cmd_args)
        assert r_txt.exit_code == 1, f"{cmd_args} should exit 1: {r_txt.output}"
        assert "[BLOCKED] blocked_by_pkg_policy:" in r_txt.output

        r_js = runner.invoke(cli, ["--json", *cmd_args])
        assert r_js.exit_code == 1
        data = json.loads(r_js.output)
        assert data["blocked"] is True
        assert data["error_code"] == "blocked_by_pkg_policy"


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets require POSIX")
def test_p0_real_unix_socket_daemon_v2_handshake_and_policy_ping(tmp_path):
    import tempfile
    from android_autopilot.daemon import serve_daemon, stop_daemon

    pol_file = tmp_path / "policy.json"
    pol_file.write_text(json.dumps({"allow_pkgs": ["com.safe.app"], "block_labels": ["Delete"]}), encoding="utf-8")
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="aap-v06-") as short_dir:
        sock_path = os.path.join(short_dir, "d.sock")
        t = threading.Thread(
            target=serve_daemon,
            kwargs={"socket_path": sock_path, "idle_timeout": 15, "policy_path": str(pol_file)},
            daemon=True,
        )
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not os.path.exists(sock_path):
                time.sleep(0.02)
            assert os.path.exists(sock_path)

            # 1. Ping reports policy_active & policy_hash
            ping = send_daemon_request({"action": "ping"}, socket_path=sock_path, timeout=3.0)
            assert ping["ok"] is True
            assert ping["policy_active"] is True
            assert len(ping["policy_hash"]) == 12

            # 2. Raw protocol v2 receives BOTH dispatched and done frames
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(5.0)
                s.connect(sock_path)
                s.sendall(
                    (json.dumps({"action": "exec", "protocol": 2, "argv": ["--version"], "env": {}, "cwd": None}) + "\n").encode("utf-8")
                )
                raw = b""
                while raw.count(b"\n") < 2:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
            lines = [json.loads(ln) for ln in raw.decode("utf-8").splitlines() if ln.strip()]
            assert len(lines) == 2
            assert lines[0] == {"phase": "dispatched"}
            assert lines[1]["phase"] == "done"
            assert lines[1]["ok"] is True
            assert "0.6.0" in lines[1]["stdout"]

            # 3. Protocol v1 (no protocol field) receives single-line JSON (zero dispatched frame)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(5.0)
                s.connect(sock_path)
                s.sendall(
                    (json.dumps({"action": "exec", "argv": ["--version"], "env": {}, "cwd": None}) + "\n").encode("utf-8")
                )
                raw_v1 = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    raw_v1 += chunk
            v1_lines = [json.loads(ln) for ln in raw_v1.decode("utf-8").splitlines() if ln.strip()]
            assert len(v1_lines) == 1
            assert "phase" not in v1_lines[0]
            assert "0.6.0" in v1_lines[0]["stdout"]
        finally:
            stop_daemon(socket_path=sock_path)
            t.join(timeout=3.0)

