"""Ultra-lightweight stdlib-only CLI entrypoint.

When a local `aap daemon` Unix socket is running, forwards commands over the
socket in ~20-30ms without importing `click`, `uiautomator2`, or `Pillow`.
Falls back transparently to direct in-process execution otherwise.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile


def _socket_path() -> str:
    env_path = os.environ.get("AAP_DAEMON_SOCKET")
    if env_path:
        return env_path
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(tempfile.gettempdir(), f"android-autopilot-daemon-{uid}.sock")


def _first_command(argv: list[str]) -> str:
    skip_next = False
    for tok in argv:
        if skip_next:
            skip_next = False
            continue
        if tok in ("-s", "--serial", "--timeout-scale"):
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        return tok
    return ""


def _should_use_daemon(argv: list[str]) -> bool:
    if not hasattr(socket, "AF_UNIX"):
        return False
    if not argv:
        return False
    if "--no-daemon" in argv or os.environ.get("AAP_NO_DAEMON") == "1":
        return False
    if any(flag in argv for flag in ("-h", "--help", "-v", "--version", "--agent-help")):
        return False
    cmd = _first_command(argv)
    if not cmd or cmd in ("daemon", "unlock"):
        return False
    # Interactive stdin piping for `batch -` runs locally (already single-process).
    # Also run `batch` locally whenever it invokes `unlock` / `--pin-env` so caller
    # environment variables are read directly and never cross the daemon socket.
    if cmd == "batch":
        if "-" in argv or not sys.stdin.isatty():
            return False
        if any("unlock" in tok.lower() or "pin-env" in tok.lower() or "pin_env" in tok.lower() for tok in argv):
            return False
    return os.path.exists(_socket_path())


def _try_daemon_exec(argv: list[str]) -> int | None:
    path = _socket_path()
    payload = {
        "action": "exec",
        "argv": argv,
        "env": {
            "ANDROID_SERIAL": os.environ.get("ANDROID_SERIAL"),
            "AAP_SERIAL": os.environ.get("AAP_SERIAL"),
            "AAP_TIMEOUT_SCALE": os.environ.get("AAP_TIMEOUT_SCALE"),
            "AAP_DUMP_TIMEOUT": os.environ.get("AAP_DUMP_TIMEOUT"),
            "AAP_SNAP_PRESET": os.environ.get("AAP_SNAP_PRESET"),
            "AAP_SNAP_MAX_WIDTH": os.environ.get("AAP_SNAP_MAX_WIDTH"),
            "AAP_SNAP_QUALITY": os.environ.get("AAP_SNAP_QUALITY"),
        },
        "cwd": os.getcwd(),
    }
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(120.0)
            sock.connect(path)
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                nl = data.find(b"\n")
                if nl != -1:
                    chunks.append(data[:nl])
                    break
                chunks.append(data)
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        resp = json.loads(raw)
        if resp.get("stdout"):
            sys.stdout.write(resp["stdout"])
        if resp.get("stderr"):
            sys.stderr.write(resp["stderr"])
        return int(resp.get("exit_code", 0))
    except (ConnectionRefusedError, FileNotFoundError, OSError):
        # Daemon socket is stale or unreachable; fall back transparently
        return None


def main() -> None:
    argv = sys.argv[1:]
    if _should_use_daemon(argv):
        code = _try_daemon_exec(argv)
        if code is not None:
            sys.exit(code)

    from .cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
