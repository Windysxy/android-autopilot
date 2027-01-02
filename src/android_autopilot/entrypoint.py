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


def _split_command_and_args(argv: list[str]) -> tuple[str, list[str]]:
    skip_next = False
    for idx, tok in enumerate(argv):
        if skip_next:
            skip_next = False
            continue
        if tok in _GLOBAL_VALUE_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        return tok, argv[idx + 1 :]
    return "", []


def _first_command(argv: list[str]) -> str:
    return _split_command_and_args(argv)[0]


_READONLY_COMMANDS = frozenset(
    {"tree", "observe", "state", "notifs", "logcat", "snap", "doctor", "devices", "wait", "verify"}
)
_READONLY_RECORD_SUBCOMMANDS = frozenset({"status", "analyze"})


def _is_readonly_argv(argv: list[str]) -> bool:
    cmd, rest = _split_command_and_args(argv)
    if cmd in _READONLY_COMMANDS:
        return True
    if cmd == "record":
        for tok in rest:
            if tok.startswith("-"):
                continue
            return tok in _READONLY_RECORD_SUBCOMMANDS
        return False
    return False


def _should_use_daemon(argv: list[str]) -> bool:
    if not hasattr(socket, "AF_UNIX"):
        return False
    if not argv:
        return False
    if "--no-daemon" in argv or os.environ.get("AAP_NO_DAEMON") == "1":
        return False
    if any(flag in argv for flag in ("-h", "--help", "-v", "--version", "--agent-help")):
        return False
    cmd, batch_args = _split_command_and_args(argv)
    if not cmd or cmd in ("daemon", "unlock"):
        return False
    # Interactive stdin piping for `batch -` (or non-TTY `batch` without -c/-f) runs locally.
    # Explicit `batch -c ...` and `batch -f <file>` ALWAYS route to daemon even in non-TTY AI shells.
    # Also run `batch` locally whenever it invokes `unlock` / `--pin-env` so caller
    # environment variables are read directly and never cross the daemon socket.
    if cmd == "batch":
        if "-" in batch_args or any(tok in ("-f-", "--file=-") for tok in batch_args):
            return False
        has_explicit_source = any(
            tok in ("-c", "--commands", "-f", "--file")
            or tok.startswith("--commands=")
            or tok.startswith("--file=")
            for tok in batch_args
        )
        if not sys.stdin.isatty() and not has_explicit_source:
            return False
        if any("unlock" in tok.lower() or "pin-env" in tok.lower() or "pin_env" in tok.lower() for tok in argv):
            return False
    session = extract_session_from_argv(argv)
    return os.path.exists(_daemon_socket_path(session))


_EXCLUDED_DAEMON_ENV = frozenset({"AAP_DAEMON_SOCKET", "AAP_NO_DAEMON"})
_POLICY_ENV_KEYS = frozenset({"AAP_ALLOW_PKGS", "AAP_READONLY_PKGS", "AAP_BLOCK_LABELS"})


def _is_policy_env_key(k: str) -> bool:
    return bool(k) and (k.startswith("AAP_POLICY") or k in _POLICY_ENV_KEYS)


def _collect_forwarded_env(session: str | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    if "ANDROID_SERIAL" in os.environ:
        env["ANDROID_SERIAL"] = os.environ["ANDROID_SERIAL"]
    for k, v in os.environ.items():
        if k.startswith("AAP_") and k not in _EXCLUDED_DAEMON_ENV and not _is_policy_env_key(k):
            env[k] = v
    if session is not None:
        norm = normalize_session_name(session)
        if norm:
            env["AAP_SESSION"] = norm
        else:
            env.pop("AAP_SESSION", None)
    return env


def _emit_uncertain_outcome(argv: list[str], reason: str) -> int:
    as_json = "--json" in argv
    msg = (
        f"Daemon connection lost after write command was dispatched ({reason}). "
        "Re-inspect screen state before retrying to avoid duplicate side effects."
    )
    if as_json:
        payload = {
            "ok": False,
            "blocked": True,
            "error_code": "uncertain_action_outcome",
            "message": msg,
            "reason": reason,
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(f"[BLOCKED] uncertain_action_outcome: {msg}\n")
    sys.stdout.flush()
    return 2


def _try_daemon_exec(argv: list[str]) -> int | None:
    session = extract_session_from_argv(argv)
    path = _daemon_socket_path(session)
    payload = {
        "action": "exec",
        "protocol": 2,
        "argv": argv,
        "env": _collect_forwarded_env(session=session),
        "cwd": os.getcwd(),
    }
    dispatched = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(120.0)
            sock.connect(path)
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            buf = bytearray()
            final_resp: dict[str, object] | None = None
            while True:
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        break
                    line_bytes = bytes(buf[:nl])
                    del buf[: nl + 1]
                    raw_line = line_bytes.decode("utf-8", errors="replace").strip()
                    if not raw_line:
                        continue
                    frame = json.loads(raw_line)
                    if not isinstance(frame, dict):
                        continue
                    if frame.get("phase") == "dispatched":
                        dispatched = True
                        continue
                    final_resp = frame
                    break

                if final_resp is not None:
                    break

                data = sock.recv(65536)
                if not data:
                    if buf:
                        raw_tail = bytes(buf).decode("utf-8", errors="replace").strip()
                        if raw_tail:
                            frame = json.loads(raw_tail)
                            if isinstance(frame, dict):
                                if frame.get("phase") == "dispatched":
                                    dispatched = True
                                else:
                                    final_resp = frame
                    break
                buf.extend(data)

        if final_resp is None:
            if dispatched and not _is_readonly_argv(argv):
                return _emit_uncertain_outcome(argv, "socket EOF before completion")
            return None

        if final_resp.get("stdout"):
            sys.stdout.write(str(final_resp["stdout"]))
        if final_resp.get("stderr"):
            sys.stderr.write(str(final_resp["stderr"]))
        return int(final_resp.get("exit_code", 0))
    except (ConnectionRefusedError, FileNotFoundError, socket.timeout, TimeoutError, OSError, json.JSONDecodeError) as exc:
        if dispatched and not _is_readonly_argv(argv):
            return _emit_uncertain_outcome(argv, f"{type(exc).__name__}: {exc}")
        # Pre-dispatch or idempotent read-only command: safe to fall back locally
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
