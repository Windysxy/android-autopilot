"""Ultra-lightweight stdlib-only CLI entrypoint.

When a local `aap daemon` Unix socket is running, forwards commands over the
socket in ~20-30ms without importing `click`, `uiautomator2`, or `Pillow`.
Falls back transparently to direct in-process execution otherwise.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile

_SESSION_DISALLOWED_RE = re.compile(r"[^A-Za-z0-9_-]")
_GLOBAL_VALUE_FLAGS = frozenset({"-s", "--serial", "--timeout-scale", "-S", "--session", "-d", "--display"})


def normalize_session_name(raw: str | None) -> str:
    """Normalize a session name: strip whitespace, keep `[A-Za-z0-9_-]`, cap at 32 chars."""
    if not raw:
        return ""
    cleaned = _SESSION_DISALLOWED_RE.sub("", raw.strip())
    return cleaned[:32]


def extract_session_from_argv(argv: list[str]) -> str:
    """Extract global `-S` / `--session` before the subcommand, falling back to `AAP_SESSION`."""
    found_in_argv = False
    raw_session = ""
    skip_next = False
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if skip_next:
            skip_next = False
            i += 1
            continue
        if tok in ("-S", "--session"):
            found_in_argv = True
            raw_session = argv[i + 1] if i + 1 < n else ""
            i += 2
            continue
        if tok.startswith("--session="):
            found_in_argv = True
            raw_session = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in _GLOBAL_VALUE_FLAGS:
            skip_next = True
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if found_in_argv:
        return normalize_session_name(raw_session)
    return normalize_session_name(os.environ.get("AAP_SESSION", ""))


def _daemon_socket_path(session: str = "") -> str:
    env_path = os.environ.get("AAP_DAEMON_SOCKET")
    if env_path:
        return env_path
    uid = os.getuid() if hasattr(os, "getuid") else 0
    norm = normalize_session_name(session)
    if norm:
        return os.path.join(tempfile.gettempdir(), f"android-autopilot-daemon-{uid}-{norm}.sock")
    return os.path.join(tempfile.gettempdir(), f"android-autopilot-daemon-{uid}.sock")


def _socket_path(session: str = "") -> str:
    return _daemon_socket_path(session)


def _first_command(argv: list[str]) -> str:
    skip_next = False
    for tok in argv:
        if skip_next:
            skip_next = False
            continue
        if tok in _GLOBAL_VALUE_FLAGS:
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
    session = extract_session_from_argv(argv)
    return os.path.exists(_daemon_socket_path(session))


_EXCLUDED_DAEMON_ENV = frozenset({"AAP_DAEMON_SOCKET", "AAP_NO_DAEMON"})


def _collect_forwarded_env(session: str | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    if "ANDROID_SERIAL" in os.environ:
        env["ANDROID_SERIAL"] = os.environ["ANDROID_SERIAL"]
    for k, v in os.environ.items():
        if k.startswith("AAP_") and k not in _EXCLUDED_DAEMON_ENV:
            env[k] = v
    if session is not None:
        norm = normalize_session_name(session)
        if norm:
            env["AAP_SESSION"] = norm
        else:
            env.pop("AAP_SESSION", None)
    return env


def _try_daemon_exec(argv: list[str]) -> int | None:
    session = extract_session_from_argv(argv)
    path = _daemon_socket_path(session)
    payload = {
        "action": "exec",
        "argv": argv,
        "env": _collect_forwarded_env(session=session),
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
