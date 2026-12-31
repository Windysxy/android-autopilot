from __future__ import annotations

import contextlib
import io
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

DEFAULT_IDLE_TIMEOUT = 1800  # 30 minutes
_EXCLUDED_ENV_KEYS = frozenset({"AAP_DAEMON_SOCKET", "AAP_NO_DAEMON"})


def default_socket_path() -> str:
    env_path = os.environ.get("AAP_DAEMON_SOCKET")
    if env_path:
        return env_path
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return str(Path(tempfile.gettempdir()) / f"android-autopilot-daemon-{uid}.sock")


def _pid_path(socket_path: str) -> str:
    return f"{socket_path}.pid"


def _recv_json_line(conn: socket.socket) -> dict[str, Any]:
    chunks: list[bytes] = []
    while True:
        data = conn.recv(65536)
        if not data:
            break
        nl = data.find(b"\n")
        if nl != -1:
            chunks.append(data[:nl])
            break
        chunks.append(data)
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        return {}
    return json.loads(raw)


def send_daemon_request(
    payload: dict[str, Any],
    socket_path: Optional[str] = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Unix domain sockets are not supported on this platform.")
    path = socket_path or default_socket_path()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        sock.sendall(encoded)
        return _recv_json_line(sock)


def is_daemon_running(socket_path: Optional[str] = None) -> bool:
    path = socket_path or default_socket_path()
    if not os.path.exists(path):
        return False
    try:
        res = send_daemon_request({"action": "ping"}, socket_path=path, timeout=1.5)
        return bool(res.get("ok"))
    except Exception:
        return False


def daemon_status(socket_path: Optional[str] = None) -> dict[str, Any]:
    path = socket_path or default_socket_path()
    if not os.path.exists(path):
        return {"ok": True, "running": False, "socket": path}
    try:
        res = send_daemon_request({"action": "ping"}, socket_path=path, timeout=2.0)
        return {
            "ok": True,
            "running": bool(res.get("ok")),
            "socket": path,
            "pid": res.get("pid"),
            "uptime_sec": res.get("uptime_sec"),
            "idle_timeout_sec": res.get("idle_timeout_sec"),
            "requests_served": res.get("requests_served"),
            "cached_devices": res.get("cached_devices", []),
            "streams": res.get("streams", {}),
            "recordings": res.get("recordings", {}),
        }
    except Exception as exc:
        return {"ok": True, "running": False, "socket": path, "stale_error": str(exc)}


def stop_daemon(socket_path: Optional[str] = None) -> dict[str, Any]:
    path = socket_path or default_socket_path()
    pid_file = _pid_path(path)
    stopped = False

    if os.path.exists(path):
        try:
            res = send_daemon_request({"action": "shutdown"}, socket_path=path, timeout=3.0)
            stopped = bool(res.get("ok"))
        except Exception:
            pass

    if not stopped and os.path.exists(pid_file):
        try:
            pid = int(Path(pid_file).read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            stopped = True
        except Exception:
            pass

    # Wait briefly for socket cleanup
    for _ in range(20):
        if not os.path.exists(path):
            break
        time.sleep(0.05)

    for p in (path, pid_file):
        if os.path.exists(p):
            try:
                os.unlink(p)
            except OSError:
                pass

    return {"ok": True, "stopped": stopped, "socket": path}


def start_daemon(
    socket_path: Optional[str] = None,
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
    foreground: bool = False,
    stream: bool = False,
    stream_serial: Optional[str] = None,
    stream_max_size: int = 540,
    stream_fps: int = 15,
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("`aap daemon` requires Unix domain sockets (macOS/Linux). Use `aap batch` on Windows.")

    path = socket_path or default_socket_path()
    if is_daemon_running(path):
        stream_res: Optional[dict[str, Any]] = None
        if stream:
            stream_res = send_daemon_request(
                {
                    "action": "stream_start",
                    "serial": stream_serial,
                    "max_size": stream_max_size,
                    "fps": stream_fps,
                },
                socket_path=path,
                timeout=15.0,
            )
        st = daemon_status(path)
        st["already_running"] = True
        if stream_res is not None:
            st["stream"] = stream_res
        return st

    if foreground:
        serve_daemon(
            socket_path=path,
            idle_timeout=idle_timeout,
            stream=stream,
            stream_serial=stream_serial,
            stream_max_size=stream_max_size,
            stream_fps=stream_fps,
        )
        return {"ok": True, "running": False, "socket": path}

    # Clean any dead stale socket before spawning
    if os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass

    cmd = [
        sys.executable,
        "-m",
        "android_autopilot.daemon",
        "--socket",
        path,
        "--idle-timeout",
        str(idle_timeout),
    ]
    if stream:
        cmd.extend(["--stream", "--stream-max-size", str(stream_max_size), "--stream-fps", str(stream_fps)])
        if stream_serial:
            cmd.extend(["--stream-serial", stream_serial])
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

    deadline = time.perf_counter() + 5.0
    while time.perf_counter() < deadline:
        if is_daemon_running(path):
            st = daemon_status(path)
            st["already_running"] = False
            return st
        time.sleep(0.05)

    raise RuntimeError(f"Daemon failed to start within 5s (socket={path}).")


def _is_forwarded_env_key(key: str) -> bool:
    if key in _EXCLUDED_ENV_KEYS:
        return False
    return key == "ANDROID_SERIAL" or key.startswith("AAP_")


def _execute_cli_argv(argv: list[str], env_overrides: dict[str, Optional[str]], cwd: Optional[str]) -> dict[str, Any]:
    import click

    from .cli import cli
    from .device import invalidate_u2

    managed_keys: set[str] = {k for k in os.environ if _is_forwarded_env_key(k)}
    managed_keys.update(k for k in env_overrides if _is_forwarded_env_key(k))

    saved_env: dict[str, Optional[str]] = {}
    for k in managed_keys:
        saved_env[k] = os.environ.get(k)
        val = env_overrides.get(k)
        if val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = str(val)

    prev_cwd = os.getcwd()
    if cwd and os.path.isdir(cwd):
        try:
            os.chdir(cwd)
        except OSError:
            pass

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    exit_code = 0

    # Ensure nested execution never loops back to the daemon
    run_argv = ["--no-daemon", *[a for a in argv if a != "--no-daemon"]]

    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            cli.main(args=run_argv, prog_name="aap", standalone_mode=False)
    except click.exceptions.Exit as exc:
        exit_code = exc.exit_code
    except click.ClickException as exc:
        err_buf.write(f"Error: {exc.format_message()}\n")
        exit_code = exc.exit_code
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        # Invalidate cached u2 connection on transient errors so next call reconnects cleanly
        if any(
            k in str(exc).lower() or k in type(exc).__name__.lower()
            for k in ("uiautomator", "rpc", "connection", "socket", "offline", "timeout", "hierarchytimeout")
        ):
            invalidate_u2()
        err_buf.write(f"Error: {exc}\n")
        exit_code = 1
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            os.chdir(prev_cwd)
        except OSError:
            pass

    return {
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
    }


def serve_daemon(
    socket_path: Optional[str] = None,
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
    *,
    stream: bool = False,
    stream_serial: Optional[str] = None,
    stream_max_size: int = 540,
    stream_fps: int = 15,
) -> None:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Unix domain sockets are not supported on this platform.")

    path = socket_path or default_socket_path()
    pid_file = _pid_path(path)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)

    # Pre-import heavy modules once at daemon boot so client requests incur 0 import overhead
    from . import actions, cli, device  # noqa: F401
    from .stream import get_record_manager, get_stream_manager

    try:
        import uiautomator2  # noqa: F401
    except Exception:
        pass

    stream_mgr = get_stream_manager()
    record_mgr = get_record_manager()

    if stream:
        try:
            target_serial = stream_serial or device.resolve_serial(None)
            stream_mgr.start_stream(target_serial, max_size=stream_max_size, fps=stream_fps)
        except Exception:
            pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    os.chmod(path, 0o600)
    server.listen(16)
    Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")

    started_at = time.monotonic()
    last_active = started_at
    requests_served = 0
    stop_event = threading.Event()
    exec_lock = threading.Lock()

    def _handle_sigterm(signum, frame):
        stop_event.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_sigterm)
        signal.signal(signal.SIGINT, _handle_sigterm)

    try:
        while not stop_event.is_set():
            if idle_timeout > 0 and (time.monotonic() - last_active) >= idle_timeout:
                break
            readable, _, _ = select.select([server], [], [], 0.5)
            if not readable:
                continue
            conn, _ = server.accept()
            with conn:
                conn.settimeout(30.0)
                try:
                    req = _recv_json_line(conn)
                except Exception as exc:
                    resp = {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Daemon protocol error: {exc}\n"}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    continue

                last_active = time.monotonic()
                action = req.get("action")

                if action == "ping":
                    resp = {
                        "ok": True,
                        "pid": os.getpid(),
                        "uptime_sec": round(time.monotonic() - started_at, 1),
                        "idle_timeout_sec": idle_timeout,
                        "requests_served": requests_served,
                        "cached_devices": device.cached_u2_serials(),
                        "streams": stream_mgr.status().get("streams", {}),
                        "recordings": record_mgr.status().get("recordings", {}),
                    }
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                elif action == "stream_start":
                    try:
                        s_serial = req.get("serial") or device.resolve_serial(None)
                        resp = stream_mgr.start_stream(
                            s_serial,
                            max_size=int(req.get("max_size") or 540),
                            fps=int(req.get("fps") or 15),
                        )
                    except Exception as exc:
                        resp = {"ok": False, "error": str(exc)}
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                elif action == "stream_stop":
                    try:
                        s_serial = req.get("serial")
                        if req.get("all") or not s_serial:
                            stream_mgr.stop_all()
                            resp = {"ok": True, "stopped_all": True}
                        else:
                            resp = stream_mgr.stop_stream(str(s_serial))
                    except Exception as exc:
                        resp = {"ok": False, "error": str(exc)}
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                elif action == "stream_status":
                    try:
                        resp = stream_mgr.status(req.get("serial"))
                    except Exception as exc:
                        resp = {"ok": False, "error": str(exc)}
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                elif action == "shutdown":
                    resp = {"ok": True, "pid": os.getpid()}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    stop_event.set()
                elif action == "exec":
                    requests_served += 1
                    with exec_lock:
                        resp = _execute_cli_argv(
                            argv=list(req.get("argv") or []),
                            env_overrides=dict(req.get("env") or {}),
                            cwd=req.get("cwd"),
                        )
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                else:
                    resp = {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Unknown daemon action: {action}\n"}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
    finally:
        try:
            record_mgr.stop_all()
        except Exception:
            pass
        try:
            stream_mgr.stop_all()
        except Exception:
            pass
        try:
            device.restore_all_recorded_imes()
        except Exception:
            pass
        server.close()
        for p in (path, pid_file):
            if os.path.exists(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass


def _cli_entry() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="android-autopilot Unix socket daemon")
    parser.add_argument("--socket", default=default_socket_path())
    parser.add_argument("--idle-timeout", type=int, default=DEFAULT_IDLE_TIMEOUT)
    parser.add_argument("--stream", action="store_true", default=False)
    parser.add_argument("--stream-serial", default=None)
    parser.add_argument("--stream-max-size", type=int, default=540)
    parser.add_argument("--stream-fps", type=int, default=15)
    args = parser.parse_args()
    serve_daemon(
        socket_path=args.socket,
        idle_timeout=args.idle_timeout,
        stream=args.stream,
        stream_serial=args.stream_serial,
        stream_max_size=args.stream_max_size,
        stream_fps=args.stream_fps,
    )


if __name__ == "__main__":
    _cli_entry()
