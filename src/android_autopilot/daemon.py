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
from typing import Any, Callable, Optional

from .entrypoint import normalize_session_name
from .policy import (
    DaemonPolicy,
    get_active_policy,
    is_policy_env_key,
    load_policy,
    set_active_policy,
)

DEFAULT_IDLE_TIMEOUT = 1800  # 30 minutes
_EXCLUDED_ENV_KEYS = frozenset({"AAP_DAEMON_SOCKET", "AAP_NO_DAEMON"})
_DEFERRED_LOCAL = threading.local()


def is_in_daemon_exec() -> bool:
    return bool(getattr(_DEFERRED_LOCAL, "in_daemon_exec", False))


def set_deferred_annotation_job(
    job: dict[str, Any],
    payload: dict[str, Any],
    *,
    as_json: bool = False,
    formatter: Optional[Callable[[dict[str, Any]], str]] = None,
) -> None:
    """Register an offline annotation job to run AFTER `exec_lock` is released."""
    _DEFERRED_LOCAL.deferred_annotation = {
        "job": job,
        "payload": payload,
        "as_json": bool(as_json),
        "formatter": formatter,
    }


def _consume_deferred_annotation_job() -> Optional[dict[str, Any]]:
    val = getattr(_DEFERRED_LOCAL, "deferred_annotation", None)
    _DEFERRED_LOCAL.deferred_annotation = None
    return val


def daemon_socket_path(session: Optional[str] = None) -> str:
    env_path = os.environ.get("AAP_DAEMON_SOCKET")
    if env_path:
        return env_path
    uid = os.getuid() if hasattr(os, "getuid") else 0
    raw_session = session if session is not None else os.environ.get("AAP_SESSION", "")
    norm = normalize_session_name(raw_session)
    if norm:
        return str(Path(tempfile.gettempdir()) / f"android-autopilot-daemon-{uid}-{norm}.sock")
    return str(Path(tempfile.gettempdir()) / f"android-autopilot-daemon-{uid}.sock")


def default_socket_path(session: Optional[str] = None) -> str:
    return daemon_socket_path(session=session)


def _pid_path(socket_path: str) -> str:
    return f"{socket_path}.pid"


def daemon_pid_path(session: Optional[str] = None, socket_path: Optional[str] = None) -> str:
    path = socket_path or daemon_socket_path(session=session)
    return _pid_path(path)


def _recv_json_line(conn: socket.socket, buf: Optional[bytearray] = None) -> dict[str, Any]:
    if buf is None:
        buf = bytearray()
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            raw = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
            del buf[: nl + 1]
            if not raw:
                continue
            return json.loads(raw)
        data = conn.recv(65536)
        if not data:
            raw = bytes(buf).decode("utf-8", errors="replace").strip()
            buf.clear()
            if not raw:
                return {}
            return json.loads(raw)
        buf.extend(data)


def send_daemon_request(
    payload: dict[str, Any],
    socket_path: Optional[str] = None,
    timeout: float = 120.0,
    session: Optional[str] = None,
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Unix domain sockets are not supported on this platform.")
    path = socket_path or daemon_socket_path(session=session)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        sock.sendall(encoded)
        buf = bytearray()
        while True:
            resp = _recv_json_line(sock, buf=buf)
            if not resp:
                return {}
            if resp.get("phase") == "dispatched":
                continue
            return resp


def is_daemon_running(socket_path: Optional[str] = None, session: Optional[str] = None) -> bool:
    path = socket_path or daemon_socket_path(session=session)
    if not os.path.exists(path):
        return False
    try:
        res = send_daemon_request({"action": "ping"}, socket_path=path, timeout=1.5)
        return bool(res.get("ok"))
    except Exception:
        return False


def daemon_status(socket_path: Optional[str] = None, session: Optional[str] = None) -> dict[str, Any]:
    path = socket_path or daemon_socket_path(session=session)
    if not os.path.exists(path):
        return {"ok": True, "running": False, "socket": path}
    try:
        res = send_daemon_request({"action": "ping"}, socket_path=path, timeout=2.0)
        st: dict[str, Any] = {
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
            "policy_active": bool(res.get("policy_active", False)),
            "policy_hash": res.get("policy_hash") or "",
            "policy": res.get("policy"),
        }
        if res.get("session"):
            st["session"] = res["session"]
        return st
    except Exception as exc:
        return {"ok": True, "running": False, "socket": path, "stale_error": str(exc)}


def stop_daemon(socket_path: Optional[str] = None, session: Optional[str] = None) -> dict[str, Any]:
    path = socket_path or daemon_socket_path(session=session)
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
    session: Optional[str] = None,
    policy_path: Optional[str] = None,
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("`aap daemon` requires Unix domain sockets (macOS/Linux). Use `aap batch` on Windows.")

    eff_session = normalize_session_name(session if session is not None else os.environ.get("AAP_SESSION", ""))
    path = socket_path or daemon_socket_path(session=session)
    requested_policy = load_policy(policy_path=policy_path)
    has_requested_policy = bool(policy_path) or requested_policy.is_active()

    if is_daemon_running(path):
        st = daemon_status(path)
        running_hash = str(st.get("policy_hash") or "")
        if has_requested_policy and requested_policy.policy_hash() != running_hash:
            return {
                "ok": False,
                "error_code": "daemon_policy_mismatch",
                "message": (
                    "Daemon is already running with a different policy "
                    f"(running={running_hash or 'none'}, requested={requested_policy.policy_hash() or 'none'}). "
                    "Stop the running daemon (`aap daemon stop`) or start a separate `-S <session>`."
                ),
                "socket": path,
                "running": True,
                "running_policy_hash": running_hash,
                "requested_policy_hash": requested_policy.policy_hash(),
            }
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
            session=eff_session or None,
            policy_path=policy_path,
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
    if eff_session:
        cmd.extend(["--session", eff_session])
    if policy_path:
        cmd.extend(["--policy", os.path.abspath(os.path.expanduser(policy_path))])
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
    if key in _EXCLUDED_ENV_KEYS or is_policy_env_key(key):
        return False
    return key == "ANDROID_SERIAL" or key.startswith("AAP_")


def _execute_cli_argv(argv: list[str], env_overrides: dict[str, Optional[str]], cwd: Optional[str]) -> dict[str, Any]:
    import click

    from .cli import cli
    from .device import invalidate_u2

    managed_keys: set[str] = {k for k in os.environ if _is_forwarded_env_key(k)}
    managed_keys.update(k for k in env_overrides if _is_forwarded_env_key(k))
    managed_keys.add("AAP_SESSION")

    saved_env: dict[str, Optional[str]] = {}
    for k in managed_keys:
        saved_env[k] = os.environ.get(k)
        val = env_overrides.get(k)
        if val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = str(val)

    try:
        prev_cwd: Optional[str] = os.getcwd()
    except OSError:
        prev_cwd = None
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
            rv = cli.main(args=run_argv, prog_name="aap", standalone_mode=False)
        if isinstance(rv, int) and not isinstance(rv, bool):
            exit_code = rv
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
        if prev_cwd:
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


def _finalize_deferred_annotation(deferred: dict[str, Any], resp: dict[str, Any]) -> dict[str, Any]:
    from .annotator import annotate_recording

    job = deferred["job"]
    payload = dict(deferred["payload"])
    as_json = bool(deferred.get("as_json"))
    formatter = deferred.get("formatter")
    try:
        ann_res = annotate_recording(**job)
    except Exception as exc:
        ann_res = {
            "ok": False,
            "error": str(exc),
            "raw_path": job.get("raw_mp4"),
            "path": job.get("raw_mp4"),
        }
    payload["annotation"] = ann_res
    payload["annotated"] = bool(ann_res.get("ok"))
    if ann_res.get("ok") and isinstance(ann_res.get("bytes"), int):
        payload["bytes"] = ann_res["bytes"]

    if as_json:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    elif callable(formatter):
        rendered = str(formatter(payload)) + "\n"
    else:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    merged = dict(resp)
    merged["stdout"] = (resp.get("stdout") or "") + rendered
    merged["ok"] = bool(payload.get("ok", True)) and merged.get("exit_code", 0) == 0
    return merged


def _probe_peer_alive(conn: socket.socket) -> bool:
    """Non-blocking MSG_PEEK probe to detect if peer closed while queued on `exec_lock`."""
    peek_flag = getattr(socket, "MSG_PEEK", 0)
    dontwait_flag = getattr(socket, "MSG_DONTWAIT", 0)
    if not (peek_flag and dontwait_flag):
        return True
    prev_timeout = conn.gettimeout()
    try:
        conn.settimeout(0.0)
        peek = conn.recv(1, peek_flag | dontwait_flag)
        return peek != b""
    except BlockingIOError:
        return True
    except (ConnectionResetError, BrokenPipeError, OSError):
        return False
    finally:
        try:
            conn.settimeout(prev_timeout)
        except OSError:
            pass


def execute_daemon_exec(
    argv: list[str],
    env_overrides: dict[str, Optional[str]],
    cwd: Optional[str],
    exec_lock: threading.Lock,
    on_dispatched: Optional[Callable[[], bool]] = None,
) -> Optional[dict[str, Any]]:
    """Run a CLI request under `exec_lock`, then run any deferred offline annotation OUTSIDE `exec_lock`.

    If `on_dispatched` is supplied and returns False after acquiring `exec_lock`,
    immediately aborts before executing the command (zero ghost execution) and returns None.
    """
    deferred: Optional[dict[str, Any]] = None
    with exec_lock:
        if on_dispatched is not None and not on_dispatched():
            return None
        _DEFERRED_LOCAL.in_daemon_exec = True
        _DEFERRED_LOCAL.deferred_annotation = None
        try:
            resp = _execute_cli_argv(argv=argv, env_overrides=env_overrides, cwd=cwd)
        finally:
            deferred = _consume_deferred_annotation_job()
            _DEFERRED_LOCAL.in_daemon_exec = False

    if deferred is not None:
        resp = _finalize_deferred_annotation(deferred, resp)
    return resp


def serve_daemon(
    socket_path: Optional[str] = None,
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
    *,
    stream: bool = False,
    stream_serial: Optional[str] = None,
    stream_max_size: int = 540,
    stream_fps: int = 15,
    session: Optional[str] = None,
    policy_path: Optional[str] = None,
) -> None:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Unix domain sockets are not supported on this platform.")

    policy: DaemonPolicy = load_policy(policy_path=policy_path)
    prev_policy = get_active_policy()

    eff_session = normalize_session_name(session if session is not None else os.environ.get("AAP_SESSION", ""))
    prev_session_env = os.environ.get("AAP_SESSION")
    if session is not None:
        if eff_session:
            os.environ["AAP_SESSION"] = eff_session
        else:
            os.environ.pop("AAP_SESSION", None)

    path = socket_path or daemon_socket_path(session=session)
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
    state_lock = threading.Lock()
    state = {"last_active": started_at, "requests_served": 0}
    stop_event = threading.Event()
    exec_lock = threading.Lock()

    def _handle_sigterm(signum, frame):
        stop_event.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_sigterm)
        signal.signal(signal.SIGINT, _handle_sigterm)

    def _handle_exec_connection(client_conn: socket.socket, req_obj: dict[str, Any]) -> None:
        try:
            protocol = int(req_obj.get("protocol", 1))
        except (TypeError, ValueError):
            protocol = 1

        def _on_dispatched() -> bool:
            if not _probe_peer_alive(client_conn):
                return False
            if protocol >= 2:
                try:
                    client_conn.sendall(b'{"phase":"dispatched"}\n')
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return False
            return True

        with client_conn:
            try:
                resp = execute_daemon_exec(
                    argv=list(req_obj.get("argv") or []),
                    env_overrides=dict(req_obj.get("env") or {}),
                    cwd=req_obj.get("cwd"),
                    exec_lock=exec_lock,
                    on_dispatched=_on_dispatched,
                )
            except Exception as exc:
                resp = {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Daemon exec error: {exc}\n"}
            with state_lock:
                state["last_active"] = time.monotonic()
            if resp is None:
                return
            if protocol >= 2:
                resp = dict(resp)
                resp["phase"] = "done"
            try:
                client_conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            except OSError:
                pass

    set_active_policy(policy)
    try:
        while not stop_event.is_set():
            with state_lock:
                idle_elapsed = time.monotonic() - state["last_active"]
            if idle_timeout > 0 and idle_elapsed >= idle_timeout:
                break
            readable, _, _ = select.select([server], [], [], 0.5)
            if not readable:
                continue
            conn, _ = server.accept()
            conn.settimeout(30.0)
            try:
                req = _recv_json_line(conn)
            except Exception as exc:
                with conn:
                    resp = {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Daemon protocol error: {exc}\n"}
                    try:
                        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                continue

            with state_lock:
                state["last_active"] = time.monotonic()
            action = req.get("action")

            if action == "exec":
                with state_lock:
                    state["requests_served"] += 1
                worker = threading.Thread(
                    target=_handle_exec_connection,
                    args=(conn, req),
                    name="aap-daemon-exec",
                    daemon=True,
                )
                worker.start()
                continue

            with conn:
                if action == "ping":
                    with state_lock:
                        served = state["requests_served"]
                    resp = {
                        "ok": True,
                        "pid": os.getpid(),
                        "uptime_sec": round(time.monotonic() - started_at, 1),
                        "idle_timeout_sec": idle_timeout,
                        "requests_served": served,
                        "cached_devices": device.cached_u2_serials(),
                        "streams": stream_mgr.status().get("streams", {}),
                        "recordings": record_mgr.status().get("recordings", {}),
                        "policy_active": policy.is_active(),
                        "policy_hash": policy.policy_hash(),
                        "policy": policy.to_dict() if policy.is_active() else None,
                    }
                    if eff_session:
                        resp["session"] = eff_session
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
                else:
                    resp = {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Unknown daemon action: {action}\n"}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
    finally:
        set_active_policy(prev_policy)
        if session is not None:
            if prev_session_env is None:
                os.environ.pop("AAP_SESSION", None)
            else:
                os.environ["AAP_SESSION"] = prev_session_env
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
    parser.add_argument("--socket", default=None)
    parser.add_argument("--session", default=None)
    parser.add_argument("--idle-timeout", type=int, default=DEFAULT_IDLE_TIMEOUT)
    parser.add_argument("--stream", action="store_true", default=False)
    parser.add_argument("--stream-serial", default=None)
    parser.add_argument("--stream-max-size", type=int, default=540)
    parser.add_argument("--stream-fps", type=int, default=15)
    parser.add_argument("--policy", default=None)
    args = parser.parse_args()
    sock_path = args.socket or daemon_socket_path(session=args.session)
    serve_daemon(
        socket_path=sock_path,
        idle_timeout=args.idle_timeout,
        stream=args.stream,
        stream_serial=args.stream_serial,
        stream_max_size=args.stream_max_size,
        stream_fps=args.stream_fps,
        session=args.session,
        policy_path=args.policy,
    )


if __name__ == "__main__":
    _cli_entry()
