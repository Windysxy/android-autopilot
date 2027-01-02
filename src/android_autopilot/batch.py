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
    "annotate": "--annotate",
    "state": "--state",
    "state_id": "--state",
    "space": "--space",
    "verify_pkg": "--verify-pkg",
    "since_state": "--since-state",
}

_FALSE_FLAG_ALIASES = {
    "restore_ime": "--keep-ime",
    "analyze": "--no-analyze",
    "annotate": "--no-annotate",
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

_HARD_ABORT_ERROR_CODES = frozenset(
    {
        "guard_fg_app_changed",
        "guard_roi_changed",
        "stale_state_ref",
        "blocked_by_new_window",
        "blocked_by_pkg_policy",
        "blocked_by_label_policy",
        "uncertain_action_outcome",
        "device_busy",
    }
)
_TEXT_ERROR_CODE_RE = re.compile(r"^\[(?:BLOCKED|ERROR)\]\s+([a-z0-9_]+):", re.MULTILINE)
_STDERR_ERROR_CODE_RE = re.compile(r"Error\s+\[([a-z0-9_]+)\]:")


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


class BatchStep(list):
    """A `list[str]` argv that optionally carries deterministic fallback selector argvs.

    Subclasses `list` so existing callers inspecting `step[0]`, `isinstance(step, list)`,
    `step == [...]`, or serializing with `json.dumps` remain 100% backward compatible.
    """

    def __init__(self, argv: list[str], fallbacks: Optional[list[list[str]]] = None) -> None:
        super().__init__(argv)
        self.fallbacks: list[list[str]] = [list(fb) for fb in (fallbacks or [])]


def _dict_step_to_argv(step: dict[str, Any]) -> list[str]:
    cmd = str(step.get("cmd") or step.get("op") or "").strip()
    if not cmd:
        raise ValueError(f"Batch step dict missing 'cmd'/'op': {step!r}")
    if "args" in step and isinstance(step["args"], list):
        return [cmd, *[str(a) for a in step["args"]]]

    argv = [cmd]
    consumed: set[str] = {"cmd", "op", "fallbacks"}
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


def _dict_step_to_batch_step(step: dict[str, Any]) -> list[str]:
    primary = _dict_step_to_argv(step)
    raw_fallbacks = step.get("fallbacks")
    if not raw_fallbacks:
        return primary
    if not isinstance(raw_fallbacks, list):
        raise ValueError(f"Batch step 'fallbacks' must be a list, got {type(raw_fallbacks).__name__}")

    base_cmd = str(step.get("cmd") or step.get("op") or "").strip()
    parsed_fallbacks: list[list[str]] = []
    for fb in raw_fallbacks:
        if isinstance(fb, dict):
            if "cmd" not in fb and "op" not in fb:
                merged = {"cmd": base_cmd, **fb}
            else:
                merged = fb
            parsed_fallbacks.append(_dict_step_to_argv(merged))
        elif isinstance(fb, str):
            tokens = _strip_leading_aap(shlex.split(fb))
            if not tokens:
                continue
            if tokens[0].startswith("-") and base_cmd:
                tokens = [base_cmd, *tokens]
            parsed_fallbacks.append(tokens)
        elif isinstance(fb, list):
            tokens = [str(t) for t in fb]
            if not tokens:
                continue
            if tokens[0].startswith("-") and base_cmd:
                tokens = [base_cmd, *tokens]
            parsed_fallbacks.append(tokens)
        else:
            raise ValueError(f"Unsupported fallback item type: {type(fb).__name__}")

    if not parsed_fallbacks:
        return primary
    return BatchStep(primary, fallbacks=parsed_fallbacks)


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
                steps.append(_dict_step_to_batch_step(item))
            elif isinstance(item, list):
                tokens = _strip_leading_aap([str(t) for t in item])
                if tokens:
                    steps.append(tokens)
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
    steps: list[Any],
    serial: Optional[str] = None,
    timeout_scale: float = 1.0,
    continue_on_error: bool = False,
    step_json: bool = False,
    capture_top_app_on_error: bool = True,
    stop_on_opaque: bool = False,
    verify_pkg: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    t_total = time.perf_counter()
    eff_display = int(display_id or 0)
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

    normalized_steps: list[tuple[list[str], list[list[str]]]] = []
    for raw_step in steps:
        if isinstance(raw_step, dict):
            parsed = _dict_step_to_batch_step(raw_step)
            fallbacks = parsed.fallbacks if isinstance(parsed, BatchStep) else []
            normalized_steps.append((list(parsed), fallbacks))
        elif isinstance(raw_step, BatchStep):
            normalized_steps.append((list(raw_step), list(raw_step.fallbacks)))
        else:
            normalized_steps.append((list(raw_step), []))

    # Pre-resolve device serial once so individual steps don't repeat `adb devices -l`.
    resolved_serial = serial
    if resolved_serial is None:
        non_sleep = [toks for toks, _ in normalized_steps if toks and toks[0] not in ("sleep", "devices")]
        if non_sleep or verify_pkg:
            resolved_serial = resolve_serial(None)

    if verify_pkg and resolved_serial:
        from .inspect import capture_process_checkpoint, save_verify_checkpoint

        try:
            init_cp = capture_process_checkpoint(resolved_serial, verify_pkg)
            save_verify_checkpoint(resolved_serial, verify_pkg, init_cp, session=session)
        except Exception:
            pass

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
    aborted_speculative_tail = False
    aborted_at_step: Optional[int] = None
    skipped_tail_count = 0

    def _record_snapshot(path: str) -> None:
        if path and path not in snapshots:
            snapshots.append(path)

    def _exec_single_argv(idx: int, argv_tokens: list[str]) -> dict[str, Any]:
        cmd_name = argv_tokens[0]
        t_attempt = time.perf_counter()

        if cmd_name == "sleep":
            try:
                sec = float(argv_tokens[1]) if len(argv_tokens) > 1 else 0.2
                time.sleep(max(0.0, sec))
                dt = round((time.perf_counter() - t_attempt) * 1000, 1)
                return {"step": idx, "cmd": argv_tokens, "ok": True, "output": f"Slept {sec}s", "elapsed_ms": dt}
            except Exception as exc:
                dt = round((time.perf_counter() - t_attempt) * 1000, 1)
                return {"step": idx, "cmd": argv_tokens, "ok": False, "error": str(exc), "elapsed_ms": dt}

        if cmd_name in ("batch", "daemon"):
            dt = round((time.perf_counter() - t_attempt) * 1000, 1)
            return {
                "step": idx,
                "cmd": argv_tokens,
                "ok": False,
                "error": f"Nested '{cmd_name}' command is not allowed inside batch.",
                "elapsed_ms": dt,
            }

        full_argv: list[str] = ["--no-daemon"]
        if resolved_serial:
            full_argv.extend(["-s", resolved_serial])
        if session:
            full_argv.extend(["-S", session])
        if eff_display != 0:
            full_argv.extend(["-d", str(eff_display)])
        if timeout_scale != 1.0:
            full_argv.extend(["--timeout-scale", str(timeout_scale)])
        if step_json:
            full_argv.append("--json")
        full_argv.extend(argv_tokens)

        from . import cli as cli_mod

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        step_ok = True
        error_msg: Optional[str] = None
        outcome: Optional[dict[str, Any]] = None

        cli_mod.clear_last_cmd_outcome()
        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rv = cli_group.main(args=full_argv, prog_name="aap", standalone_mode=False)
            if isinstance(rv, int) and not isinstance(rv, bool) and rv != 0:
                step_ok = False
                error_msg = err_buf.getvalue().strip() or f"Exited with code {rv}"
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
        finally:
            outcome = cli_mod.consume_last_cmd_outcome()

        dt = round((time.perf_counter() - t_attempt) * 1000, 1)
        stdout_text = out_buf.getvalue().strip()
        stderr_text = err_buf.getvalue().strip()
        attempt_entry: dict[str, Any] = {
            "step": idx,
            "cmd": argv_tokens,
            "ok": step_ok,
            "elapsed_ms": dt,
        }
        if stdout_text:
            if step_json:
                try:
                    attempt_entry["data"] = json.loads(stdout_text)
                except json.JSONDecodeError:
                    attempt_entry["output"] = stdout_text
            else:
                attempt_entry["output"] = stdout_text

        data_obj = attempt_entry.get("data")
        if step_ok and isinstance(data_obj, dict) and data_obj.get("ok") is False:
            step_ok = False
            attempt_entry["ok"] = False
            if not error_msg:
                error_msg = str(data_obj.get("error") or data_obj.get("message") or "Step returned ok=False")

        # Extract structured error_code & blocked flag from:
        # (1) parsed JSON data_obj, (2) thread-local CLI outcome slot, (3) text/stderr regex fallback
        extracted_code: Optional[str] = None
        extracted_blocked = False

        if isinstance(data_obj, dict):
            if data_obj.get("error_code"):
                extracted_code = str(data_obj["error_code"])
            if data_obj.get("blocked"):
                extracted_blocked = True

        if isinstance(outcome, dict):
            if not extracted_code and outcome.get("error_code"):
                extracted_code = str(outcome["error_code"])
            if outcome.get("blocked"):
                extracted_blocked = True

        if not extracted_code and stdout_text:
            m_out = _TEXT_ERROR_CODE_RE.search(stdout_text)
            if m_out:
                extracted_code = m_out.group(1)
                if m_out.group(0).startswith("[BLOCKED]"):
                    extracted_blocked = True

        if not extracted_code and stderr_text:
            m_err = _STDERR_ERROR_CODE_RE.search(stderr_text)
            if m_err:
                extracted_code = m_err.group(1)
                if extracted_code in _HARD_ABORT_ERROR_CODES:
                    extracted_blocked = True

        if not extracted_code and not step_ok and isinstance(attempt_entry.get("output"), str):
            if "hierarchy_timeout" in attempt_entry["output"]:
                extracted_code = "hierarchy_timeout"

        if not step_ok:
            if extracted_code:
                attempt_entry["error_code"] = extracted_code
            if extracted_blocked:
                attempt_entry["blocked"] = True
            if error_msg and error_msg.startswith("Exited with code"):
                if isinstance(data_obj, dict) and (data_obj.get("error") or data_obj.get("message")):
                    detail = data_obj.get("error") or data_obj.get("message")
                    error_msg = f"[{extracted_code}] {detail}" if extracted_code else str(detail)
                elif stdout_text and extracted_code:
                    first_ln = stdout_text.splitlines()[0].strip()
                    if first_ln:
                        error_msg = first_ln

        if error_msg:
            attempt_entry["error"] = error_msg
        elif stderr_text:
            attempt_entry["stderr"] = stderr_text
        return attempt_entry

    for idx, (tokens, fallbacks) in enumerate(normalized_steps, start=1):
        cmd_name = tokens[0]
        t_step = time.perf_counter()
        entry = _exec_single_argv(idx, tokens)

        for sp in _extract_step_snapshots(entry):
            _record_snapshot(sp)

        hard_abort = (not entry["ok"]) and (entry.get("error_code") in _HARD_ABORT_ERROR_CODES)

        if not entry["ok"] and fallbacks and not hard_abort:
            primary_error = entry.get("error")
            last_entry = entry
            fb_succeeded = False
            tried_count = 0
            for fb_idx, fb_tokens in enumerate(fallbacks):
                tried_count = fb_idx + 1
                fb_entry = _exec_single_argv(idx, fb_tokens)
                for sp in _extract_step_snapshots(fb_entry):
                    _record_snapshot(sp)
                last_entry = fb_entry
                if fb_entry["ok"]:
                    fb_entry["cmd"] = list(tokens)
                    fb_entry["executed_cmd"] = list(fb_tokens)
                    fb_entry["fallback_used"] = fb_idx
                    if primary_error:
                        fb_entry["primary_error"] = primary_error
                    fb_entry["elapsed_ms"] = round((time.perf_counter() - t_step) * 1000, 1)
                    entry = fb_entry
                    fb_succeeded = True
                    break
                if fb_entry.get("error_code") in _HARD_ABORT_ERROR_CODES:
                    hard_abort = True
                    break
            if not fb_succeeded:
                last_entry["cmd"] = list(tokens)
                last_entry["fallbacks_tried"] = tried_count
                if primary_error and not last_entry.get("error"):
                    last_entry["error"] = primary_error
                last_entry["elapsed_ms"] = round((time.perf_counter() - t_step) * 1000, 1)
                entry = last_entry

        step_ok = bool(entry["ok"])
        step_snaps = _extract_step_snapshots(entry)

        if not step_ok and capture_top_app_on_error and cmd_name not in ("devices", "sleep", "batch", "daemon"):
            top_app = _safe_top_app(resolved_serial)
            if top_app:
                entry["top_app"] = top_app
                failed_top_app = top_app

        results.append(entry)
        if step_ok:
            passed += 1
        else:
            overall_ok = False
            if hard_abort:
                aborted_speculative_tail = True
                aborted_at_step = idx
                skipped_tail_count = len(normalized_steps) - idx
                break
            if not continue_on_error:
                break

        if stop_on_opaque and cmd_name not in ("sleep", "batch", "daemon") and _has_opaque_surface(entry):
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
            skipped_steps = len(normalized_steps) - idx
            break

    evidence_receipt: Optional[dict[str, Any]] = None
    if verify_pkg and not aborted_speculative_tail and resolved_serial:
        from .actions import perform_verify

        evidence_receipt = perform_verify(
            resolved_serial,
            verify_pkg,
            session=session,
            display_id=eff_display,
        )
        if not evidence_receipt.get("ok"):
            overall_ok = False

    payload: dict[str, Any] = {
        "ok": overall_ok,
        "serial": resolved_serial,
        "steps_total": len(normalized_steps),
        "steps_passed": passed,
        "elapsed_ms": round((time.perf_counter() - t_total) * 1000, 1),
        "snapshots": snapshots,
        "results": results,
    }
    if aborted_speculative_tail:
        payload["aborted_speculative_tail"] = True
        payload["aborted_at_step"] = aborted_at_step
        payload["skipped_tail_count"] = skipped_tail_count
    if evidence_receipt is not None:
        payload["evidence_receipt"] = evidence_receipt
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
