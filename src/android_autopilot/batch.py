from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Optional

import click

from .device import resolve_serial

_POSITIONAL_KEYS = {
    "open": ("target",),
    "key": ("key", "key_name"),
    "swipe": ("direction",),
    "type": ("content", "text"),
    "install": ("apk", "apk_path"),
    "sleep": ("seconds", "duration"),
}

_FLAG_ALIASES = {
    "interactive_only": "--interactive-only",
    "interactive": "--interactive-only",
    "max_elements": "--max",
    "resource_id": "--id",
    "long_press": "--long",
    "wait_timeout": "--wait",
    "click_found": "--click",
    "clickable_only": "--clickable",
    "container_id": "--container-id",
    "container_index": "--container-index",
    "from_xy": "--from",
    "to_xy": "--to",
    "duration_ms": "--duration-ms",
    "restore_ime": "--restore-ime",
    "keep_ime": "--keep-ime",
    "use_ime": "--use-ime",
    "include_occluded": "--include-occluded",
    "include_offscreen": "--include-offscreen",
    "force_snap": "--force-snap",
    "max_swipes": "--max-swipes",
    "package": "--pkg",
    "output_path": "--out",
    "max_width": "--max-width",
    "quality": "--quality",
    "preset": "--preset",
    "recheck_ms": "--recheck-ms",
    "settle": "--settle",
    "settle_ms": "--settle-ms",
    "no_notifs": "--no-notifs",
    "log_lines": "--log-lines",
    "cold": "--cold",
    "restart": "--restart",
    "scale": "--scale",
    "dump_timeout": "--dump-timeout",
    "pin_env": "--pin-env",
    "check": "--check",
    "stop_on_opaque": "--stop-on-opaque",
    "wait_stable": "--wait-stable",
    "roi": "--roi",
    "max_ms": "--max-ms",
    "mad_threshold": "--mad-threshold",
    "guard_ref": "--guard-ref",
    "roi_radius": "--roi-radius",
    "guard_threshold": "--guard-threshold",
    "on_change_out": "--on-change-out",
    "guard_pkg": "--guard-pkg",
    "guard_app": "--guard-app",
    "lock_timeout": "--lock-timeout",
    "out": "--out",
    "max_size": "--max-size",
    "fps": "--fps",
    "analyze": "--analyze",
}

_FALSE_FLAG_ALIASES = {
    "restore_ime": "--keep-ime",
    "analyze": "--no-analyze",
}

_COORD_KEYS = frozenset({"xy", "from_xy", "to_xy", "from", "to"})

_SNAPSHOT_LINE_PATTERNS = (
    re.compile(r"Saved:\s*(.+?)\s+\(\d+x\d+"),
    re.compile(r"Saved:\s*(\S+)"),
    re.compile(r"# Visual fallback attached:\s*(.+?)\s+\(\d+x\d+"),
    re.compile(r"# Visual fallback attached:\s*(\S+)"),
    re.compile(r"Fallback snapshot:\s*(.+?)\s+\(\d+x\d+"),
    re.compile(r"Fallback snapshot:\s*(\S+)"),
)


def _split_inline_commands(text: str) -> list[str]:
    """Split commands on unquoted semicolons or newlines."""
    chunks: list[str] = []
    buf: list[str] = []
    in_quote: Optional[str] = None
    escape = False

    for ch in text:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if ch == "\\" and in_quote != "'":
            buf.append(ch)
            escape = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            buf.append(ch)
            continue
        if ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
            continue
        if ch in (";", "\n"):
            item = "".join(buf).strip()
            if item and not item.startswith("#"):
                chunks.append(item)
            buf = []
            continue
        buf.append(ch)

    tail = "".join(buf).strip()
    if tail and not tail.startswith("#"):
        chunks.append(tail)
    return chunks


def _dict_step_to_argv(step: dict[str, Any]) -> list[str]:
    cmd = str(step.get("cmd") or step.get("op") or "").strip()
    if not cmd:
        raise ValueError(f"Batch step dict missing 'cmd'/'op': {step!r}")
    if "args" in step and isinstance(step["args"], list):
        return [cmd, *[str(a) for a in step["args"]]]

    argv = [cmd]
    consumed: set[str] = {"cmd", "op"}
    for pos_key in _POSITIONAL_KEYS.get(cmd, ()):
        if pos_key in step and step[pos_key] is not None:
            argv.append(str(step[pos_key]))
            consumed.add(pos_key)
            break

    for k, v in step.items():
        if k in consumed or v is None:
            continue
        flag = _FLAG_ALIASES.get(k, f"--{k.replace('_', '-')}")
        if isinstance(v, bool):
            if v:
                argv.append(flag)
            elif k in _FALSE_FLAG_ALIASES:
                argv.append(_FALSE_FLAG_ALIASES[k])
        elif isinstance(v, (list, tuple)) and k in _COORD_KEYS and len(v) == 2:
            argv.extend([flag, f"{v[0]},{v[1]}"])
        else:
            argv.extend([flag, str(v)])
    return argv


def _strip_leading_aap(tokens: list[str]) -> list[str]:
    if tokens and tokens[0] in ("aap", "android-autopilot"):
        return tokens[1:]
    return tokens


def parse_batch_steps(
    commands_text: Optional[str] = None,
    file_path: Optional[str] = None,
    stdin_stream: Any = None,
) -> list[list[str]]:
    raw = ""
    is_inline = False
    if commands_text is not None:
        raw = commands_text
        is_inline = True
    elif file_path is not None:
        if file_path == "-":
            stream = stdin_stream if stdin_stream is not None else sys.stdin
            raw = stream.read()
        else:
            raw = Path(file_path).read_text(encoding="utf-8")
    else:
        raise ValueError("Provide batch steps via -c/--commands or -f/--file (use '-' for stdin).")

    stripped = raw.strip()
    if not stripped:
        return []

    if stripped.startswith("["):
        data = json.loads(stripped)
        if not isinstance(data, list):
            raise ValueError("JSON batch input must be an array of command strings or step objects.")
        steps: list[list[str]] = []
        for item in data:
            if isinstance(item, str):
                tokens = _strip_leading_aap(shlex.split(item))
                if tokens:
                    steps.append(tokens)
            elif isinstance(item, dict):
                steps.append(_dict_step_to_argv(item))
            else:
                raise ValueError(f"Unsupported batch item type: {type(item).__name__}")
        return steps

    lines = _split_inline_commands(raw) if is_inline else [
        ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")
    ]
    steps = []
    for line in lines:
        tokens = _strip_leading_aap(shlex.split(line))
        if tokens:
            steps.append(tokens)
    return steps


def _safe_top_app(serial: Optional[str]) -> Optional[dict[str, str]]:
    if not serial:
        return None
    try:
        from .inspect import get_top_activity

        top = get_top_activity(serial)
        if top and (top.get("package") or top.get("activity")):
            return top
    except Exception:
        pass
    return None


_VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".webm", ".m4a", ".avi"})


def _extract_step_snapshots(entry: dict[str, Any]) -> list[str]:
    found: list[str] = []
    cmd = entry.get("cmd")
    is_record_cmd = isinstance(cmd, list) and bool(cmd) and str(cmd[0]).lower() == "record"

    def _add(p: Any) -> None:
        if not isinstance(p, str):
            return
        cleaned = p.strip()
        if not cleaned:
            return
        if Path(cleaned).suffix.lower() in _VIDEO_EXTENSIONS:
            return
        if cleaned not in found:
            found.append(cleaned)

    data = entry.get("data")
    if isinstance(data, dict):
        if not is_record_cmd:
            _add(data.get("path"))
        _add(data.get("screenshot"))
        _add(data.get("on_change_path"))
        snap = data.get("snapshot")
        if isinstance(snap, dict):
            _add(snap.get("path"))
        fb = data.get("fallback_snapshot")
        if isinstance(fb, dict):
            _add(fb.get("path"))
        ws = data.get("wait_stable")
        if isinstance(ws, dict):
            _add(ws.get("path"))

    output = entry.get("output")
    if isinstance(output, str) and output:
        for line in output.splitlines():
            for pat in _SNAPSHOT_LINE_PATTERNS:
                m = pat.search(line)
                if m:
                    _add(m.group(1))
                    break
    return found


def _has_opaque_surface(entry: dict[str, Any]) -> bool:
    data = entry.get("data")
    if isinstance(data, dict):
        warnings = data.get("warnings")
        if isinstance(warnings, list):
            for w in warnings:
                if isinstance(w, dict) and w.get("code") == "opaque_ui_surface":
                    return True
    output = entry.get("output")
    if isinstance(output, str) and "[WARN] opaque_ui_surface" in output:
        return True
    return False


def run_batch(
    cli_group: click.Group,
    steps: list[list[str]],
    serial: Optional[str] = None,
    timeout_scale: float = 1.0,
    continue_on_error: bool = False,
    step_json: bool = False,
    capture_top_app_on_error: bool = True,
    stop_on_opaque: bool = False,
) -> dict[str, Any]:
    t_total = time.perf_counter()
    if not steps:
        return {
            "ok": True,
            "serial": serial,
            "steps_total": 0,
            "steps_passed": 0,
            "elapsed_ms": 0.0,
            "snapshots": [],
            "results": [],
        }

    # Pre-resolve device serial once so individual steps don't repeat `adb devices -l`.
    resolved_serial = serial
    if resolved_serial is None:
        non_sleep = [s for s in steps if s and s[0] not in ("sleep", "devices")]
        if non_sleep:
            resolved_serial = resolve_serial(None)

    results: list[dict[str, Any]] = []
    snapshots: list[str] = []
    passed = 0
    overall_ok = True
    failed_top_app: Optional[dict[str, str]] = None
    stopped_on_opaque = False
    stopped_reason: Optional[str] = None
    stopped_at_step: Optional[int] = None
    skipped_steps = 0
    opaque_snapshot: Optional[str] = None

    def _record_snapshot(path: str) -> None:
        if path and path not in snapshots:
            snapshots.append(path)

    for idx, tokens in enumerate(steps, start=1):
        cmd_name = tokens[0]
        t_step = time.perf_counter()

        if cmd_name == "sleep":
            try:
                sec = float(tokens[1]) if len(tokens) > 1 else 0.2
                time.sleep(max(0.0, sec))
                dt = round((time.perf_counter() - t_step) * 1000, 1)
                results.append({"step": idx, "cmd": tokens, "ok": True, "output": f"Slept {sec}s", "elapsed_ms": dt})
                passed += 1
            except Exception as exc:
                dt = round((time.perf_counter() - t_step) * 1000, 1)
                results.append({"step": idx, "cmd": tokens, "ok": False, "error": str(exc), "elapsed_ms": dt})
                overall_ok = False
                if not continue_on_error:
                    break
            continue

        if cmd_name in ("batch", "daemon"):
            dt = round((time.perf_counter() - t_step) * 1000, 1)
            results.append({
                "step": idx,
                "cmd": tokens,
                "ok": False,
                "error": f"Nested '{cmd_name}' command is not allowed inside batch.",
                "elapsed_ms": dt,
            })
            overall_ok = False
            if not continue_on_error:
                break
            continue

        full_argv: list[str] = ["--no-daemon"]
        if resolved_serial:
            full_argv.extend(["-s", resolved_serial])
        if timeout_scale != 1.0:
            full_argv.extend(["--timeout-scale", str(timeout_scale)])
        if step_json:
            full_argv.append("--json")
        full_argv.extend(tokens)

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        step_ok = True
        error_msg: Optional[str] = None

        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                cli_group.main(args=full_argv, prog_name="aap", standalone_mode=False)
        except click.exceptions.Exit as exc:
            if exc.exit_code != 0:
                step_ok = False
                error_msg = err_buf.getvalue().strip() or f"Exited with code {exc.exit_code}"
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code != 0:
                step_ok = False
                error_msg = err_buf.getvalue().strip() or f"Exited with code {code}"
        except Exception as exc:
            step_ok = False
            error_msg = str(exc)

        dt = round((time.perf_counter() - t_step) * 1000, 1)
        stdout_text = out_buf.getvalue().strip()
        entry: dict[str, Any] = {
            "step": idx,
            "cmd": tokens,
            "ok": step_ok,
            "elapsed_ms": dt,
        }
        if stdout_text:
            if step_json:
                try:
                    entry["data"] = json.loads(stdout_text)
                except json.JSONDecodeError:
                    entry["output"] = stdout_text
            else:
                entry["output"] = stdout_text

        data_obj = entry.get("data")
        if not step_ok and isinstance(data_obj, dict) and data_obj.get("error_code"):
            entry["error_code"] = data_obj["error_code"]
            if error_msg and error_msg.startswith("Exited with code") and data_obj.get("error"):
                error_msg = f"[{data_obj['error_code']}] {data_obj['error']}"
        elif not step_ok and isinstance(entry.get("output"), str) and "hierarchy_timeout" in entry["output"]:
            entry["error_code"] = "hierarchy_timeout"

        if error_msg:
            entry["error"] = error_msg
        elif err_buf.getvalue().strip():
            entry["stderr"] = err_buf.getvalue().strip()

        step_snaps = _extract_step_snapshots(entry)
        for sp in step_snaps:
            _record_snapshot(sp)

        if not step_ok and capture_top_app_on_error and cmd_name != "devices":
            top_app = _safe_top_app(resolved_serial)
            if top_app:
                entry["top_app"] = top_app
                failed_top_app = top_app

        results.append(entry)
        if step_ok:
            passed += 1
        else:
            overall_ok = False
            if not continue_on_error:
                break

        if stop_on_opaque and _has_opaque_surface(entry):
            if step_snaps:
                opaque_snapshot = step_snaps[-1]
            elif resolved_serial:
                try:
                    from .cli import _resolve_snap_options
                    from .vision import capture_snapshot

                    try:
                        fb_w, fb_q = _resolve_snap_options(
                            max_width=None,
                            quality=None,
                            preset=None,
                            default_width=1080,
                            default_quality=80,
                        )
                    except Exception:
                        fb_w, fb_q = 1080, 80
                    snap_res = capture_snapshot(
                        resolved_serial,
                        None,
                        max_width=fb_w,
                        quality=fb_q,
                        som=False,
                    )
                    if isinstance(snap_res, dict) and snap_res.get("path"):
                        opaque_snapshot = str(snap_res["path"])
                        _record_snapshot(opaque_snapshot)
                except Exception:
                    opaque_snapshot = None
            stopped_on_opaque = True
            stopped_reason = "opaque_ui_surface"
            stopped_at_step = idx
            skipped_steps = len(steps) - idx
            break

    payload: dict[str, Any] = {
        "ok": overall_ok,
        "serial": resolved_serial,
        "steps_total": len(steps),
        "steps_passed": passed,
        "elapsed_ms": round((time.perf_counter() - t_total) * 1000, 1),
        "snapshots": snapshots,
        "results": results,
    }
    if stopped_on_opaque:
        payload["stopped_on_opaque"] = True
        payload["stopped_reason"] = stopped_reason
        payload["stopped_at_step"] = stopped_at_step
        payload["skipped_steps"] = skipped_steps
        if opaque_snapshot:
            payload["opaque_snapshot"] = opaque_snapshot
    if not overall_ok and failed_top_app:
        payload["top_app"] = failed_top_app
    return payload
