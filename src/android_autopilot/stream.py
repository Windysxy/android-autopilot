from __future__ import annotations

import collections
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image

from .device import find_adb, get_cached_window_size, run_adb
from .visual_ops import TemporalAnalyzer, analyze_video_file, frame_fingerprint

_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"
_REMOTE_SCRCPY_JAR = "/data/local/tmp/scrcpy-server.jar"
_BACKOFF_STEPS = (0.2, 0.5, 1.0, 2.0)


def _safe_serial(serial: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", (serial or "default").strip() or "default")


def generate_scid() -> str:
    """Return an 8-hex-digit strictly non-negative 31-bit scrcpy scid (`0x00000000..0x7fffffff`)."""
    return f"{secrets.randbits(31):08x}"


def _parse_jpeg_size(data: bytes) -> tuple[int, int]:
    """Fast JPEG SOF header parser to read `(width, height)` without full decode."""
    if len(data) < 4 or data[:2] != _JPEG_SOI:
        return (0, 0)
    pos = 2
    n = len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            break
        # SOF0..SOF3, SOF5..SOF7, SOF9..SOF11, SOF13..SOF15
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if seg_len >= 7:
                h, w = struct.unpack(">HH", data[pos + 3 : pos + 7])
                return (int(w), int(h))
            break
        pos += seg_len
    return (0, 0)


@dataclass
class FrameData:
    frame_id: str
    seq: int
    timestamp: float
    jpeg_bytes: bytes
    width: int
    height: int
    screen_size: Optional[tuple[int, int]] = None
    fingerprint_48: Optional[bytes] = None
    fg_pkg: Optional[str] = None

    def to_pil(self) -> Image.Image:
        img = Image.open(io.BytesIO(self.jpeg_bytes))
        img.load()
        return img

    def get_fingerprint(self) -> bytes:
        if self.fingerprint_48 is None:
            self.fingerprint_48 = frame_fingerprint(self.to_pil())
        return self.fingerprint_48


class MjpegParser:
    """Incremental parser extracting complete JPEG frames (`\\xff\\xd8 ... \\xff\\xd9`)."""

    def __init__(self, max_buffer_bytes: int = 8 * 1024 * 1024) -> None:
        self._buf = bytearray()
        self._max_buffer_bytes = max(65536, int(max_buffer_bytes))

    def feed(self, chunk: bytes) -> list[bytes]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        frames: list[bytes] = []

        while True:
            start = self._buf.find(_JPEG_SOI)
            if start == -1:
                # Keep trailing 0xFF in case SOI spans chunk boundary
                if self._buf and self._buf[-1] == 0xFF:
                    del self._buf[:-1]
                else:
                    self._buf.clear()
                break
            if start > 0:
                del self._buf[:start]

            end = self._buf.find(_JPEG_EOI, 2)
            if end == -1:
                if len(self._buf) > self._max_buffer_bytes:
                    self._buf.clear()
                break

            frames.append(bytes(self._buf[: end + 2]))
            del self._buf[: end + 2]

        return frames

    def clear(self) -> None:
        self._buf.clear()


class FrameSlot:
    """Thread-safe latest-frame memory slot with bounded recent-frame ring and tee hooks."""

    def __init__(self, max_recent: int = 16) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._latest: Optional[FrameData] = None
        self._seq: int = 0
        self._max_recent = max(1, int(max_recent))
        self._recent: collections.OrderedDict[str, FrameData] = collections.OrderedDict()
        self._sinks: list[Callable[[FrameData], None]] = []

    def put(
        self,
        jpeg_bytes: bytes,
        width: int = 0,
        height: int = 0,
        screen_size: Optional[tuple[int, int]] = None,
        fingerprint_48: Optional[bytes] = None,
        fg_pkg: Optional[str] = None,
        timestamp: Optional[float] = None,
    ) -> FrameData:
        if width <= 0 or height <= 0:
            pw, ph = _parse_jpeg_size(jpeg_bytes)
            if pw > 0 and ph > 0:
                width, height = pw, ph
            else:
                try:
                    with Image.open(io.BytesIO(jpeg_bytes)) as im:
                        width, height = im.size
                except Exception:
                    width, height = max(0, width), max(0, height)

        ts = time.time() if timestamp is None else float(timestamp)
        with self._cond:
            self._seq += 1
            fid = f"frm_{self._seq:06d}_{uuid.uuid4().hex[:6]}"
            frame = FrameData(
                frame_id=fid,
                seq=self._seq,
                timestamp=ts,
                jpeg_bytes=jpeg_bytes,
                width=int(width),
                height=int(height),
                screen_size=screen_size,
                fingerprint_48=fingerprint_48,
                fg_pkg=fg_pkg,
            )
            self._latest = frame
            self._recent[fid] = frame
            while len(self._recent) > self._max_recent:
                self._recent.popitem(last=False)
            sinks = list(self._sinks)
            self._cond.notify_all()

        for cb in sinks:
            try:
                cb(frame)
            except Exception:
                pass
        return frame

    def get_latest(self, max_age_ms: float = 1500.0) -> Optional[FrameData]:
        with self._lock:
            frame = self._latest
            if frame is None:
                return None
            if max_age_ms > 0:
                age_ms = (time.time() - frame.timestamp) * 1000.0
                if age_ms > max_age_ms:
                    return None
            return frame

    def wait_next(self, after_seq: int, timeout_s: float) -> Optional[FrameData]:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            while self._latest is None or self._latest.seq <= after_seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)
            return self._latest

    def get_by_id(self, frame_id: str) -> Optional[FrameData]:
        with self._lock:
            return self._recent.get(frame_id)

    def attach_sink(self, callback: Callable[[FrameData], None]) -> None:
        with self._lock:
            if callback not in self._sinks:
                self._sinks.append(callback)

    def detach_sink(self, callback: Callable[[FrameData], None]) -> None:
        with self._lock:
            try:
                self._sinks.remove(callback)
            except ValueError:
                pass

    def stats(self) -> dict[str, Any]:
        with self._lock:
            latest = self._latest
            age_ms = round((time.time() - latest.timestamp) * 1000.0, 1) if latest is not None else None
            return {
                "seq": self._seq,
                "has_frame": latest is not None,
                "recent_count": len(self._recent),
                "sinks_count": len(self._sinks),
                "latest_frame_id": latest.frame_id if latest is not None else None,
                "age_ms": age_ms,
                "size": [latest.width, latest.height] if latest is not None else None,
                "screen_size": list(latest.screen_size) if (latest is not None and latest.screen_size) else None,
            }


class TeeFrameSink:
    """Bounded drop-oldest asynchronous sink so slow recorder I/O never stalls FrameSlot."""

    def __init__(self, consumer: Callable[[FrameData], None], maxsize: int = 2) -> None:
        self._consumer = consumer
        self._queue: collections.deque[FrameData] = collections.deque(maxlen=max(1, int(maxsize)))
        self._cond = threading.Condition()
        self._closed = False
        self.dropped_frames = 0
        self.processed_frames = 0
        self.last_error: Optional[str] = None
        self._thread = threading.Thread(target=self._run, name="aap-tee-sink", daemon=True)
        self._thread.start()

    def on_frame(self, frame: FrameData) -> None:
        with self._cond:
            if self._closed:
                return
            if len(self._queue) == self._queue.maxlen:
                self.dropped_frames += 1
            self._queue.append(frame)
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed:
                    self._cond.wait(timeout=0.5)
                if not self._queue and self._closed:
                    return
                frame = self._queue.popleft()
            try:
                self._consumer(frame)
                self.processed_frames += 1
            except Exception as exc:
                self.last_error = str(exc)

    def close(self, timeout: float = 5.0) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        self._thread.join(timeout=timeout)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def discover_scrcpy_server() -> tuple[Optional[str], Optional[str], dict[str, bool]]:
    """Locate `scrcpy-server` jar, detect scrcpy version, and inspect supported server options."""
    jar_path: Optional[str] = None
    env_jar = (os.environ.get("AAP_SCRCPY_SERVER_JAR") or "").strip()
    if env_jar and os.path.isfile(env_jar):
        jar_path = env_jar

    scrcpy_bin = shutil.which("scrcpy")
    if jar_path is None:
        candidates: list[Path] = []
        if scrcpy_bin:
            resolved_bin = Path(scrcpy_bin).resolve()
            candidates.append(resolved_bin.parent.parent / "share" / "scrcpy" / "scrcpy-server")
            candidates.append(Path(scrcpy_bin).parent.parent / "share" / "scrcpy" / "scrcpy-server")
        candidates.extend(
            [
                Path("/opt/homebrew/share/scrcpy/scrcpy-server"),
                Path("/usr/local/share/scrcpy/scrcpy-server"),
                Path("/usr/share/scrcpy/scrcpy-server"),
            ]
        )
        for cand in candidates:
            if cand.is_file():
                jar_path = str(cand)
                break

    version: Optional[str] = None
    if scrcpy_bin:
        try:
            res = subprocess.run([scrcpy_bin, "--version"], capture_output=True, text=True, timeout=3.0, check=False)
            first = (res.stdout or "").splitlines()[0].strip() if res.stdout else ""
            m = re.search(r"scrcpy\s+([0-9]+(?:\.[0-9]+)+)", first)
            if m:
                version = m.group(1)
        except Exception:
            pass

    caps = {"raw_stream": True, "send_codec_meta": False, "send_dummy_byte": True}
    if jar_path:
        try:
            with zipfile.ZipFile(jar_path, "r") as zf:
                dex = zf.read("classes.dex")
            caps["raw_stream"] = b"raw_stream" in dex
            caps["send_codec_meta"] = b"send_codec_meta" in dex
            caps["send_dummy_byte"] = b"send_dummy_byte" in dex
            if not version:
                # Best-effort version extraction from jar path (e.g. Cellar/scrcpy/5.0.1/...)
                m_path = re.search(r"/scrcpy/([0-9]+(?:\.[0-9]+)+)/", str(Path(jar_path).resolve()))
                if m_path:
                    version = m_path.group(1)
        except Exception:
            pass

    return jar_path, (version or "3.0"), caps


def _terminate_proc(proc: Optional[subprocess.Popen[Any]], timeout: float = 2.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
    except Exception:
        pass


class AndroidStreamWorker:
    """Background daemon thread continuously decoding device video into a `FrameSlot`."""

    def __init__(self, serial: str, max_size: int = 540, fps: int = 15) -> None:
        self.serial = serial
        self.max_size = max(120, int(max_size))
        self.fps = max(1, min(60, int(fps)))
        self.slot = FrameSlot(max_recent=16)
        self.backend: str = "starting"
        self.degraded: bool = False
        self.last_error: Optional[str] = None
        self.reconnects: int = 0
        self.frames_received: int = 0
        self.started_at: float = time.monotonic()

        self._stop_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._active_procs: list[subprocess.Popen[Any]] = []
        self._active_forward_port: Optional[int] = None
        self._scrcpy_pushed = False
        self._screen_size: Optional[tuple[int, int]] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"aap-stream-{_safe_serial(self.serial)}",
            daemon=True,
        )
        self._thread.start()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._cleanup_active_resources()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _register_proc(self, proc: subprocess.Popen[Any]) -> None:
        with self._proc_lock:
            self._active_procs.append(proc)

    def _cleanup_active_resources(self) -> None:
        with self._proc_lock:
            procs = list(self._active_procs)
            self._active_procs.clear()
            port = self._active_forward_port
            self._active_forward_port = None
        for p in procs:
            _terminate_proc(p, timeout=1.5)
        if port is not None:
            try:
                run_adb(["forward", "--remove", f"tcp:{port}"], serial=self.serial, timeout=5.0, check=False)
            except Exception:
                pass

    def _refresh_screen_size(self) -> Optional[tuple[int, int]]:
        cached = get_cached_window_size(self.serial)
        if cached and cached[0] > 0 and cached[1] > 0:
            self._screen_size = cached
            return cached
        try:
            from .inspect import get_screen_size

            sz = get_screen_size(self.serial)
            if sz and sz[0] > 0 and sz[1] > 0:
                self._screen_size = sz
                return sz
        except Exception:
            pass
        return self._screen_size

    def _run_loop(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.backend = "degraded"
            self.degraded = True
            self.last_error = "ffmpeg not found in PATH; stream degraded to adb screencap fallback."
            self._stop_event.wait()
            return

        attempt = 0
        prefer_scrcpy = True
        scrcpy_cooldown_until = 0.0
        while not self._stop_event.is_set():
            got_frame = False
            try:
                self._refresh_screen_size()
                if prefer_scrcpy and time.monotonic() >= scrcpy_cooldown_until:
                    jar_path, version, caps = discover_scrcpy_server()
                    if jar_path:
                        try:
                            got_frame = self._run_scrcpy_session(ffmpeg, jar_path, version or "3.0", caps)
                        except Exception as exc:
                            self.last_error = str(exc)
                            got_frame = False
                        finally:
                            self._cleanup_active_resources()
                        if not got_frame:
                            scrcpy_cooldown_until = time.monotonic() + 30.0
                    else:
                        prefer_scrcpy = False
                        self.last_error = "scrcpy-server not found; falling back to adb screenrecord."

                if not got_frame and not self._stop_event.is_set():
                    try:
                        got_frame = self._run_screenrecord_session(ffmpeg)
                    finally:
                        self._cleanup_active_resources()
            except Exception as exc:
                self.last_error = str(exc)
                self.degraded = True
                self.backend = "degraded"
            finally:
                self._cleanup_active_resources()

            if self._stop_event.is_set():
                break

            if got_frame:
                attempt = 0
            else:
                self.degraded = True
                self.backend = "degraded"
                attempt += 1
            self.reconnects += 1
            backoff = _BACKOFF_STEPS[min(attempt, len(_BACKOFF_STEPS) - 1)]
            self._stop_event.wait(timeout=backoff)

    def _ensure_scrcpy_pushed(self, jar_path: str) -> None:
        if self._scrcpy_pushed:
            return
        res = run_adb(["push", jar_path, _REMOTE_SCRCPY_JAR], serial=self.serial, timeout=15.0, check=False)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"Failed to push scrcpy-server: {err}")
        self._scrcpy_pushed = True

    def _run_scrcpy_session(
        self,
        ffmpeg: str,
        jar_path: str,
        version: str,
        caps: dict[str, bool],
    ) -> bool:
        self._ensure_scrcpy_pushed(jar_path)
        adb = find_adb()
        port = _find_free_port()
        scid = generate_scid()

        fwd = run_adb(["forward", f"tcp:{port}", f"localabstract:scrcpy_{scid}"], serial=self.serial, timeout=8.0, check=False)
        if fwd.returncode != 0:
            raise RuntimeError(f"adb forward failed: {(fwd.stderr or fwd.stdout or '').strip()}")

        with self._proc_lock:
            self._active_forward_port = port

        server_args = [
            f"CLASSPATH={_REMOTE_SCRCPY_JAR}",
            "app_process",
            "/",
            "com.genymobile.scrcpy.Server",
            version,
            f"scid={scid}",
            "log_level=error",
            "tunnel_forward=true",
            "audio=false",
            "control=false",
            "cleanup=false",
            f"max_size={self.max_size}",
            f"max_fps={self.fps}",
        ]
        if caps.get("raw_stream"):
            server_args.append("raw_stream=true")
        else:
            server_args.extend(["send_frame_meta=false", "send_device_meta=false"])
            if caps.get("send_codec_meta"):
                server_args.append("send_codec_meta=false")
            if caps.get("send_dummy_byte"):
                server_args.append("send_dummy_byte=false")

        server_cmd = [adb, "-s", self.serial, "shell", " ".join(server_args)]
        server_proc = subprocess.Popen(
            server_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._register_proc(server_proc)

        # Wait briefly and connect to forwarded TCP stream
        sock: Optional[socket.socket] = None
        first = b""
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline and not self._stop_event.is_set():
            if server_proc.poll() is not None:
                raise RuntimeError(f"scrcpy-server exited prematurely (exit {server_proc.returncode})")
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=1.0)
                s.settimeout(2.0)
                # Peek or read initial bytes to confirm server accepted the tunnel
                first = s.recv(4096)
                if first:
                    sock = s
                    break
                s.close()
                time.sleep(0.08)
            except OSError:
                time.sleep(0.08)
            except Exception:
                time.sleep(0.08)

        if sock is None:
            raise RuntimeError("Timed out connecting to scrcpy-server H.264 stream")

        ffmpeg_cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "h264",
            "-i",
            "pipe:0",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "5",
            "pipe:1",
        ]
        ff_proc = subprocess.Popen(
            ffmpeg_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._register_proc(ff_proc)

        def _pump_h264() -> None:
            try:
                assert ff_proc.stdin is not None
                ff_proc.stdin.write(first)
                ff_proc.stdin.flush()
                sock.settimeout(1.5)
                while not self._stop_event.is_set():
                    try:
                        data = sock.recv(65536)
                    except socket.timeout:
                        if server_proc.poll() is not None:
                            break
                        continue
                    if not data:
                        break
                    ff_proc.stdin.write(data)
            except Exception:
                pass
            finally:
                try:
                    sock.close()
                except Exception:
                    pass
                try:
                    if ff_proc.stdin:
                        ff_proc.stdin.close()
                except Exception:
                    pass

        pump_thread = threading.Thread(target=_pump_h264, name="aap-h264-pump", daemon=True)
        pump_thread.start()

        self.backend = "scrcpy_server"
        self.degraded = False
        self.last_error = None
        got_any = self._consume_mjpeg_pipe(ff_proc)
        pump_thread.join(timeout=1.5)
        return got_any

    def _run_screenrecord_session(self, ffmpeg: str) -> bool:
        adb = find_adb()
        size_args: list[str] = []
        if self._screen_size and self._screen_size[0] > 0 and self._screen_size[1] > 0:
            sw, sh = self._screen_size
            if max(sw, sh) > self.max_size:
                ratio = self.max_size / float(max(sw, sh))
                tw = max(16, (int(round(sw * ratio)) // 2) * 2)
                th = max(16, (int(round(sh * ratio)) // 2) * 2)
            else:
                tw, th = (sw // 2) * 2, (sh // 2) * 2
            size_args = ["--size", f"{tw}x{th}"]

        sr_cmd = [adb, "-s", self.serial, "exec-out", "screenrecord", "--output-format=h264", *size_args, "-"]
        sr_proc = subprocess.Popen(sr_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._register_proc(sr_proc)

        ff_cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "h264",
            "-i",
            "pipe:0",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "5",
            "pipe:1",
        ]
        ff_proc = subprocess.Popen(ff_cmd, stdin=sr_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._register_proc(ff_proc)
        if sr_proc.stdout is not None:
            sr_proc.stdout.close()

        self.backend = "screenrecord"
        self.degraded = False
        self.last_error = None
        return self._consume_mjpeg_pipe(ff_proc)

    def _consume_mjpeg_pipe(self, ff_proc: subprocess.Popen[Any]) -> bool:
        parser = MjpegParser()
        got_any = False
        assert ff_proc.stdout is not None
        while not self._stop_event.is_set():
            chunk = ff_proc.stdout.read(65536)
            if not chunk:
                break
            for jpeg in parser.feed(chunk):
                self.slot.put(jpeg, screen_size=self._screen_size)
                self.frames_received += 1
                got_any = True
        return got_any

    def status(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "running": self.is_running(),
            "backend": self.backend,
            "degraded": self.degraded,
            "last_error": self.last_error,
            "max_size": self.max_size,
            "fps": self.fps,
            "frames_received": self.frames_received,
            "reconnects": self.reconnects,
            "uptime_sec": round(time.monotonic() - self.started_at, 1),
            "slot": self.slot.stats(),
        }


class StreamManager:
    """Process-local singleton managing per-serial background video streams."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: dict[str, AndroidStreamWorker] = {}

    def start_stream(self, serial: str, max_size: int = 540, fps: int = 15) -> dict[str, Any]:
        with self._lock:
            existing = self._workers.get(serial)
            if existing is not None and existing.is_running():
                st = existing.status()
                st["already_running"] = True
                return {"ok": True, **st}
            worker = AndroidStreamWorker(serial=serial, max_size=max_size, fps=fps)
            self._workers[serial] = worker
            worker.start()
        st = worker.status()
        st["already_running"] = False
        return {"ok": True, **st}

    def stop_stream(self, serial: str) -> dict[str, Any]:
        with self._lock:
            worker = self._workers.pop(serial, None)
        if worker is None:
            return {"ok": True, "serial": serial, "stopped": False}
        worker.stop()
        return {"ok": True, "serial": serial, "stopped": True}

    def stop_all(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for w in workers:
            try:
                w.stop()
            except Exception:
                pass

    def status(self, serial: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            if serial is not None:
                w = self._workers.get(serial)
                return {
                    "ok": True,
                    "serial": serial,
                    "active": w is not None and w.is_running(),
                    "stream": w.status() if w is not None else None,
                }
            streams = {s: w.status() for s, w in sorted(self._workers.items())}
            return {"ok": True, "count": len(streams), "streams": streams}

    def get_slot(self, serial: str) -> Optional[FrameSlot]:
        with self._lock:
            w = self._workers.get(serial)
            if w is None or not w.is_running():
                return None
            return w.slot

    def get_frame_by_id(self, frame_id: str) -> Optional[tuple[str, FrameData]]:
        with self._lock:
            workers = list(self._workers.items())
        for serial, w in workers:
            frame = w.slot.get_by_id(frame_id)
            if frame is not None:
                return (serial, frame)
        return None


@dataclass
class _ActiveRecording:
    serial: str
    mode: str
    path: str
    started_at: float
    max_size: int
    fps: int
    analyze: bool
    proc: Optional[subprocess.Popen[Any]] = None
    slot: Optional[FrameSlot] = None
    sink: Optional[TeeFrameSink] = None
    analyzer: Optional[TemporalAnalyzer] = None
    remote_path: Optional[str] = None
    frames_written: int = 0
    first_frame_ts: Optional[float] = None


def _records_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "android-autopilot-records"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _record_state_path(serial: str) -> Path:
    return _records_dir() / f"{_safe_serial(serial)}.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class RecordManager:
    """Manages active MP4 screen recordings (stream_tee inside daemon or scrcpy/screenrecord fallback)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, _ActiveRecording] = {}

    def _save_state_file(self, serial: str, payload: dict[str, Any]) -> None:
        try:
            _record_state_path(serial).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _load_state_file(self, serial: str) -> Optional[dict[str, Any]]:
        p = _record_state_path(serial)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _clear_state_file(self, serial: str) -> None:
        p = _record_state_path(serial)
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass

    def start_recording(
        self,
        serial: str,
        output_path: Optional[str] = None,
        max_size: int = 540,
        fps: int = 20,
        analyze: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            if serial in self._sessions:
                raise RuntimeError(f"Recording already active for device {serial!r}. Stop it first with `aap record stop`.")
            persisted = self._load_state_file(serial)
            if persisted and _pid_alive(int(persisted.get("pid") or 0)):
                raise RuntimeError(
                    f"Recording already active for device {serial!r} (pid={persisted.get('pid')}). "
                    "Stop it first with `aap record stop`."
                )

        if output_path:
            dest = Path(output_path).expanduser().resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
        else:
            dest = _records_dir() / f"{_safe_serial(serial)}-{int(time.time() * 1000)}.mp4"

        eff_max_size = max(120, int(max_size))
        eff_fps = max(1, min(60, int(fps)))
        ffmpeg = shutil.which("ffmpeg")
        slot = get_stream_manager().get_slot(serial)

        # Mode 1: zero-extra-device-load stream_tee when live daemon FrameSlot + ffmpeg are active
        if slot is not None and ffmpeg:
            vf_filter = (
                f"scale='min(iw,{eff_max_size})':'min(ih,{eff_max_size})':force_original_aspect_ratio=decrease,"
                "scale=trunc(iw/2)*2:trunc(ih/2)*2"
            )
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-r",
                str(eff_fps),
                "-i",
                "pipe:0",
                "-vf",
                vf_filter,
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-y",
                str(dest),
            ]
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            analyzer = TemporalAnalyzer() if analyze else None
            rec = _ActiveRecording(
                serial=serial,
                mode="stream_tee",
                path=str(dest),
                started_at=time.time(),
                max_size=eff_max_size,
                fps=eff_fps,
                analyze=analyze,
                proc=proc,
                slot=slot,
                analyzer=analyzer,
            )

            def _consume_frame(frame: FrameData) -> None:
                if rec.first_frame_ts is None:
                    rec.first_frame_ts = frame.timestamp
                if proc.stdin is not None and proc.poll() is None:
                    proc.stdin.write(frame.jpeg_bytes)
                    proc.stdin.flush()
                    rec.frames_written += 1
                if analyzer is not None:
                    ts_ms = max(0.0, (frame.timestamp - rec.first_frame_ts) * 1000.0)
                    analyzer.add_frame(frame.get_fingerprint(), ts_ms)

            sink = TeeFrameSink(_consume_frame, maxsize=2)
            rec.sink = sink
            slot.attach_sink(sink.on_frame)

            # Seed immediately with latest frame if available so short recordings never produce 0-frame MP4s
            latest = slot.get_latest(max_age_ms=1500.0)
            if latest is not None:
                sink.on_frame(latest)

            with self._lock:
                self._sessions[serial] = rec

            self._save_state_file(
                serial,
                {
                    "serial": serial,
                    "mode": "stream_tee",
                    "path": str(dest),
                    "pid": os.getpid(),
                    "ffmpeg_pid": proc.pid,
                    "started_at": rec.started_at,
                    "max_size": eff_max_size,
                    "fps": eff_fps,
                    "analyze": analyze,
                },
            )
            return {
                "ok": True,
                "serial": serial,
                "recording": True,
                "mode": "stream_tee",
                "path": str(dest),
                "max_size": eff_max_size,
                "fps": eff_fps,
                "analyze": analyze,
            }

        # Mode 2: scrcpy fallback (or adb screenrecord if scrcpy unavailable)
        scrcpy_bin = shutil.which("scrcpy")
        if scrcpy_bin:
            cmd = [
                scrcpy_bin,
                "--serial",
                serial,
                "--no-audio",
                "--no-playback",
                "--no-window",
                "--max-size",
                str(eff_max_size),
                "--max-fps",
                str(eff_fps),
                "--record",
                str(dest),
            ]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            mode = "scrcpy"
            remote_path = None
        else:
            adb = find_adb()
            remote_path = f"/sdcard/aap_rec_{int(time.time() * 1000)}.mp4"
            cmd = [adb, "-s", serial, "shell", "screenrecord", remote_path]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            mode = "adb_screenrecord"

        started_at = time.time()
        rec = _ActiveRecording(
            serial=serial,
            mode=mode,
            path=str(dest),
            started_at=started_at,
            max_size=eff_max_size,
            fps=eff_fps,
            analyze=analyze,
            proc=proc,
            remote_path=remote_path,
        )
        with self._lock:
            self._sessions[serial] = rec

        self._save_state_file(
            serial,
            {
                "serial": serial,
                "mode": mode,
                "path": str(dest),
                "remote_path": remote_path,
                "pid": proc.pid,
                "started_at": started_at,
                "max_size": eff_max_size,
                "fps": eff_fps,
                "analyze": analyze,
            },
        )
        return {
            "ok": True,
            "serial": serial,
            "recording": True,
            "mode": mode,
            "path": str(dest),
            "pid": proc.pid,
            "max_size": eff_max_size,
            "fps": eff_fps,
            "analyze": analyze,
        }

    def stop_recording(self, serial: str, analyze: Optional[bool] = None) -> dict[str, Any]:
        with self._lock:
            rec = self._sessions.pop(serial, None)

        if rec is not None:
            eff_analyze = rec.analyze if analyze is None else bool(analyze)
            duration_ms = round(max(0.0, (time.time() - rec.started_at) * 1000.0), 1)
            analysis: Optional[dict[str, Any]] = None
            analysis_error: Optional[str] = None

            if rec.mode == "stream_tee":
                if rec.slot is not None and rec.sink is not None:
                    rec.slot.detach_sink(rec.sink.on_frame)
                if rec.sink is not None:
                    rec.sink.close(timeout=5.0)
                if rec.proc is not None:
                    try:
                        if rec.proc.stdin is not None:
                            rec.proc.stdin.close()
                    except Exception:
                        pass
                    try:
                        rec.proc.wait(timeout=10.0)
                    except subprocess.TimeoutExpired:
                        _terminate_proc(rec.proc, timeout=2.0)

                if eff_analyze:
                    if rec.analyzer is not None:
                        analysis = rec.analyzer.summary(analyze_elapsed_ms=0.0)
                    elif Path(rec.path).is_file() and Path(rec.path).stat().st_size > 0:
                        try:
                            analysis = analyze_video_file(rec.path)
                        except Exception as exc:
                            analysis_error = str(exc)
            elif rec.mode == "scrcpy":
                if rec.proc is not None and rec.proc.poll() is None:
                    try:
                        rec.proc.send_signal(signal.SIGINT)
                        rec.proc.wait(timeout=8.0)
                    except Exception:
                        _terminate_proc(rec.proc, timeout=2.0)
                if eff_analyze and Path(rec.path).is_file() and Path(rec.path).stat().st_size > 0:
                    try:
                        analysis = analyze_video_file(rec.path)
                    except Exception as exc:
                        analysis_error = str(exc)
            elif rec.mode == "adb_screenrecord":
                try:
                    run_adb(["shell", "pkill", "-2", "screenrecord"], serial=serial, timeout=5.0, check=False)
                except Exception:
                    pass
                if rec.proc is not None:
                    try:
                        rec.proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        _terminate_proc(rec.proc, timeout=2.0)
                if rec.remote_path:
                    time.sleep(0.3)
                    run_adb(["pull", rec.remote_path, rec.path], serial=serial, timeout=30.0, check=False)
                    run_adb(["shell", "rm", "-f", rec.remote_path], serial=serial, timeout=5.0, check=False)
                if eff_analyze and Path(rec.path).is_file() and Path(rec.path).stat().st_size > 0:
                    try:
                        analysis = analyze_video_file(rec.path)
                    except Exception as exc:
                        analysis_error = str(exc)

            self._clear_state_file(serial)
            file_bytes = Path(rec.path).stat().st_size if Path(rec.path).is_file() else 0
            payload: dict[str, Any] = {
                "ok": True,
                "serial": serial,
                "recording": False,
                "mode": rec.mode,
                "path": rec.path,
                "bytes": file_bytes,
                "duration_ms": duration_ms,
            }
            if rec.mode == "stream_tee":
                payload["frames_written"] = rec.frames_written
                if rec.sink is not None:
                    payload["dropped_frames"] = rec.sink.dropped_frames
            if analysis is not None:
                payload["analysis"] = analysis
            if analysis_error is not None:
                payload["analysis_error"] = analysis_error
            return payload

        # Fallback: stop a persisted cross-process recording (e.g. started with --no-daemon)
        state = self._load_state_file(serial)
        if state is None:
            return {
                "ok": False,
                "serial": serial,
                "recording": False,
                "error": f"No active recording found for device {serial!r}.",
            }

        mode = str(state.get("mode") or "scrcpy")
        path = str(state.get("path") or "")
        pid = int(state.get("pid") or 0)
        started_at = float(state.get("started_at") or time.time())
        remote_path = state.get("remote_path")
        eff_analyze = bool(state.get("analyze", True)) if analyze is None else bool(analyze)

        # NEVER signal the daemon PID when stopping a daemon-owned stream_tee recording from outside!
        if mode == "stream_tee":
            try:
                from .daemon import is_daemon_running, send_daemon_request

                if is_daemon_running():
                    fwd_argv = ["-s", serial, "--json", "record", "stop"]
                    if analyze is True:
                        fwd_argv.append("--analyze")
                    elif analyze is False:
                        fwd_argv.append("--no-analyze")
                    resp = send_daemon_request(
                        {"action": "exec", "argv": fwd_argv, "env": {}, "cwd": None},
                        timeout=30.0,
                    )
                    if resp.get("stdout"):
                        parsed = json.loads(resp["stdout"])
                        if isinstance(parsed, dict):
                            return parsed
            except Exception:
                pass

            if pid > 0 and _pid_alive(pid):
                return {
                    "ok": False,
                    "serial": serial,
                    "recording": True,
                    "mode": "stream_tee",
                    "error_code": "daemon_owned_recording",
                    "error": (
                        f"Active stream_tee recording for {serial!r} is owned by the running daemon (pid={pid}). "
                        "Stop it via `aap record stop` without `--no-daemon`."
                    ),
                }
            self._clear_state_file(serial)
            return {
                "ok": False,
                "serial": serial,
                "recording": False,
                "mode": "stream_tee",
                "error": f"Stale stream_tee recording state for {serial!r} cleared (daemon pid={pid} is no longer running).",
            }

        if mode == "adb_screenrecord":
            try:
                run_adb(["shell", "pkill", "-2", "screenrecord"], serial=serial, timeout=5.0, check=False)
            except Exception:
                pass
        if pid > 0 and pid != os.getpid() and _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGINT)
            except OSError:
                pass
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and _pid_alive(pid):
                time.sleep(0.1)
            if _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass

        if mode == "adb_screenrecord" and remote_path and path:
            time.sleep(0.3)
            run_adb(["pull", str(remote_path), path], serial=serial, timeout=30.0, check=False)
            run_adb(["shell", "rm", "-f", str(remote_path)], serial=serial, timeout=5.0, check=False)

        self._clear_state_file(serial)
        duration_ms = round(max(0.0, (time.time() - started_at) * 1000.0), 1)
        file_bytes = Path(path).stat().st_size if (path and Path(path).is_file()) else 0

        analysis = None
        analysis_error = None
        if eff_analyze and path and Path(path).is_file() and file_bytes > 0:
            try:
                analysis = analyze_video_file(path)
            except Exception as exc:
                analysis_error = str(exc)

        payload = {
            "ok": True,
            "serial": serial,
            "recording": False,
            "mode": mode,
            "path": path,
            "bytes": file_bytes,
            "duration_ms": duration_ms,
        }
        if analysis is not None:
            payload["analysis"] = analysis
        if analysis_error is not None:
            payload["analysis_error"] = analysis_error
        return payload

    def status(self, serial: Optional[str] = None) -> dict[str, Any]:
        recordings: dict[str, dict[str, Any]] = {}
        with self._lock:
            for s, rec in self._sessions.items():
                recordings[s] = {
                    "serial": s,
                    "recording": True,
                    "mode": rec.mode,
                    "path": rec.path,
                    "max_size": rec.max_size,
                    "fps": rec.fps,
                    "analyze": rec.analyze,
                    "elapsed_ms": round(max(0.0, (time.time() - rec.started_at) * 1000.0), 1),
                    "frames_written": rec.frames_written if rec.mode == "stream_tee" else None,
                }

        # Include persisted cross-process recordings that are still alive
        try:
            for fp in _records_dir().glob("*.json"):
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                s = str(data.get("serial") or "")
                if not s or s in recordings:
                    continue
                pid = int(data.get("pid") or 0)
                if _pid_alive(pid):
                    recordings[s] = {
                        "serial": s,
                        "recording": True,
                        "mode": data.get("mode"),
                        "path": data.get("path"),
                        "pid": pid,
                        "max_size": data.get("max_size"),
                        "fps": data.get("fps"),
                        "analyze": bool(data.get("analyze", True)),
                        "elapsed_ms": round(
                            max(0.0, (time.time() - float(data.get("started_at") or time.time())) * 1000.0),
                            1,
                        ),
                    }
        except OSError:
            pass

        if serial is not None:
            info = recordings.get(serial)
            return {
                "ok": True,
                "serial": serial,
                "recording": info is not None,
                "session": info,
            }
        return {"ok": True, "count": len(recordings), "recordings": recordings}

    def stop_all(self) -> None:
        with self._lock:
            serials = list(self._sessions.keys())
        for s in serials:
            try:
                self.stop_recording(s, analyze=False)
            except Exception:
                pass


_STREAM_MANAGER = StreamManager()
_RECORD_MANAGER = RecordManager()


def get_stream_manager() -> StreamManager:
    return _STREAM_MANAGER


def get_record_manager() -> RecordManager:
    return _RECORD_MANAGER
