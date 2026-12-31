from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image

from android_autopilot.device_lock import (
    DeviceLockTimeoutError,
    device_write_lock,
    get_default_lock_timeout,
    lock_file_path,
)
from android_autopilot.stream import (
    AndroidStreamWorker,
    FrameSlot,
    MjpegParser,
    RecordManager,
    StreamManager,
    TeeFrameSink,
    _parse_jpeg_size,
    generate_scid,
)


def _make_jpeg_bytes(w: int, h: int, color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. device_lock.py
# ---------------------------------------------------------------------------
def test_device_lock_reentrant_same_thread_and_clean_release_on_exception():
    serial = f"TEST_REENTRANT_{os.getpid()}"
    entered = []
    with device_write_lock(serial, timeout=1.0):
        entered.append(1)
        with device_write_lock(serial, timeout=0.05):
            entered.append(2)
            with device_write_lock(serial, timeout=0.05):
                entered.append(3)
    assert entered == [1, 2, 3]

    # Exception inside lock releases cleanly so next acquisition succeeds
    with pytest.raises(ValueError, match="boom"):
        with device_write_lock(serial, timeout=1.0):
            raise ValueError("boom")

    with device_write_lock(serial, timeout=0.5):
        entered.append(4)
    assert entered == [1, 2, 3, 4]


def test_device_lock_cross_thread_contention_raises_device_busy():
    serial = f"TEST_CONTENTION_{os.getpid()}"
    holder_ready = threading.Event()
    release_holder = threading.Event()

    def _holder() -> None:
        with device_write_lock(serial, timeout=2.0):
            holder_ready.set()
            release_holder.wait(timeout=3.0)

    t = threading.Thread(target=_holder, daemon=True)
    t.start()
    assert holder_ready.wait(timeout=2.0)

    try:
        t0 = time.perf_counter()
        with pytest.raises(DeviceLockTimeoutError) as exc_info:
            with device_write_lock(serial, timeout=0.12):
                pass
        elapsed = time.perf_counter() - t0
        assert exc_info.value.error_code == "device_busy"
        assert exc_info.value.serial == serial
        assert elapsed >= 0.10
    finally:
        release_holder.set()
        t.join(timeout=2.0)

    # Now lock is free again
    with device_write_lock(serial, timeout=0.5):
        pass


def test_device_lock_cross_process_contention_raises_device_busy():
    serial = f"TEST_XPROC_{os.getpid()}"
    lpath = str(lock_file_path(serial))
    # Spawn a child Python process that acquires flock on the lock file and signals readiness
    script = (
        "import fcntl, os, sys, time; "
        f"fd = os.open({lpath!r}, os.O_CREAT | os.O_RDWR, 0o600); "
        "fcntl.flock(fd, fcntl.LOCK_EX); "
        "print('LOCKED', flush=True); "
        "sys.stdin.readline(); "
        "fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line == "LOCKED"

        with pytest.raises(DeviceLockTimeoutError) as exc_info:
            with device_write_lock(serial, timeout=0.12):
                pass
        assert exc_info.value.error_code == "device_busy"
    finally:
        if proc.stdin:
            proc.stdin.write("\n")
            proc.stdin.flush()
            proc.stdin.close()
        proc.wait(timeout=5.0)

    # Once child exits, parent can acquire cleanly
    with device_write_lock(serial, timeout=0.5):
        pass


def test_device_lock_env_timeout(monkeypatch):
    monkeypatch.setenv("AAP_LOCK_TIMEOUT", "3.5")
    assert get_default_lock_timeout() == 3.5
    monkeypatch.setenv("AAP_LOCK_TIMEOUT", "invalid")
    assert get_default_lock_timeout() == 10.0


# ---------------------------------------------------------------------------
# 2. stream.py: FrameSlot, MjpegParser, TeeFrameSink, Worker, RecordManager
# ---------------------------------------------------------------------------
def test_frame_slot_overwrite_ring_bounds_and_wait_next():
    slot = FrameSlot(max_recent=16)
    jpg_a = _make_jpeg_bytes(320, 640, (20, 80, 200))
    assert _parse_jpeg_size(jpg_a) == (320, 640)

    ids: list[str] = []
    for i in range(25):
        f = slot.put(jpg_a, screen_size=(1080, 2400))
        ids.append(f.frame_id)

    # Latest is frame #25, recent ring is strictly capped at 16
    latest = slot.get_latest(max_age_ms=5000.0)
    assert latest is not None
    assert latest.seq == 25
    assert latest.width == 320 and latest.height == 640
    assert latest.screen_size == (1080, 2400)
    assert slot.stats()["recent_count"] == 16
    # Old evicted id returns None; recent id returns FrameData in O(1)
    assert slot.get_by_id(ids[0]) is None
    assert slot.get_by_id(ids[-1]) is latest
    assert slot.get_by_id(ids[-16]) is not None

    # Stale frame returns None when max_age_ms exceeded
    old_slot = FrameSlot()
    old_slot.put(jpg_a, timestamp=time.time() - 5.0)
    assert old_slot.get_latest(max_age_ms=1500.0) is None

    # wait_next wakes up immediately when producer puts a new frame
    def _producer() -> None:
        time.sleep(0.05)
        slot.put(jpg_a, screen_size=(1080, 2400))

    pt = threading.Thread(target=_producer, daemon=True)
    pt.start()
    t0 = time.perf_counter()
    nxt = slot.wait_next(after_seq=25, timeout_s=2.0)
    elapsed = time.perf_counter() - t0
    pt.join(timeout=1.0)
    assert nxt is not None and nxt.seq == 26
    assert elapsed < 0.8


def test_mjpeg_parser_extracts_frames_across_arbitrary_chunks():
    f1 = _make_jpeg_bytes(64, 64, (255, 0, 0))
    f2 = _make_jpeg_bytes(64, 64, (0, 255, 0))
    f3 = _make_jpeg_bytes(64, 64, (0, 0, 255))

    stream_bytes = b"\x00\x11junk" + f1 + b"\x99" + f2 + f3
    parser = MjpegParser()
    extracted: list[bytes] = []

    # Feed in tiny 17-byte chunks to split SOI/EOI markers across boundaries
    for i in range(0, len(stream_bytes), 17):
        extracted.extend(parser.feed(stream_bytes[i : i + 17]))

    assert extracted == [f1, f2, f3]


def test_tee_frame_sink_drop_oldest_isolates_slow_consumer():
    processed: list[int] = []

    def _slow_consumer(frame):
        time.sleep(0.04)
        processed.append(frame.seq)

    slot = FrameSlot()
    sink = TeeFrameSink(_slow_consumer, maxsize=2)
    slot.attach_sink(sink.on_frame)
    jpg = _make_jpeg_bytes(64, 64, (100, 100, 100))

    t0 = time.perf_counter()
    for _ in range(12):
        slot.put(jpg)
    push_elapsed = time.perf_counter() - t0

    # Pushing 12 frames into FrameSlot must NOT block on the 40ms consumer!
    assert push_elapsed < 0.05
    sink.close(timeout=2.0)
    assert sink.dropped_frames > 0
    assert len(processed) < 12
    assert processed[-1] == 12  # drop-oldest keeps the newest frame


def test_stream_worker_degrades_gracefully_without_ffmpeg(monkeypatch):
    monkeypatch.setattr("android_autopilot.stream.shutil.which", lambda _: None)
    w = AndroidStreamWorker("SER_NO_FFMPEG", max_size=540, fps=15)
    w.start()
    try:
        deadline = time.perf_counter() + 2.0
        while not w.degraded and time.perf_counter() < deadline:
            time.sleep(0.02)
        assert w.degraded is True
        assert w.backend == "degraded"
        assert w.last_error and "ffmpeg" in w.last_error
    finally:
        w.stop()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_record_manager_stream_tee_live_analysis_and_mp4(monkeypatch, tmp_path):
    """Test Mode 1 (stream_tee) with a real ffmpeg pipe fed by a live FrameSlot."""
    mgr = StreamManager()
    slot = FrameSlot()

    class _FakeWorker:
        def __init__(self):
            self.slot = slot

        def is_running(self):
            return True

    mgr._workers["TEE_DEV"] = _FakeWorker()  # type: ignore[assignment]
    monkeypatch.setattr("android_autopilot.stream.get_stream_manager", lambda: mgr)

    rec_mgr = RecordManager()
    out_mp4 = tmp_path / "tee_test.mp4"
    start_res = rec_mgr.start_recording("TEE_DEV", output_path=str(out_mp4), max_size=128, fps=10, analyze=True)
    assert start_res["ok"] is True
    assert start_res["mode"] == "stream_tee"

    # Feed 4 gray frames, 1 pure black flash, 4 gray frames
    jpg_gray = _make_jpeg_bytes(128, 128, (120, 120, 120))
    jpg_black = _make_jpeg_bytes(128, 128, (0, 0, 0))
    t_base = time.time()
    for idx, jpg in enumerate([jpg_gray] * 4 + [jpg_black] + [jpg_gray] * 4):
        slot.put(jpg, timestamp=t_base + idx * 0.1)
        time.sleep(0.02)

    stop_res = rec_mgr.stop_recording("TEE_DEV")
    assert stop_res["ok"] is True
    assert stop_res["mode"] == "stream_tee"
    assert out_mp4.is_file() and stop_res["bytes"] > 0
    assert stop_res["frames_written"] >= 5
    analysis = stop_res["analysis"]
    assert analysis["frames_analyzed"] >= 5
    assert analysis["black_frame_count"] >= 1
    assert analysis["anomalies_detected"] is True


def test_record_manager_scrcpy_fallback_cross_process_persistence(monkeypatch, tmp_path):
    """Test Mode 2 (scrcpy fallback) with state JSON persistence across separate RecordManager instances."""
    empty_sm = StreamManager()
    monkeypatch.setattr("android_autopilot.stream.get_stream_manager", lambda: empty_sm)
    monkeypatch.setattr("android_autopilot.stream._records_dir", lambda: tmp_path)
    monkeypatch.setattr("android_autopilot.stream.shutil.which", lambda name: "/usr/bin/scrcpy" if name == "scrcpy" else None)

    out_mp4 = tmp_path / "scrcpy_rec.mp4"
    spawned_cmds: list[list[str]] = []

    class _FakeProc:
        pid = 999999

        def poll(self):
            return None

    def _fake_popen(cmd, **kwargs):
        spawned_cmds.append(cmd)
        out_mp4.write_bytes(b"ftypmp42fakevideo")
        return _FakeProc()

    monkeypatch.setattr("android_autopilot.stream.subprocess.Popen", _fake_popen)
    monkeypatch.setattr("android_autopilot.stream._pid_alive", lambda pid: False)

    rec_start_mgr = RecordManager()
    res_start = rec_start_mgr.start_recording("SCR_DEV", output_path=str(out_mp4), max_size=720, fps=15, analyze=False)
    assert res_start["ok"] is True
    assert res_start["mode"] == "scrcpy"
    assert "--record" in spawned_cmds[0]
    assert "--no-window" in spawned_cmds[0]

    # Verify state JSON persisted for --no-daemon cross-process stop
    state_file = tmp_path / "SCR_DEV.json"
    assert state_file.is_file()
    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted["mode"] == "scrcpy"
    assert persisted["pid"] == 999999

    # Stop from a brand-new RecordManager instance (simulating separate CLI invocation)
    killed: list[tuple[int, int]] = []
    alive_calls = {"n": 0}

    def _fake_alive(pid: int) -> bool:
        alive_calls["n"] += 1
        return alive_calls["n"] == 1

    monkeypatch.setattr("android_autopilot.stream._pid_alive", _fake_alive)
    monkeypatch.setattr("android_autopilot.stream.os.kill", lambda pid, sig: killed.append((pid, sig)))

    rec_stop_mgr = RecordManager()
    res_stop = rec_stop_mgr.stop_recording("SCR_DEV")
    assert res_stop["ok"] is True
    assert res_stop["mode"] == "scrcpy"
    assert res_stop["bytes"] == len(b"ftypmp42fakevideo")
    assert len(killed) == 1 and killed[0][0] == 999999
    assert not state_file.exists()


def test_generate_scid_strictly_non_negative_31bit():
    for _ in range(500):
        scid = generate_scid()
        assert len(scid) == 8
        val = int(scid, 16)
        assert 0 <= val <= 0x7FFFFFFF


def test_stream_worker_cleans_up_and_falls_back_to_screenrecord_when_scrcpy_fails(monkeypatch):
    events: list[str] = []
    monkeypatch.setattr("android_autopilot.stream.shutil.which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr("android_autopilot.stream.discover_scrcpy_server", lambda: ("/fake/scrcpy-server", "5.0.1", {"raw_stream": True}))

    worker = AndroidStreamWorker("SER_FB", max_size=540, fps=15)
    monkeypatch.setattr(worker, "_refresh_screen_size", lambda: (1080, 2400))

    def _fake_cleanup():
        events.append("cleanup")

    def _failing_scrcpy(ffmpeg, jar, ver, caps):
        events.append("scrcpy_raise")
        raise RuntimeError("scrcpy server crashed")

    def _ok_screenrecord(ffmpeg):
        events.append("screenrecord")
        worker._stop_event.set()
        return True

    monkeypatch.setattr(worker, "_cleanup_active_resources", _fake_cleanup)
    monkeypatch.setattr(worker, "_run_scrcpy_session", _failing_scrcpy)
    monkeypatch.setattr(worker, "_run_screenrecord_session", _ok_screenrecord)

    worker._run_loop()
    assert events[:3] == ["scrcpy_raise", "cleanup", "screenrecord"]

    # Also verify fallback when scrcpy returns False (0 frames)
    events.clear()
    worker._stop_event.clear()
    monkeypatch.setattr(worker, "_run_scrcpy_session", lambda *a: (events.append("scrcpy_empty") or False))
    worker._run_loop()
    assert events[:3] == ["scrcpy_empty", "cleanup", "screenrecord"]


def test_record_stop_never_kills_daemon_pid_for_stream_tee_mode(monkeypatch, tmp_path):
    monkeypatch.setattr("android_autopilot.stream._records_dir", lambda: tmp_path)
    state_file = tmp_path / "TEE_DAEMON.json"
    state_file.write_text(
        json.dumps(
            {
                "serial": "TEE_DAEMON",
                "mode": "stream_tee",
                "path": str(tmp_path / "live.mp4"),
                "pid": 888888,
                "ffmpeg_pid": 888889,
                "started_at": time.time(),
                "analyze": True,
            }
        ),
        encoding="utf-8",
    )

    kill_calls: list[tuple[int, int]] = []
    monkeypatch.setattr("android_autopilot.stream.os.kill", lambda pid, sig: kill_calls.append((pid, sig)))
    monkeypatch.setattr("android_autopilot.stream._pid_alive", lambda pid: pid == 888888)
    monkeypatch.setattr("android_autopilot.daemon.is_daemon_running", lambda *a, **kw: False)

    # Case 1: daemon not reachable via socket, PID alive -> MUST NOT kill daemon PID!
    mgr = RecordManager()
    res = mgr.stop_recording("TEE_DAEMON")
    assert res["ok"] is False
    assert res["error_code"] == "daemon_owned_recording"
    assert kill_calls == []
    assert state_file.is_file()

    # Case 2: daemon IS reachable -> forwards stop cleanly over daemon socket, still NEVER calls os.kill
    forwarded: list[dict] = []
    monkeypatch.setattr("android_autopilot.daemon.is_daemon_running", lambda *a, **kw: True)

    def _fake_send(payload, **kw):
        forwarded.append(payload)
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": json.dumps({"ok": True, "serial": "TEE_DAEMON", "recording": False, "mode": "stream_tee", "path": str(tmp_path / "live.mp4"), "bytes": 4096, "duration_ms": 250.0}),
            "stderr": "",
        }

    monkeypatch.setattr("android_autopilot.daemon.send_daemon_request", _fake_send)
    res_fwd = mgr.stop_recording("TEE_DAEMON", analyze=False)
    assert res_fwd["ok"] is True
    assert res_fwd["mode"] == "stream_tee"
    assert kill_calls == []
    assert forwarded[0]["action"] == "exec"
    assert "--no-analyze" in forwarded[0]["argv"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_record_manager_stream_tee_portrait_and_odd_max_size_even_dimensions(monkeypatch, tmp_path):
    """Portrait 108x240 frames with odd max_size=127 must downscale-only and stay even for libx264/yuv420p."""
    mgr = StreamManager()
    slot = FrameSlot()

    class _FakeWorker:
        def __init__(self):
            self.slot = slot

        def is_running(self):
            return True

    mgr._workers["ODD_DEV"] = _FakeWorker()  # type: ignore[assignment]
    monkeypatch.setattr("android_autopilot.stream.get_stream_manager", lambda: mgr)

    rec_mgr = RecordManager()
    out_mp4 = tmp_path / "portrait_odd.mp4"
    start_res = rec_mgr.start_recording("ODD_DEV", output_path=str(out_mp4), max_size=127, fps=10, analyze=False)
    assert start_res["ok"] is True

    jpg = _make_jpeg_bytes(108, 240, (60, 120, 180))
    t0 = time.time()
    for i in range(4):
        slot.put(jpg, timestamp=t0 + i * 0.1)
        time.sleep(0.02)

    stop_res = rec_mgr.stop_recording("ODD_DEV")
    assert stop_res["ok"] is True
    assert out_mp4.is_file() and stop_res["bytes"] > 0

