from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import asdict
from typing import Any, Optional

import click

from . import __version__
from .actions import (
    _SAFE_ASCII_TEXT_RE,
    dump_ui_tree_detailed,
    open_target,
    perform_click,
    perform_swipe,
    perform_type,
    perform_verify,
    press_key,
    scroll_to_element,
    wait_for_condition,
)
from .device import connect_u2, list_devices, resolve_serial, run_adb
from .device_lock import DeviceLockTimeoutError
from .entrypoint import normalize_session_name
from .inspect import (
    format_notifications_text,
    format_state_summary,
    format_top_app,
    get_logcat,
    get_notifications,
    inspect_device_state,
)

SNAP_PRESETS: dict[str, tuple[int, int]] = {
    "fast": (720, 70),
    "agent": (540, 60),
}

AGENT_CHEAT_SHEET = """# Android Autopilot (aap) — Compact Agent Cheat Sheet
Global: aap [-s SERIAL] [-S SESSION] [-d DISPLAY] [--json] [--slow] [--no-daemon] <cmd>
Inspect:
  tree [-i] [--max N] [--settle|--settle-ms MS] [--dump-timeout S] [--include-occluded|--include-offscreen]
  observe [-i|--all-nodes] [--preset agent|fast|standard] [--recheck-ms MS] [--dump-timeout S] [--force-snap]
  state [--pkg PKG] [--no-notifs] [--log-lines N] | notifs [--pkg PKG] | logcat [--pkg PKG] [-n N] [-l E]
  snap [--som] [--preset agent|fast|standard] [--max-width W] [--quality Q] [--dump-timeout S] [-o PATH]
Act:
  click (--index N|--label L|--text T|--desc D|--id ID|--xy X,Y) [--state ST] [--space screen|capture] [--guard-ref ID|PATH] [--wait-stable] [-o PATH]
  type "TEXT" [--index N|--id ID|--label L|--xy X,Y] [--state ST] [--space screen|capture] [--clear] [--enter] [--restore-ime|--keep-ime]
  swipe (up|down|left|right|--from X1,Y1 --to X2,Y2) [--state ST] [--space screen|capture] [--id ID|--index N] [--wait-stable] [-o PATH]
  scroll-to (--label L|--text T|--id ID) [--direction up|down|left|right] [--scale R] [--duration-ms MS] [--click]
  key (back|home|recent|enter|wakeup|unlock|sleep|del) | open (PKG|PKG/.Act|uri://) [--cold|--restart]
Wait, Verify, Record & Batch:
  wait (--text T|--label L|--id ID|--activity ACT|--pkg PKG|--wait-stable) [--roi x,y,w,h] [--settle] [-o PATH]
  verify --pkg PKG [--mark|--since-state ST] [--text T|--id ID|--label L] | record (start [-o MP4] [--annotate]|stop|status|analyze MP4)
  batch -c 'cmd1; sleep 0.3; cmd2' [--verify-pkg PKG] [--continue-on-error] [--stop-on-opaque] (-f file or stdin; `sleep <sec>`)
Setup: doctor | devices | prep [--restore] | unlock [--pin-env VAR] | daemon (start [--stream] [--policy FILE]|stream|status [--check]|stop)
Env: ANDROID_SERIAL, AAP_SESSION, AAP_TIMEOUT_SCALE, AAP_DUMP_TIMEOUT, AAP_LOCK_TIMEOUT, AAP_SNAP_PRESET=agent, AAP_SNAP_MAX_WIDTH=720"""


_OUTCOME_LOCAL = threading.local()


def clear_last_cmd_outcome() -> None:
    _OUTCOME_LOCAL.last_outcome = None


def record_last_cmd_outcome(error_code: Optional[str], blocked: bool = False) -> None:
    if error_code or blocked:
        _OUTCOME_LOCAL.last_outcome = {
            "error_code": str(error_code) if error_code else None,
            "blocked": bool(blocked),
        }


def consume_last_cmd_outcome() -> Optional[dict[str, Any]]:
    val = getattr(_OUTCOME_LOCAL, "last_outcome", None)
    _OUTCOME_LOCAL.last_outcome = None
    return val


def _parse_optional_env_int(name: str) -> Optional[int]:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise click.BadParameter(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _resolve_snap_options(
    max_width: Optional[int],
    quality: Optional[int],
    preset: Optional[str],
    default_width: int,
    default_quality: int,
) -> tuple[int, int]:
    """Resolve effective screenshot `(max_width, quality)`.

    Precedence: CLI `--max-width`/`--quality` > CLI `--preset` >
    `AAP_SNAP_MAX_WIDTH`/`AAP_SNAP_QUALITY` > `AAP_SNAP_PRESET` > command defaults.
    """
    eff_w, eff_q = default_width, default_quality

    env_preset = (os.environ.get("AAP_SNAP_PRESET") or "").strip().lower()
    if env_preset:
        if env_preset == "standard":
            eff_w, eff_q = default_width, default_quality
        elif env_preset in SNAP_PRESETS:
            eff_w, eff_q = SNAP_PRESETS[env_preset]
        else:
            raise click.BadParameter(
                f"Environment variable AAP_SNAP_PRESET must be 'standard', 'fast', or 'agent', got {env_preset!r}"
            )

    env_w = _parse_optional_env_int("AAP_SNAP_MAX_WIDTH")
    env_q = _parse_optional_env_int("AAP_SNAP_QUALITY")
    if env_w is not None:
        eff_w = env_w
    if env_q is not None:
        eff_q = env_q

    if preset is not None:
        p = preset.strip().lower()
        if p == "standard":
            eff_w, eff_q = default_width, default_quality
        elif p in SNAP_PRESETS:
            eff_w, eff_q = SNAP_PRESETS[p]

    if max_width is not None:
        eff_w = max_width
    if quality is not None:
        eff_q = quality

    eff_w = max(0, eff_w)
    eff_q = max(1, min(95, eff_q))
    return eff_w, eff_q


def _print_agent_help(ctx: click.Context, param: click.Parameter, value: bool) -> None:
    if not value or ctx.resilient_parsing:
        return
    click.echo(AGENT_CHEAT_SHEET)
    ctx.exit(0)


def _emit(data: Any, as_json: bool, text_fallback: Optional[str] = None) -> None:
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    elif text_fallback is not None:
        click.echo(text_fallback)
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _parse_xy(raw: Optional[str], option_name: str = "--xy") -> Optional[tuple[int, int]]:
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
    parts = [p.strip() for p in cleaned.split(",")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise click.BadParameter(f"{option_name} expects format `x,y`, e.g. `500,800`")
    try:
        return (int(parts[0]), int(parts[1]))
    except ValueError as exc:
        raise click.BadParameter(f"{option_name} expects integer coordinates `x,y`, got {raw!r}") from exc


def _parse_roi_opt(raw: Optional[str]) -> Optional[tuple[float, float, float, float]]:
    if not raw:
        return None
    from .visual_ops import parse_roi

    try:
        return parse_roi(raw)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--roi") from exc


def _exit_if_blocked(
    res: dict[str, Any],
    state: ContextState,
    *,
    default_code: str = "action_blocked",
    default_msg: str = "Action aborted.",
) -> None:
    if not (res.get("blocked") or not res.get("ok")):
        return
    code = str(res.get("error_code") or default_code)
    detail = str(res.get("error") or res.get("message") or default_msg)
    extra = f" (saved: {res['on_change_path']})" if res.get("on_change_path") else ""
    record_last_cmd_outcome(code, blocked=bool(res.get("blocked")))
    _emit(res, state.as_json, f"[BLOCKED] {code}: {detail}{extra}")
    sys.exit(1)


class ContextState:
    def __init__(
        self,
        serial: Optional[str],
        as_json: bool,
        timeout_scale: float = 1.0,
        session: Optional[str] = None,
        display_id: int = 0,
    ) -> None:
        self.serial = serial
        self.as_json = as_json
        self.timeout_scale = max(0.5, float(timeout_scale))
        self.session = normalize_session_name(session) or None
        self.display_id = int(display_id or 0)


class _AutopilotGroup(click.Group):
    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except DeviceLockTimeoutError as exc:
            record_last_cmd_outcome(exc.error_code, blocked=True)
            state = ctx.obj if isinstance(ctx.obj, ContextState) else None
            if state is not None and state.as_json:
                _emit(
                    {
                        "ok": False,
                        "error_code": exc.error_code,
                        "error": str(exc),
                        "serial": exc.serial,
                        "timeout": exc.timeout,
                    },
                    True,
                )
            else:
                click.echo(f"Error [{exc.error_code}]: {exc}", err=True)
            ctx.exit(1)


pass_state = click.make_pass_decorator(ContextState)


@click.group(cls=_AutopilotGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "-v", "--version")
@click.option(
    "--agent-help",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_print_agent_help,
    help="Print a compact (<20-line) command cheat sheet for AI agent system prompts and exit.",
)
@click.option("-s", "--serial", envvar="ANDROID_SERIAL", default=None, help="Target ADB device serial.")
@click.option(
    "-S",
    "--session",
    envvar="AAP_SESSION",
    default=None,
    help="Isolated session name (alphanumeric/_/-, max 32 chars; isolates daemon socket, tree cache, and recording state).",
)
@click.option(
    "-d",
    "--display",
    "display_id",
    type=int,
    default=0,
    show_default=True,
    help="Target Android display ID (default: 0).",
)
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
@click.option(
    "--timeout-scale",
    envvar="AAP_TIMEOUT_SCALE",
    type=float,
    default=1.0,
    show_default=True,
    help="Multiply waits and settle windows (e.g. 2.0 for slow/low-end devices).",
)
@click.option("--slow", is_flag=True, help="Slow/laggy device preset (ensures timeout-scale >= 2.0).")
@click.option("--no-daemon", is_flag=True, help="Bypass local Unix socket daemon and execute directly.")
@click.pass_context
def cli(
    ctx: click.Context,
    serial: Optional[str],
    session: Optional[str],
    display_id: int,
    as_json: bool,
    timeout_scale: float,
    slow: bool,
    no_daemon: bool,
) -> None:
    """Android Autopilot (aap) — Fast, semantic-first Android debugging CLI for AI agents."""
    effective_scale = max(timeout_scale, 2.0) if slow else timeout_scale
    norm_session = normalize_session_name(session) or None
    prev_session_env = os.environ.get("AAP_SESSION")
    if session is not None:
        if norm_session:
            os.environ["AAP_SESSION"] = norm_session
        else:
            os.environ.pop("AAP_SESSION", None)

        def _restore_session_env() -> None:
            if prev_session_env is None:
                os.environ.pop("AAP_SESSION", None)
            else:
                os.environ["AAP_SESSION"] = prev_session_env

        ctx.call_on_close(_restore_session_env)

    ctx.obj = ContextState(
        serial=serial,
        as_json=as_json,
        timeout_scale=effective_scale,
        session=norm_session,
        display_id=display_id,
    )


@cli.command()
@pass_state
def devices(state: ContextState) -> None:
    """List connected ADB devices with model, ABI, and Android version."""
    devs = list_devices(detailed=True)
    if state.as_json:
        _emit({"ok": True, "devices": [asdict(d) for d in devs]}, True)
        return
    if not devs:
        click.echo("No devices connected.")
        return
    for d in devs:
        extra = f"model={d.model} abi={d.abi} android={d.android_release} (API {d.sdk})" if d.state == "device" else ""
        click.echo(f"{d.serial}  [{d.state}]  {extra}".rstrip())


@cli.command()
@pass_state
def doctor(state: ContextState) -> None:
    """Run read-only host & device pre-flight checks (ADB, OEM input perms, OS version, animations, lockscreen)."""
    from .diagnostics import run_doctor

    res = run_doctor(state.serial)
    if state.as_json:
        _emit(res, True)
    else:
        status = "OPTIMAL" if res["ready_optimal"] else ("READY (with warnings)" if res["ok"] else "BLOCKED")
        lines = [f"Android Autopilot Doctor: {status} ({res['elapsed_ms']} ms)"]
        dev = res.get("checks", {}).get("device_info")
        if dev:
            oem = f" / {dev['oem_os']}" if dev.get("oem_os") else ""
            lines.append(
                f"Device: {dev.get('manufacturer', '')} {dev.get('model', '')} "
                f"(Android {dev.get('android_release', '?')} API {dev.get('sdk', '?')}{oem}, wake={dev.get('wakefulness', '?')})"
            )
        for err in res["errors"]:
            lines.append(f"[ERROR] {err['code']}: {err['message']}")
            if err.get("hint"):
                lines.append(f"  -> {err['hint']}")
        for warn in res["warnings"]:
            lines.append(f"[WARN]  {warn['code']}: {warn['message']}")
            if warn.get("hint"):
                lines.append(f"  -> {warn['hint']}")
        if not res["errors"] and not res["warnings"]:
            lines.append("All host and device checks passed cleanly.")
        click.echo("\n".join(lines))
    if not res["ok"]:
        sys.exit(1)


@cli.command()
@click.option("--no-animations/--keep-animations", default=True, help="Disable system animations for faster UI transitions.")
@click.option("--stay-awake/--no-stay-awake", default=True, help="Keep screen awake while plugged in (AC/USB/wireless via stayon true).")
@click.option("--restore", is_flag=True, help="Restore pre-prep animations & stay-on from saved snapshot (fallback: 1.0x / false) and original system IME.")
@pass_state
def prep(state: ContextState, no_animations: bool, stay_awake: bool, restore: bool) -> None:
    """Prepare a test device (or `--restore` saved animations, stay-on, and original IME after testing)."""
    from .setup_device import prepare_device

    if restore:
        serial = resolve_serial(state.serial)
        res = prepare_device(serial, None, restore=True)
    else:
        serial, d = connect_u2(state.serial)
        res = prepare_device(serial, d, disable_animations=no_animations, stay_awake=stay_awake, restore=False)

    if state.as_json:
        _emit(res, True)
    else:
        mode = res.get("mode", "prep")
        status = "OK" if res["ok"] else "FAILED"
        extra = ""
        if mode == "restore":
            if res.get("restored_from_snapshot"):
                extra = " (from snapshot)"
            elif res.get("restored_from_fallback"):
                fb = str(res.get("fallback_label") or "1.0")
                extra = f" ({fb})" if fb.startswith("restored_from_fallback") else f" (restored_from_fallback({fb}))"
            else:
                extra = " (defaults)"
        lines = [f"Prep [{mode}] {status}{extra} ({res['elapsed_ms']} ms)"]
        for k, v in res.get("checks", {}).items():
            if isinstance(v, dict):
                if v.get("ok"):
                    if v.get("dismissed"):
                        detail = f"ok (dismissed via {v.get('method', 'auto')})"
                    elif v.get("already_unlocked"):
                        detail = "ok (already_unlocked)"
                    else:
                        detail = "ok"
                else:
                    detail = f"failed: {v.get('error') or v.get('reason') or ''}"
                if v.get("elapsed_ms") is not None:
                    detail += f" ({v['elapsed_ms']} ms)"
                lines.append(f"  {k}: {detail}")
                if v.get("hint"):
                    lines.append(f"    -> {v['hint']}")
            else:
                lines.append(f"  {k}: {v}")
        click.echo("\n".join(lines))
    if not res["ok"]:
        sys.exit(1)


@cli.command(name="unlock")
@click.option(
    "--pin-env",
    default=None,
    help="Environment variable name holding lockscreen PIN/password (never pass plaintext PIN on CLI).",
)
@pass_state
def unlock_cmd(state: ContextState, pin_env: Optional[str]) -> None:
    """Wake screen and safely unlock the device (reads optional PIN/password only from --pin-env)."""
    from .setup_device import unlock_device

    serial = resolve_serial(state.serial)
    res = unlock_device(serial, pin_env=pin_env)
    if state.as_json:
        _emit(res, True)
    else:
        elapsed = f", {res['elapsed_ms']} ms" if res.get("elapsed_ms") is not None else ""
        if res.get("ok"):
            detail = "already_unlocked" if res.get("already_unlocked") else f"unlocked via {res.get('method', 'auto')}"
            click.echo(f"Unlock OK ({detail}{elapsed})")
        else:
            reason = res.get("reason") or res.get("error") or "unknown"
            lines = [f"Unlock FAILED ({reason}{elapsed})"]
            detail_msg = res.get("hint") or res.get("message")
            if detail_msg:
                lines.append(f"  -> {detail_msg}")
            click.echo("\n".join(lines))
    if not res.get("ok"):
        sys.exit(1)


@cli.command()
@click.option("--interactive-only", "-i", is_flag=True, help="Only show clickable/editable/scrollable/checkable elements.")
@click.option("--max", "max_elements", default=150, show_default=True, help="Maximum elements to emit.")
@click.option("--compressed", is_flag=True, help="Use compressed UI hierarchy dump.")
@click.option("--include-occluded", is_flag=True, help="Include nodes from lower stacked Fragments/overlays.")
@click.option("--include-offscreen", is_flag=True, help="Include nodes whose bounds lie outside the screen viewport.")
@click.option("--settle", is_flag=True, help="Wait for UI hierarchy to settle (250ms quiet window) before dumping.")
@click.option("--settle-ms", type=int, default=0, help="Custom quiet settle window in milliseconds before dumping.")
@click.option("--dump-timeout", type=float, default=None, help="Max seconds to wait for UI hierarchy dump (default: 6s or AAP_DUMP_TIMEOUT).")
@pass_state
def tree(
    state: ContextState,
    interactive_only: bool,
    max_elements: int,
    compressed: bool,
    include_occluded: bool,
    include_offscreen: bool,
    settle: bool,
    settle_ms: int,
    dump_timeout: Optional[float],
) -> None:
    """Dump pruned semantic UI tree and cache element indices for instant `click --index`."""
    from .ui_tree import HierarchyTimeoutError

    t0 = time.perf_counter()
    serial, d = connect_u2(state.serial)
    eff_settle_ms = settle_ms if settle_ms > 0 else (250 if settle else 0)
    tree_scope_kw: dict[str, Any] = {}
    if state.session is not None:
        tree_scope_kw["session"] = state.session
    if state.display_id != 0:
        tree_scope_kw["display_id"] = state.display_id
    try:
        res = dump_ui_tree_detailed(
            serial,
            d,
            interactive_only=interactive_only,
            max_elements=max_elements,
            compressed=compressed,
            timeout_scale=state.timeout_scale,
            include_offscreen=include_offscreen,
            include_occluded=include_occluded,
            settle_ms=eff_settle_ms,
            dump_timeout=dump_timeout,
            **tree_scope_kw,
        )
    except HierarchyTimeoutError as exc:
        from .vision import capture_snapshot

        record_last_cmd_outcome("hierarchy_timeout", blocked=False)

        fallback_snap: Optional[dict[str, Any]] = None
        try:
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
            snap_res = capture_snapshot(serial, None, max_width=fb_w, quality=fb_q, som=False)
            fallback_snap = {
                "path": snap_res["path"],
                "output_size": snap_res["output_size"],
                "original_size": snap_res.get("original_size"),
                "som": False,
            }
        except Exception:
            fallback_snap = None

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        warn = {
            "code": "hierarchy_timeout",
            "message": str(exc),
            "hint": (
                "UI hierarchy dump timed out (common on live video/animation screens). "
                "Inspect the fallback screenshot and use `aap click --xy X,Y` or `aap type \"...\" --xy X,Y`."
            ),
        }
        if state.as_json:
            _emit(
                {
                    "ok": False,
                    "error_code": "hierarchy_timeout",
                    "error": str(exc),
                    "serial": serial,
                    "count": 0,
                    "elements": [],
                    "warnings": [warn],
                    "fallback_snapshot": fallback_snap,
                    "elapsed_ms": elapsed_ms,
                },
                True,
            )
        else:
            lines = [f"[ERROR] hierarchy_timeout: {exc} ({elapsed_ms} ms)"]
            if fallback_snap:
                lines.append(
                    f"Fallback snapshot: {fallback_snap['path']} "
                    f"({fallback_snap['output_size'][0]}x{fallback_snap['output_size'][1]})"
                )
            lines.append(f"Hint: {warn['hint']}")
            click.echo("\n".join(lines))
        sys.exit(1)
    elements = res["elements"]
    warnings = res["warnings"]
    meta = res["meta"]
    quality = res["quality"]
    state_id = res.get("state_id")
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

    if state.as_json:
        json_payload: dict[str, Any] = {
            "ok": True,
            "serial": serial,
            "count": len(elements),
            "meta": meta,
            "quality": quality,
            "warnings": warnings,
            "elapsed_ms": elapsed_ms,
            "elements": [asdict(e) for e in elements],
        }
        if state_id:
            json_payload["state_id"] = state_id
        _emit(json_payload, True)
        return

    filtered_notes: list[str] = []
    if meta.get("offscreen_filtered"):
        filtered_notes.append(f"{meta['offscreen_filtered']} offscreen")
    if meta.get("occluded_filtered"):
        filtered_notes.append(f"{meta['occluded_filtered']} occluded")
    suffix = f" [filtered: {', '.join(filtered_notes)}]" if filtered_notes else ""
    state_tag = f" [state={state_id}]" if state_id else ""

    lines = [f"# {len(elements)} elements ({elapsed_ms} ms){suffix}{state_tag} — use `aap click --index N` or `--label`"]
    for warn in warnings:
        lines.append(f"[WARN] {warn['code']}: {warn['message']} -> {warn['hint']}")
    lines.extend(e.format_line() for e in elements)
    click.echo("\n".join(lines))


@cli.command()
@click.option("--index", "-n", type=int, default=None, help="1-based element index from last `tree` or `snap --som`.")
@click.option("--text", "-t", default=None, help="Match element text.")
@click.option("--id", "resource_id", default=None, help="Match resource-id (short name or full pkg:id/name).")
@click.option("--desc", "-d", default=None, help="Match content-desc.")
@click.option("--label", "-l", default=None, help="Universal match against either text or content-desc.")
@click.option("--xy", default=None, help="Fallback raw pixel coordinates as `x,y`.")
@click.option("--contains", "-c", is_flag=True, help="Use substring match for --text / --desc / --label.")
@click.option("--long", "long_press", is_flag=True, help="Perform a long click.")
@click.option("--clickable", "clickable_only", is_flag=True, help="Require a clickable node or clickable ancestor.")
@click.option("--instance", type=int, default=None, help="0-based instance index to disambiguate duplicate matches.")
@click.option("--wait", "wait_timeout", type=float, default=3.0, show_default=True, help="Max wait seconds for selector.")
@click.option("--guard-ref", default=None, help="TOCTOU guard reference (`<frame_id>` or screenshot path).")
@click.option("--roi-radius", type=float, default=0.08, show_default=True, help="Local click ROI radius (ratio <=1.0 or pixels >1.0).")
@click.option("--guard-threshold", type=float, default=8.0, show_default=True, help="Max allowed local ROI MAD before aborting click.")
@click.option("--on-change-out", default=None, help="Save fresh screenshot to PATH when TOCTOU guard blocks the click.")
@click.option("--guard-pkg", "--guard-app", "guard_pkg", default=None, help="Expected foreground package/app name (aborts with guard_fg_app_changed if different).")
@click.option("--wait-stable", is_flag=True, help="Wait for visual frame convergence (48x48 MAD) after click lands.")
@click.option("--roi", default=None, help="Optional ROI (`x,y,w,h` normalized or action-space pixels) for --wait-stable.")
@click.option("--max-ms", type=int, default=850, show_default=True, help="Max wait budget in ms for --wait-stable.")
@click.option("--mad-threshold", type=float, default=1.5, show_default=True, help="MAD convergence threshold for --wait-stable.")
@click.option("--out", "-o", "output_path", default=None, help="Save converged final frame directly when --wait-stable is set.")
@click.option("--lock-timeout", type=float, default=None, help="Max seconds to wait for device write mutex (default: AAP_LOCK_TIMEOUT or 10s).")
@click.option("--state", "state_id", default=None, help="Bind click to an observed state_id token (e.g. st_xxxxxxxx) for OCC pre-check.")
@click.option(
    "--space",
    type=click.Choice(["screen", "capture"], case_sensitive=False),
    default="screen",
    show_default=True,
    help="Coordinate space for --xy: physical 'screen' pixels or downscaled 'capture' pixels.",
)
@pass_state
def click_cmd(
    state: ContextState,
    index: Optional[int],
    text: Optional[str],
    resource_id: Optional[str],
    desc: Optional[str],
    label: Optional[str],
    xy: Optional[str],
    contains: bool,
    long_press: bool,
    clickable_only: bool,
    instance: Optional[int],
    wait_timeout: float,
    guard_ref: Optional[str],
    roi_radius: float,
    guard_threshold: float,
    on_change_out: Optional[str],
    guard_pkg: Optional[str],
    wait_stable: bool,
    roi: Optional[str],
    max_ms: int,
    mad_threshold: float,
    output_path: Optional[str],
    lock_timeout: Optional[float],
    state_id: Optional[str],
    space: str,
) -> None:
    """Click an element by cached index, resource-id, text, content-desc, universal label, or raw x,y."""
    parsed_xy = _parse_xy(xy, "--xy")
    parsed_roi = _parse_roi_opt(roi)

    if parsed_xy is not None or index is not None:
        serial = resolve_serial(state.serial)
        d = None
    else:
        serial, d = connect_u2(state.serial)
    extra_kw: dict[str, Any] = {}
    if state_id is not None:
        extra_kw["state_id"] = state_id
    if space.lower() != "screen":
        extra_kw["space"] = space.lower()
    if state.session is not None:
        extra_kw["session"] = state.session
    if state.display_id != 0:
        extra_kw["display_id"] = state.display_id
    res = perform_click(
        serial,
        d,
        index=index,
        text=text,
        resource_id=resource_id,
        desc=desc,
        label=label,
        xy=parsed_xy,
        contains=contains,
        long_press=long_press,
        clickable_only=clickable_only,
        instance=instance,
        wait_timeout=wait_timeout,
        timeout_scale=state.timeout_scale,
        guard_ref=guard_ref,
        roi_radius=roi_radius,
        guard_threshold=guard_threshold,
        on_change_out=on_change_out,
        guard_pkg=guard_pkg,
        wait_stable=wait_stable,
        roi=parsed_roi,
        max_ms=max_ms,
        mad_threshold=mad_threshold,
        out_path=output_path,
        lock_timeout=lock_timeout,
        **extra_kw,
    )
    _exit_if_blocked(res, state, default_code="click_blocked", default_msg="Click aborted by guard.")

    extra_parts: list[str] = []
    if res.get("guard"):
        g = res["guard"]
        if "roi_mad" in g:
            extra_parts.append(f"guard=ok(roi_mad={g['roi_mad']})")
    if res.get("state_check"):
        sc = res["state_check"]
        extra_parts.append(f"state={sc.get('tier', 'ok')}")
    if res.get("wait_stable"):
        ws = res["wait_stable"]
        extra_parts.append(f"stable={ws['stable']}({ws['elapsed_ms']}ms)")
    if res.get("screenshot"):
        extra_parts.append(f"saved={res['screenshot']}")
    suffix = f" [{' '.join(extra_parts)}]" if extra_parts else ""
    msg = f"Clicked {res['target']} via {res['method']} ({res['elapsed_ms']} ms){suffix}"
    if res.get("coord_space_warning") and not state.as_json:
        msg = f"{msg}\n[WARN] {res['coord_space_warning']}"
    _emit(res, state.as_json, msg)


cli.add_command(click_cmd, name="click")


@cli.command(name="type")
@click.argument("content")
@click.option("--index", "-n", type=int, default=None, help="Optional cached element index to focus first.")
@click.option("--id", "resource_id", default=None, help="Optional resource-id to focus first.")
@click.option("--text", "-t", default=None, help="Optional text selector to focus first.")
@click.option("--label", "-l", default=None, help="Optional universal text/desc selector to focus first.")
@click.option("--xy", default=None, help="Tap raw screen coordinates X,Y to focus before typing.")
@click.option("--clear", is_flag=True, help="Clear existing text before typing.")
@click.option("--enter", is_flag=True, help="Press Enter after typing.")
@click.option(
    "--restore-ime/--keep-ime",
    default=True,
    show_default=True,
    help="Restore original system IME after AdbKeyboard fallback (use --keep-ime for rapid consecutive Unicode typing).",
)
@click.option("--use-ime", is_flag=True, help="Force uiautomator2 IME input even for pure ASCII text.")
@click.option("--lock-timeout", type=float, default=None, help="Max seconds to wait for device write mutex.")
@click.option("--state", "state_id", default=None, help="Bind typing focus to an observed state_id token.")
@click.option(
    "--space",
    type=click.Choice(["screen", "capture"], case_sensitive=False),
    default="screen",
    show_default=True,
    help="Coordinate space for --xy: physical 'screen' pixels or downscaled 'capture' pixels.",
)
@pass_state
def type_cmd(
    state: ContextState,
    content: str,
    index: Optional[int],
    resource_id: Optional[str],
    text: Optional[str],
    label: Optional[str],
    xy: Optional[str],
    clear: bool,
    enter: bool,
    restore_ime: bool,
    use_ime: bool,
    lock_timeout: Optional[float],
    state_id: Optional[str],
    space: str,
) -> None:
    """Type ASCII or Unicode/Chinese text (auto-records original IME; pure ASCII skips IME switching)."""
    parsed_xy = _parse_xy(xy, "--xy")
    can_degrade_ascii_xy = (
        parsed_xy is not None
        and not clear
        and not use_ime
        and bool(content)
        and bool(_SAFE_ASCII_TEXT_RE.match(content))
    )
    if can_degrade_ascii_xy:
        try:
            serial, d = connect_u2(state.serial)
        except Exception:
            serial = resolve_serial(state.serial)
            d = None
    else:
        serial, d = connect_u2(state.serial)
    extra_kw: dict[str, Any] = {"lock_timeout": lock_timeout} if lock_timeout is not None else {}
    if state_id is not None:
        extra_kw["state_id"] = state_id
    if space.lower() != "screen":
        extra_kw["space"] = space.lower()
    if state.session is not None:
        extra_kw["session"] = state.session
    if state.display_id != 0:
        extra_kw["display_id"] = state.display_id
    res = perform_type(
        serial,
        d,
        content=content,
        index=index,
        resource_id=resource_id,
        text=text,
        label=label,
        xy=parsed_xy,
        clear=clear,
        enter=enter,
        restore_ime=restore_ime,
        use_ime=use_ime,
        timeout_scale=state.timeout_scale,
        **extra_kw,
    )
    _exit_if_blocked(res, state, default_code="type_blocked", default_msg="Type aborted.")
    msg = f"Typed {res['typed_len']} chars ({res['elapsed_ms']} ms)"
    if res.get("coord_space_warning") and not state.as_json:
        msg = f"{msg}\n[WARN] {res['coord_space_warning']}"
    _emit(res, state.as_json, msg)


@cli.command()
@click.argument("direction", required=False, default=None, type=click.Choice(["up", "down", "left", "right"], case_sensitive=False))
@click.option("--scale", type=float, default=0.65, show_default=True, help="Swipe distance ratio (0.1 - 0.9).")
@click.option("--index", "-n", type=int, default=None, help="Swipe inside cached element [N]'s bounds.")
@click.option("--id", "resource_id", default=None, help="Swipe inside element matching resource-id.")
@click.option("--desc", "-d", default=None, help="Swipe inside element matching content-desc.")
@click.option("--label", "-l", default=None, help="Swipe inside element matching text or content-desc.")
@click.option("--from", "from_raw", default=None, help="Custom start coordinates `x1,y1`.")
@click.option("--to", "to_raw", default=None, help="Custom end coordinates `x2,y2`.")
@click.option("--duration-ms", type=int, default=None, help="Custom swipe duration in milliseconds.")
@click.option("--wait-stable", is_flag=True, help="Wait for visual frame convergence (48x48 MAD) after swipe lands.")
@click.option("--roi", default=None, help="Optional ROI (`x,y,w,h`) for --wait-stable.")
@click.option("--max-ms", type=int, default=850, show_default=True, help="Max wait budget in ms for --wait-stable.")
@click.option("--mad-threshold", type=float, default=1.5, show_default=True, help="MAD convergence threshold for --wait-stable.")
@click.option("--out", "-o", "output_path", default=None, help="Save converged final frame directly when --wait-stable is set.")
@click.option("--lock-timeout", type=float, default=None, help="Max seconds to wait for device write mutex.")
@click.option("--state", "state_id", default=None, help="Bind swipe to an observed state_id token.")
@click.option(
    "--space",
    type=click.Choice(["screen", "capture"], case_sensitive=False),
    default="screen",
    show_default=True,
    help="Coordinate space for --from/--to: physical 'screen' pixels or downscaled 'capture' pixels.",
)
@pass_state
def swipe(
    state: ContextState,
    direction: Optional[str],
    scale: float,
    index: Optional[int],
    resource_id: Optional[str],
    desc: Optional[str],
    label: Optional[str],
    from_raw: Optional[str],
    to_raw: Optional[str],
    duration_ms: Optional[int],
    wait_stable: bool,
    roi: Optional[str],
    max_ms: int,
    mad_threshold: float,
    output_path: Optional[str],
    lock_timeout: Optional[float],
    state_id: Optional[str],
    space: str,
) -> None:
    """Swipe full screen, inside a specific control/wheel (`--id`/`--index`), or between `--from` & `--to`."""
    from_xy = _parse_xy(from_raw, "--from")
    to_xy = _parse_xy(to_raw, "--to")
    parsed_roi = _parse_roi_opt(roi)

    if from_xy is not None and to_xy is not None and duration_ms is not None:
        serial = resolve_serial(state.serial)
        d = None
    elif index is not None and duration_ms is not None:
        serial = resolve_serial(state.serial)
        d = None
    else:
        serial, d = connect_u2(state.serial)

    extra_kw: dict[str, Any] = {}
    if state_id is not None:
        extra_kw["state_id"] = state_id
    if space.lower() != "screen":
        extra_kw["space"] = space.lower()
    if state.session is not None:
        extra_kw["session"] = state.session
    if state.display_id != 0:
        extra_kw["display_id"] = state.display_id
    res = perform_swipe(
        d,
        direction=direction,
        scale=scale,
        serial=serial,
        index=index,
        resource_id=resource_id,
        desc=desc,
        label=label,
        from_xy=from_xy,
        to_xy=to_xy,
        duration_ms=duration_ms,
        wait_stable=wait_stable,
        roi=parsed_roi,
        max_ms=max_ms,
        mad_threshold=mad_threshold,
        out_path=output_path,
        lock_timeout=lock_timeout,
        **extra_kw,
    )
    _exit_if_blocked(res, state, default_code="swipe_blocked", default_msg="Swipe aborted.")
    extra = ""
    if res.get("wait_stable"):
        ws = res["wait_stable"]
        extra = f" [stable={ws['stable']}({ws['elapsed_ms']}ms)]"
        if res.get("screenshot"):
            extra += f" [saved={res['screenshot']}]"
    msg = f"Swiped {res['direction']} {res['from']} -> {res['to']} ({res['elapsed_ms']} ms){extra}"
    if res.get("coord_space_warning") and not state.as_json:
        msg = f"{msg}\n[WARN] {res['coord_space_warning']}"
    _emit(res, state.as_json, msg)


@cli.command(name="scroll-to")
@click.option("--text", "-t", default=None, help="Target text to scroll to.")
@click.option("--id", "resource_id", default=None, help="Target resource-id to scroll to.")
@click.option("--desc", "-d", default=None, help="Target content-desc to scroll to.")
@click.option("--label", "-l", default=None, help="Universal match against either text or content-desc.")
@click.option("--exact", is_flag=True, help="Require exact match instead of substring.")
@click.option("--direction", default="up", show_default=True, type=click.Choice(["up", "down", "left", "right"]))
@click.option("--max-swipes", default=8, show_default=True)
@click.option("--scale", type=float, default=0.6, show_default=True, help="Swipe distance ratio per scroll step (0.1-0.95; 0.75 recommended for long Compose lists).")
@click.option("--duration-ms", type=int, default=None, help="Swipe duration in ms for smoother lazy-list scrolling.")
@click.option("--click", "click_found", is_flag=True, help="Click immediately once found (clickable-first).")
@click.option("--clickable", "clickable_only", is_flag=True, help="Only match clickable elements or clickable ancestors.")
@click.option("--container-id", default=None, help="Restrict scroll swipes to container matching resource-id.")
@click.option("--container-index", type=int, default=None, help="Restrict scroll swipes to cached element [N]'s bounds.")
@click.option("--lock-timeout", type=float, default=None, help="Max seconds to wait for device write mutex.")
@pass_state
def scroll_to_cmd(
    state: ContextState,
    text: Optional[str],
    resource_id: Optional[str],
    desc: Optional[str],
    label: Optional[str],
    exact: bool,
    direction: str,
    max_swipes: int,
    scale: float,
    duration_ms: Optional[int],
    click_found: bool,
    clickable_only: bool,
    container_id: Optional[str],
    container_index: Optional[int],
    lock_timeout: Optional[float],
) -> None:
    """Scroll (optionally inside a specific container) until a target element appears."""
    if not (0.1 <= scale <= 0.95):
        raise click.BadParameter(f"--scale must be between 0.1 and 0.95, got {scale}")
    serial, d = connect_u2(state.serial)
    extra_kw: dict[str, Any] = {"lock_timeout": lock_timeout} if lock_timeout is not None else {}
    if state.session is not None:
        extra_kw["session"] = state.session
    if state.display_id != 0:
        extra_kw["display_id"] = state.display_id
    res = scroll_to_element(
        d,
        text=text,
        resource_id=resource_id,
        desc=desc,
        label=label,
        contains=not exact,
        direction=direction,
        max_swipes=max_swipes,
        click_found=click_found,
        clickable_only=clickable_only,
        container_id=container_id,
        container_index=container_index,
        serial=serial,
        timeout_scale=state.timeout_scale,
        scale=scale,
        duration_ms=duration_ms,
        **extra_kw,
    )
    _exit_if_blocked(res, state, default_code="scroll_to_blocked", default_msg="Scroll-to aborted.")
    _emit(res, state.as_json, f"Found after {res['swipes']} swipes ({res['elapsed_ms']} ms)")


@cli.command()
@click.option("--text", "-t", default=None, help="Wait for element text.")
@click.option("--id", "resource_id", default=None, help="Wait for resource-id.")
@click.option("--desc", "-d", default=None, help="Wait for content-desc.")
@click.option("--label", "-l", default=None, help="Wait for element matching text or content-desc.")
@click.option("--activity", default=None, help="Wait for top activity substring.")
@click.option("--pkg", "package", default=None, help="Wait for top package substring.")
@click.option("--exact", is_flag=True, help="Require exact match for --text / --desc / --label.")
@click.option("--gone", is_flag=True, help="Wait until the UI element disappears.")
@click.option("--settle", is_flag=True, help="After matching, wait for UI hierarchy digest to stabilize (~250ms) so transition animations finish.")
@click.option("--settle-ms", type=int, default=None, help="Custom post-match hierarchy stabilization window in milliseconds.")
@click.option("--timeout", type=float, default=10.0, show_default=True, help="Max wait seconds.")
@click.option("--wait-stable", is_flag=True, help="Wait until visual frames converge (48x48 MAD < threshold).")
@click.option("--roi", default=None, help="Optional ROI (`x,y,w,h`) for --wait-stable.")
@click.option("--max-ms", type=int, default=850, show_default=True, help="Max wait budget in ms for --wait-stable.")
@click.option("--mad-threshold", type=float, default=1.5, show_default=True, help="MAD convergence threshold for --wait-stable.")
@click.option("--out", "-o", "output_path", default=None, help="Save converged final frame directly when --wait-stable is set.")
@pass_state
def wait(
    state: ContextState,
    text: Optional[str],
    resource_id: Optional[str],
    desc: Optional[str],
    label: Optional[str],
    activity: Optional[str],
    package: Optional[str],
    exact: bool,
    gone: bool,
    settle: bool,
    settle_ms: Optional[int],
    timeout: float,
    wait_stable: bool,
    roi: Optional[str],
    max_ms: int,
    mad_threshold: float,
    output_path: Optional[str],
) -> None:
    """Poll until a UI element, activity, or visual stability (`--wait-stable`) condition is met."""
    parsed_roi = _parse_roi_opt(roi)
    has_other_cond = any(v is not None for v in (text, resource_id, desc, label, activity, package))

    if wait_stable and not has_other_cond:
        from .vision import wait_until_stable

        serial = resolve_serial(state.serial)
        ws = wait_until_stable(
            serial,
            None,
            roi=parsed_roi,
            max_ms=max_ms,
            mad_threshold=mad_threshold,
            out_path=output_path,
        )
        if state.as_json:
            _emit(ws, True)
        else:
            status = "Stable" if ws["stable"] else "Timed out"
            saved_note = f", saved={ws['path']}" if ws.get("path") else ""
            click.echo(
                f"{status} after {ws['frames_checked']} frames "
                f"(final_mad={ws['final_mad']}, source={ws['source']}, {ws['elapsed_ms']} ms{saved_note})"
            )
        if not ws["stable"]:
            sys.exit(1)
        return

    needs_u2 = any(v is not None for v in (text, resource_id, desc, label)) or settle or (settle_ms is not None and settle_ms > 0)
    if needs_u2:
        serial, d = connect_u2(state.serial)
    else:
        serial = resolve_serial(state.serial)
        d = None
    res = wait_for_condition(
        serial,
        d,
        text=text,
        resource_id=resource_id,
        desc=desc,
        label=label,
        activity=activity,
        package=package,
        contains=not exact,
        gone=gone,
        timeout=timeout,
        timeout_scale=state.timeout_scale,
        settle=settle,
        settle_ms=settle_ms,
    )
    if wait_stable:
        from .vision import wait_until_stable

        ws = wait_until_stable(
            serial,
            d,
            roi=parsed_roi,
            max_ms=max_ms,
            mad_threshold=mad_threshold,
            out_path=output_path,
        )
        res["wait_stable"] = ws
        if ws.get("path"):
            res["screenshot"] = ws["path"]
        if not ws["stable"]:
            res["ok"] = False
            res["stable"] = False
            res["timed_out"] = True
            _emit(res, state.as_json, f"Condition matched, but visual --wait-stable timed out ({ws['elapsed_ms']} ms)")
            sys.exit(1)

    settle_note = ""
    if "settled" in res:
        settle_note = " (settled)" if res["settled"] else " (settle cap reached)"
    _emit(res, state.as_json, f"Condition matched in {res['elapsed_ms']} ms{settle_note}")


@cli.command()
@click.argument("key_name")
@click.option("--lock-timeout", type=float, default=None, help="Max seconds to wait for device write mutex.")
@pass_state
def key(state: ContextState, key_name: str, lock_timeout: Optional[float]) -> None:
    """Press a system key (back, home, recent, enter, wakeup, unlock, volume_up, power, ...)."""
    serial = resolve_serial(state.serial)
    extra_kw: dict[str, Any] = {"lock_timeout": lock_timeout} if lock_timeout is not None else {}
    if state.display_id != 0:
        extra_kw["display_id"] = state.display_id
    res = press_key(serial, None, key_name, **extra_kw)
    if res.get("blocked"):
        _exit_if_blocked(res, state, default_code="key_blocked", default_msg="Key press aborted.")
    if res.get("key") == "unlock":
        if res["ok"]:
            detail = "already_unlocked" if res.get("already_unlocked") else f"dismissed via {res.get('method', 'auto')}"
        else:
            detail = f"failed: {res.get('reason', 'unknown')}"
        msg = f"Pressed unlock ({detail}, {res['elapsed_ms']} ms)"
    elif "keyguard" in res:
        kg = res["keyguard"]
        if kg.get("dismissed"):
            kg_note = f"dismissed via {kg.get('method', 'auto')}"
        elif kg.get("already_unlocked"):
            kg_note = "already_unlocked"
        else:
            kg_note = kg.get("reason", "unknown")
        msg = f"Pressed {res['key']} (keyguard={kg_note}, {res['elapsed_ms']} ms)"
    else:
        msg = f"Pressed {res['key']} ({res['elapsed_ms']} ms)"
    _emit(res, state.as_json, msg)
    if res.get("key") == "unlock" and not res["ok"]:
        record_last_cmd_outcome(res.get("error_code") or "unlock_failed", blocked=False)
        sys.exit(1)


@cli.command(name="open")
@click.argument("target")
@click.option("--cold", is_flag=True, default=False, help="Force-stop the app before launching for a clean cold start.")
@click.option("--restart", is_flag=True, default=False, help="Force-stop the app, wait briefly, and relaunch.")
@click.option("--lock-timeout", type=float, default=None, help="Max seconds to wait for device write mutex.")
@pass_state
def open_cmd(state: ContextState, target: str, cold: bool, restart: bool, lock_timeout: Optional[float]) -> None:
    """Open an app package, component (`pkg/.Activity`), or deeplink URL (`scheme://...`)."""
    if "://" in target or "/" in target:
        serial = resolve_serial(state.serial)
        d = None
    else:
        serial, d = connect_u2(state.serial)
    extra_kw: dict[str, Any] = {"lock_timeout": lock_timeout} if lock_timeout is not None else {}
    if state.display_id != 0:
        extra_kw["display_id"] = state.display_id
    res = open_target(serial, d, target, cold=cold, restart=restart, **extra_kw)
    _exit_if_blocked(res, state, default_code="open_blocked", default_msg="Open aborted.")
    if res.get("restarted"):
        msg = f"Opened {res['target']} [{res['mode']}, restart] ({res['elapsed_ms']} ms)"
    elif res.get("cold_launch"):
        msg = f"Opened {res['target']} [{res['mode']}, cold] ({res['elapsed_ms']} ms)"
    else:
        msg = f"Opened {res['target']} via {res['mode']} ({res['elapsed_ms']} ms)"
    if not state.as_json and res.get("warnings"):
        warn_lines = [msg]
        for warn in res["warnings"]:
            warn_lines.append(f"[WARN] {warn['code']}: {warn['message']} -> {warn.get('hint', '')}".rstrip(" ->"))
        msg = "\n".join(warn_lines)
    _emit(res, state.as_json, msg)


@cli.command()
@click.option("--out", "-o", "output_path", default=None, help="Output image file path (defaults to temp JPEG).")
@click.option(
    "--preset",
    type=click.Choice(["standard", "fast", "agent"], case_sensitive=False),
    default=None,
    help="Size/quality preset: standard (1080px/q80), fast (720px/q70), or agent (540px/q60). Env: AAP_SNAP_PRESET.",
)
@click.option(
    "--max-width",
    type=int,
    default=None,
    help="Downscale max width in pixels (0 = native; default 1080, env AAP_SNAP_MAX_WIDTH).",
)
@click.option(
    "--quality",
    type=int,
    default=None,
    help="JPEG quality 1-95 (default 80, env AAP_SNAP_QUALITY).",
)
@click.option("--som", is_flag=True, help="Overlay Set-of-Mark numbered bounding boxes and print element legend.")
@click.option("--include-occluded", is_flag=True, help="Include occluded lower-Fragment elements in SoM boxes.")
@click.option("--include-disabled", is_flag=True, help="Include disabled (`enabled=false`) elements in SoM boxes.")
@click.option("--dump-timeout", type=float, default=None, help="Max seconds to wait for UI hierarchy dump (default: 6s or AAP_DUMP_TIMEOUT).")
@pass_state
def snap(
    state: ContextState,
    output_path: Optional[str],
    preset: Optional[str],
    max_width: Optional[int],
    quality: Optional[int],
    som: bool,
    include_occluded: bool,
    include_disabled: bool,
    dump_timeout: Optional[float],
) -> None:
    """Capture a fast downscaled screenshot (optionally with Set-of-Mark #N boxes)."""
    from .vision import capture_snapshot

    eff_width, eff_quality = _resolve_snap_options(
        max_width=max_width,
        quality=quality,
        preset=preset,
        default_width=1080,
        default_quality=80,
    )
    if som:
        serial, d = connect_u2(state.serial)
    else:
        serial = resolve_serial(state.serial)
        d = None
    snap_scope_kw: dict[str, Any] = {}
    if state.session is not None:
        snap_scope_kw["session"] = state.session
    if state.display_id != 0:
        snap_scope_kw["display_id"] = state.display_id
    res = capture_snapshot(
        serial,
        d,
        output_path=output_path,
        max_width=eff_width,
        quality=eff_quality,
        som=som,
        include_occluded=include_occluded,
        include_disabled=include_disabled,
        dump_timeout=dump_timeout,
        **snap_scope_kw,
    )
    elements = res.pop("elements", [])
    if state.as_json:
        res["elements"] = [asdict(e) for e in elements]
        _emit(res, True)
        return

    lines = [
        f"Saved: {res['path']} ({res['output_size'][0]}x{res['output_size'][1]} from {res['original_size'][0]}x{res['original_size'][1]}, {res['elapsed_ms']} ms)"
    ]
    for warn in res.get("warnings", []):
        lines.append(f"[WARN] {warn['code']}: {warn['message']} -> {warn['hint']}")
    if som and elements:
        lines.append("# Set-of-Mark clickable elements (use `aap click --index N`):")
        for e in elements:
            if (e.clickable or e.editable or e.checkable or e.long_clickable) and (include_disabled or e.enabled):
                lines.append(e.format_line())
    click.echo("\n".join(lines))


@cli.command()
@click.option("--interactive-only/--all-nodes", "-i", default=True, show_default=True, help="Emit interactive nodes only (default) or all labeled nodes.")
@click.option("--max", "max_elements", default=150, show_default=True, help="Maximum elements to emit.")
@click.option("--out", "-o", "output_path", default=None, help="Optional output JPEG path when visual fallback triggers.")
@click.option(
    "--preset",
    type=click.Choice(["standard", "fast", "agent"], case_sensitive=False),
    default=None,
    help="Fallback screenshot preset: standard (1080px/q75), fast (720px/q70), or agent (540px/q60). Env: AAP_SNAP_PRESET.",
)
@click.option(
    "--max-width",
    type=int,
    default=None,
    help="Downscale width when visual fallback triggers (default 1080, env AAP_SNAP_MAX_WIDTH).",
)
@click.option(
    "--quality",
    type=int,
    default=None,
    help="JPEG quality when visual fallback triggers (default 75, env AAP_SNAP_QUALITY).",
)
@click.option("--som/--no-som", default=True, show_default=True, help="Overlay Set-of-Mark boxes when visual fallback triggers.")
@click.option("--force-snap", is_flag=True, help="Always attach a screenshot alongside the semantic tree.")
@click.option("--include-occluded", is_flag=True, help="Include occluded lower-Fragment elements.")
@click.option(
    "--recheck-ms",
    type=int,
    default=400,
    show_default=True,
    help="Delay before re-checking an empty/loading hybrid tree before taking a fallback screenshot (0 disables).",
)
@click.option("--dump-timeout", type=float, default=None, help="Max seconds to wait for UI hierarchy dump (default: 6s or AAP_DUMP_TIMEOUT).")
@pass_state
def observe(
    state: ContextState,
    interactive_only: bool,
    max_elements: int,
    output_path: Optional[str],
    preset: Optional[str],
    max_width: Optional[int],
    quality: Optional[int],
    som: bool,
    force_snap: bool,
    include_occluded: bool,
    recheck_ms: int,
    dump_timeout: Optional[float],
) -> None:
    """Adaptive observation: returns lightweight tree when semantics are clear, auto-attaches JPEG/SoM on blind spots."""
    from .vision import observe_screen

    eff_width, eff_quality = _resolve_snap_options(
        max_width=max_width,
        quality=quality,
        preset=preset,
        default_width=1080,
        default_quality=75,
    )
    serial, d = connect_u2(state.serial)
    obs_scope_kw: dict[str, Any] = {}
    if state.session is not None:
        obs_scope_kw["session"] = state.session
    if state.display_id != 0:
        obs_scope_kw["display_id"] = state.display_id
    res = observe_screen(
        serial,
        d,
        interactive_only=interactive_only,
        max_elements=max_elements,
        output_path=output_path,
        max_width=eff_width,
        quality=eff_quality,
        som=som,
        force_snap=force_snap,
        include_occluded=include_occluded,
        timeout_scale=state.timeout_scale,
        recheck_delay_ms=recheck_ms,
        dump_timeout=dump_timeout,
        **obs_scope_kw,
    )
    elements = res.pop("elements", [])
    if state.as_json:
        res["elements"] = [asdict(e) for e in elements]
        _emit(res, True)
        return

    recheck_tag = " [rechecked]" if res.get("rechecked") else ""
    degraded_tag = " [degraded]" if res.get("degraded") else ""
    state_tag = f" [state={res['state_id']}]" if res.get("state_id") else ""
    lines = [
        f"# Observe [{res['mode']}]: {len(elements)} elements ({res['elapsed_ms']} ms){recheck_tag}{degraded_tag}{state_tag}"
    ]
    seen_warn_codes: set[str] = set()
    for warn in res.get("warnings", []):
        code = str(warn.get("code") or "")
        seen_warn_codes.add(code)
        hint = warn.get("hint") or ""
        suffix = f" -> {hint}" if hint else ""
        lines.append(f"[WARN] {code}: {warn.get('message', '')}{suffix}")
    if (res.get("degraded") or res.get("error_code") == "hierarchy_timeout") and "hierarchy_timeout" not in seen_warn_codes:
        err_detail = res.get("error") or "UI hierarchy dump timed out; fell back to screenshot."
        lines.append(f"[WARN] hierarchy_timeout: {err_detail}")
    if res.get("snapshot"):
        snap_info = res["snapshot"]
        lines.append(
            f"# Visual fallback attached: {snap_info['path']} "
            f"({snap_info['output_size'][0]}x{snap_info['output_size'][1]}, som={snap_info['som']})"
        )
    lines.extend(e.format_line() for e in elements)
    click.echo("\n".join(lines))


@cli.command(name="state")
@click.option("--pkg", "package", default=None, help="Filter notifications & error logs by package name.")
@click.option("--no-notifs", is_flag=True, help="Skip notification dump for extra speed.")
@click.option(
    "--log-lines",
    type=int,
    default=None,
    help="Recent error logcat lines to include (default: 0 in text mode, 15 with --json).",
)
@pass_state
def state_cmd(state: ContextState, package: Optional[str], no_notifs: bool, log_lines: Optional[int]) -> None:
    """Inspect device state: top activity, pixel screen size, orientation, wake state, notifications, recent errors."""
    eff_log_lines = log_lines if log_lines is not None else (15 if state.as_json else 0)
    serial = resolve_serial(state.serial)
    state_kw: dict[str, Any] = {}
    if state.display_id != 0:
        state_kw["display_id"] = state.display_id
    res = inspect_device_state(
        serial,
        None,
        package=package,
        include_notifications=not no_notifs,
        log_lines=eff_log_lines,
        **state_kw,
    )
    if state.as_json:
        _emit(res, True)
        return
    click.echo(
        format_state_summary(
            res,
            include_notifications=not no_notifs,
            requested_log_lines=eff_log_lines,
        )
    )


@cli.command()
@click.option("--pkg", "package", default=None, help="Filter by package name.")
@click.option("--lines", "-n", type=int, default=40, show_default=True)
@click.option("--level", "-l", default="E", show_default=True, type=click.Choice(["V", "D", "I", "W", "E", "F"], case_sensitive=False))
@pass_state
def logcat(state: ContextState, package: Optional[str], lines: int, level: str) -> None:
    """Fetch recent filtered logcat lines."""
    serial = resolve_serial(state.serial)
    logs = get_logcat(serial, package=package, lines=lines, level=level)
    if state.as_json:
        _emit({"ok": True, "serial": serial, "count": len(logs), "lines": logs}, True)
        return
    click.echo("\n".join(logs) if logs else "(no matching log lines)")


@cli.command()
@click.option("--pkg", "package", default=None, help="Filter notifications by package name.")
@pass_state
def notifs(state: ContextState, package: Optional[str]) -> None:
    """Inspect active notifications (including Android 16+ shortCriticalText & PROMOTED_ONGOING flags)."""
    serial = resolve_serial(state.serial)
    records = get_notifications(serial, package=package)
    if state.as_json:
        _emit({"ok": True, "serial": serial, "count": len(records), "notifications": records}, True)
        return
    click.echo(format_notifications_text(records, package=package))


@cli.command()
@click.argument("apk_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--launch", default=None, help="Optional package or component to launch after install.")
@pass_state
def install(state: ContextState, apk_path: str, launch: Optional[str]) -> None:
    """Install (replace) an APK on the target device and optionally launch it."""
    t0 = time.perf_counter()
    serial = resolve_serial(state.serial)
    res = run_adb(["install", "-r", apk_path], serial=serial, timeout=120.0)
    payload: dict[str, Any] = {
        "ok": "Success" in res.stdout,
        "serial": serial,
        "apk": apk_path,
        "output": res.stdout.strip(),
    }
    if launch and payload["ok"]:
        _, d = connect_u2(serial)
        payload["launched"] = open_target(serial, d, launch)
    payload["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    _emit(payload, state.as_json, f"Installed {apk_path} -> {payload['output']} ({payload['elapsed_ms']} ms)")


@cli.command(name="verify")
@click.option("--pkg", "package", required=True, help="Target application package name to verify.")
@click.option("--mark", is_flag=True, default=False, help="Record a device-clock process checkpoint and exit.")
@click.option("--since-state", default=None, help="Optional state_id token to anchor logcat crash window.")
@click.option("--text", "-t", default=None, help="Require a visible element matching text.")
@click.option("--id", "id_str", default=None, help="Require a visible element matching resource-id.")
@click.option("--label", "-l", default=None, help="Require a visible element matching text or content-desc.")
@pass_state
def verify_cmd(
    state: ContextState,
    package: str,
    mark: bool,
    since_state: Optional[str],
    text: Optional[str],
    id_str: Optional[str],
    label: Optional[str],
) -> None:
    """Verify app health & live UI state (device-clock crash/ANR logcat, PID restart, UI assertion & visual health)."""
    if mark:
        serial = resolve_serial(state.serial)
        d = None
    else:
        serial, d = connect_u2(state.serial)
    res = perform_verify(
        serial,
        package,
        d=d,
        mark=mark,
        text=text,
        id_str=id_str,
        label=label,
        since_state=since_state,
        session=state.session,
        display_id=state.display_id,
    )
    if state.as_json:
        _emit(res, True)
    elif mark:
        click.echo(
            f"Verify checkpoint marked for {package} "
            f"(epoch={res['device_epoch']}, pids={res['pids']}, {res['elapsed_ms']} ms)"
        )
    else:
        ph = res.get("process_health") or {}
        vh = res.get("visual_health")
        vh_note = ""
        if isinstance(vh, dict):
            vh_note = (
                f" | visual(black={vh.get('black_frame_count', 0)}, "
                f"white={vh.get('white_frame_count', 0)}, flash={vh.get('flash_count', 0)})"
            )
        st_note = f" [state={res['final_state_id']}]" if res.get("final_state_id") else ""
        click.echo(
            f"Verify {str(res.get('verdict', 'fail')).upper()} for {package}{st_note} "
            f"[ui={res.get('ui_verified')}, restarted={ph.get('pid_restarted')}, "
            f"fatal={ph.get('fatal_count', 0)}, anr={ph.get('anr_count', 0)}]{vh_note} "
            f"({res['elapsed_ms']} ms)"
        )
    if not res.get("ok"):
        record_last_cmd_outcome("verify_failed", blocked=False)
        sys.exit(1)


@cli.command(name="batch")
@click.argument("script_file", required=False, default=None)
@click.option("-c", "--commands", "commands_text", default=None, help="Inline semicolon/newline-separated commands or JSON array.")
@click.option("-f", "--file", "file_path", default=None, help="Read steps from file path or '-' for stdin (lines or JSON array).")
@click.option("--continue-on-error", is_flag=True, help="Keep running subsequent steps if a step fails.")
@click.option("--stop-on-opaque", is_flag=True, default=False, help="Stop batch immediately and capture a screenshot if opaque_ui_surface is detected.")
@click.option("--verify-pkg", default=None, help="Record checkpoint before step 1 and run `aap verify --pkg PKG` after completion.")
@pass_state
def batch_cmd(
    state: ContextState,
    script_file: Optional[str],
    commands_text: Optional[str],
    file_path: Optional[str],
    continue_on_error: bool,
    stop_on_opaque: bool,
    verify_pkg: Optional[str],
) -> None:
    """Execute multiple aap steps in a single process reusing one uiautomator2 connection.

    Built-in step: `sleep <seconds>` pauses inline without spawning an extra turn.
    When a step fails, the current foreground `top_app` is reported automatically.

    \b
    Examples:
      aap batch -c 'open com.example.app; sleep 0.3; wait --activity MainActivity --settle; tree -i'
      aap batch -c '[{"cmd": "open", "target": "com.example.app"}, {"cmd": "sleep", "seconds": 0.5}, {"cmd": "tree", "interactive_only": true}]'
      aap batch - < steps.txt
    """
    from .batch import parse_batch_steps, run_batch

    resolved_file = file_path or script_file
    if commands_text is None and resolved_file is None:
        if not sys.stdin.isatty():
            resolved_file = "-"
        else:
            raise click.UsageError("Provide steps via `-c \"cmd1; cmd2\"`, `-f file`, or pipe via stdin (`aap batch -`).")

    steps = parse_batch_steps(commands_text=commands_text, file_path=resolved_file)
    batch_extra: dict[str, Any] = {}
    if verify_pkg:
        batch_extra["verify_pkg"] = verify_pkg
    if state.session is not None:
        batch_extra["session"] = state.session
    if state.display_id != 0:
        batch_extra["display_id"] = state.display_id
    res = run_batch(
        cli,
        steps=steps,
        serial=state.serial,
        timeout_scale=state.timeout_scale,
        continue_on_error=continue_on_error,
        step_json=state.as_json,
        stop_on_opaque=stop_on_opaque,
        **batch_extra,
    )
    if state.as_json:
        _emit(res, True)
    else:
        status = "OK" if res["ok"] else "FAILED"
        lines = [f"# Batch {status}: {res['steps_passed']}/{res['steps_total']} passed ({res['elapsed_ms']} ms)"]
        for r in res["results"]:
            cmd_str = " ".join(r["cmd"])
            mark = "OK" if r["ok"] else "FAIL"
            lines.append(f"[{r['step']}] {mark} ({r['elapsed_ms']} ms) {cmd_str}")
            if r.get("output"):
                for ln in str(r["output"]).splitlines():
                    lines.append(f"    {ln}")
            if r.get("error"):
                lines.append(f"    Error: {r['error']}")
            if r.get("top_app"):
                top_str = format_top_app(r["top_app"])
                if top_str:
                    lines.append(f"    Top app: {top_str}")
        if res.get("aborted_speculative_tail"):
            lines.append(
                f"# Aborted speculative tail at step {res.get('aborted_at_step')} "
                f"(skipped {res.get('skipped_tail_count', 0)} step(s))"
            )
        if res.get("evidence_receipt"):
            rc = res["evidence_receipt"]
            ph = rc.get("process_health") or {}
            lines.append(
                f"# Verify {str(rc.get('verdict', 'fail')).upper()} ({rc.get('package')}): "
                f"ui={rc.get('ui_verified')} restarted={ph.get('pid_restarted')} "
                f"fatal={ph.get('fatal_count', 0)} anr={ph.get('anr_count', 0)}"
            )
        if res.get("stopped_on_opaque"):
            lines.append(
                f"# Stopped on {res.get('stopped_reason', 'opaque_ui_surface')} at step {res.get('stopped_at_step')} "
                f"(skipped {res.get('skipped_steps', 0)} step(s))"
            )
            if res.get("opaque_snapshot"):
                lines.append(f"# Opaque snapshot: {res['opaque_snapshot']}")
        if res.get("snapshots"):
            lines.append(f"# Snapshots ({len(res['snapshots'])}, total {res['elapsed_ms']} ms):")
            for snap_path in res["snapshots"]:
                lines.append(f"  - {snap_path}")
        click.echo("\n".join(lines))
    if not res["ok"]:
        sys.exit(1)


@cli.group()
def daemon() -> None:
    """Manage the local Unix-socket daemon to eliminate per-command startup & u2 connect latency."""


@daemon.command(name="start")
@click.option("--idle-timeout", type=int, default=1800, show_default=True, help="Auto-exit after N idle seconds (0 disables).")
@click.option("--foreground", is_flag=True, help="Run daemon in foreground instead of detaching.")
@click.option("--stream", is_flag=True, default=False, help="Also start a low-overhead background video stream into memory FrameSlot.")
@click.option("--stream-max-size", type=int, default=540, show_default=True, help="Max video dimension in pixels for background stream.")
@click.option("--stream-fps", type=int, default=15, show_default=True, help="Target FPS for background stream.")
@click.option(
    "--policy",
    "policy_path",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="Path to an immutable JSON DaemonPolicy file enforced inside the host daemon.",
)
@pass_state
def daemon_start(
    state: ContextState,
    idle_timeout: int,
    foreground: bool,
    stream: bool,
    stream_max_size: int,
    stream_fps: int,
    policy_path: Optional[str],
) -> None:
    """Start the local background daemon (optionally with `--stream` and `--policy` safety gate)."""
    from .daemon import start_daemon

    stream_serial = state.serial
    if stream and not stream_serial:
        try:
            stream_serial = resolve_serial(None)
        except Exception:
            stream_serial = None

    start_kw: dict[str, Any] = {
        "idle_timeout": idle_timeout,
        "foreground": foreground,
        "stream": stream,
        "stream_serial": stream_serial,
        "stream_max_size": stream_max_size,
        "stream_fps": stream_fps,
    }
    if state.session:
        start_kw["session"] = state.session
    if policy_path is not None:
        start_kw["policy_path"] = policy_path
    res = start_daemon(**start_kw)
    if not res.get("ok", True):
        code = str(res.get("error_code") or "daemon_start_failed")
        detail = str(res.get("message") or res.get("error") or "Failed to start daemon.")
        record_last_cmd_outcome(code, blocked=(code == "daemon_policy_mismatch"))
        _emit(res, state.as_json, f"[ERROR] {code}: {detail}")
        sys.exit(1)
    stream_res = res.get("stream")
    stream_failed = isinstance(stream_res, dict) and not stream_res.get("ok", True)
    if stream_failed:
        res["ok"] = False
        err_detail = stream_res.get("error") or "failed to start stream"
        msg = (
            f"Daemon already running (pid={res.get('pid')}, socket={res['socket']}), "
            f"but stream start failed: {err_detail}"
            if res.get("already_running")
            else f"Daemon started (pid={res.get('pid')}, socket={res['socket']}), but stream start failed: {err_detail}"
        )
        _emit(res, state.as_json, msg)
        sys.exit(1)

    stream_note = f", stream=on({stream_max_size}px@{stream_fps}fps)" if stream else ""
    policy_note = f", policy={res['policy_hash']}" if res.get("policy_active") and res.get("policy_hash") else ""
    msg = (
        f"Daemon already running (pid={res.get('pid')}, socket={res['socket']}{stream_note}{policy_note})"
        if res.get("already_running")
        else f"Daemon started (pid={res.get('pid')}, socket={res['socket']}, idle_timeout={idle_timeout}s{stream_note}{policy_note})"
    )
    _emit(res, state.as_json, msg)


@daemon.command(name="stop")
@pass_state
def daemon_stop(state: ContextState) -> None:
    """Stop the local background daemon (and automatically restore any recorded system IME)."""
    from .daemon import stop_daemon

    res = stop_daemon(session=state.session) if state.session else stop_daemon()
    msg = f"Daemon stopped (socket={res['socket']})" if res["stopped"] else f"Daemon was not running (socket={res['socket']})"
    _emit(res, state.as_json, msg)


@daemon.command(name="status")
@click.option("--check", is_flag=True, default=False, help="Exit with code 1 if the daemon is not running.")
@pass_state
def daemon_status_cmd(state: ContextState, check: bool) -> None:
    """Check whether the local background daemon is running."""
    from .daemon import daemon_status

    res = daemon_status(session=state.session) if state.session else daemon_status()
    if state.as_json:
        _emit(res, True)
    elif res["running"]:
        cached = ", ".join(res.get("cached_devices") or []) or "(none)"
        streams = res.get("streams") or {}
        recordings = res.get("recordings") or {}

        def _fmt_stream(k: str, v: dict[str, Any]) -> str:
            backend = v.get("backend", "?")
            if "control_ready" in v:
                return f"{k}({backend}, control_ready={v['control_ready']})"
            return f"{k}({backend})"

        stream_s = ", ".join(_fmt_stream(k, v) for k, v in streams.items()) or "(none)"
        rec_s = ", ".join(recordings.keys()) or "(none)"
        pol_part = f", policy={res['policy_hash']}" if res.get("policy_active") and res.get("policy_hash") else ""
        click.echo(
            f"Daemon RUNNING (pid={res.get('pid')}, uptime={res.get('uptime_sec')}s, "
            f"requests={res.get('requests_served')}, cached_u2={cached}, "
            f"streams={stream_s}, recordings={rec_s}{pol_part}, socket={res['socket']})"
        )
    else:
        click.echo(f"Daemon STOPPED (socket={res['socket']})")
    if check and not res.get("running"):
        sys.exit(1)


@daemon.group(name="stream")
def daemon_stream() -> None:
    """Control per-device background video streams inside the running daemon."""


@daemon_stream.command(name="start")
@click.option("--max-size", type=int, default=540, show_default=True, help="Max video dimension in pixels.")
@click.option("--fps", type=int, default=15, show_default=True, help="Target stream FPS.")
@pass_state
def daemon_stream_start(state: ContextState, max_size: int, fps: int) -> None:
    """Start a background video stream for the target device inside the running daemon."""
    from .daemon import is_daemon_running, send_daemon_request

    if not (is_daemon_running(session=state.session) if state.session else is_daemon_running()):
        payload = {
            "ok": False,
            "error_code": "daemon_not_running",
            "error": "Daemon is not running. Start it first with `aap daemon start --stream`.",
        }
        _emit(payload, state.as_json, f"Error: {payload['error']}")
        sys.exit(1)
    serial = state.serial or resolve_serial(None)
    req_kw: dict[str, Any] = {"timeout": 15.0}
    if state.session:
        req_kw["session"] = state.session
    res = send_daemon_request({"action": "stream_start", "serial": serial, "max_size": max_size, "fps": fps}, **req_kw)
    if not res.get("ok"):
        _emit(res, state.as_json, f"Error: {res.get('error', 'Failed to start stream')}")
        sys.exit(1)
    _emit(res, state.as_json, f"Stream started for {serial} ({max_size}px @ {fps}fps)")


@daemon_stream.command(name="stop")
@click.option("--all", "stop_all_flag", is_flag=True, help="Stop all active streams.")
@pass_state
def daemon_stream_stop(state: ContextState, stop_all_flag: bool) -> None:
    """Stop the background video stream for the target device (or `--all`)."""
    from .daemon import is_daemon_running, send_daemon_request

    if not (is_daemon_running(session=state.session) if state.session else is_daemon_running()):
        payload = {"ok": True, "stopped": False, "running": False}
        _emit(payload, state.as_json, "Daemon is not running.")
        return
    serial = None if stop_all_flag else (state.serial or None)
    if serial is None and not stop_all_flag:
        try:
            serial = resolve_serial(None)
        except Exception:
            stop_all_flag = True
    req_kw: dict[str, Any] = {"timeout": 10.0}
    if state.session:
        req_kw["session"] = state.session
    res = send_daemon_request({"action": "stream_stop", "serial": serial, "all": stop_all_flag}, **req_kw)
    msg = "Stopped all streams" if res.get("stopped_all") else f"Stream stop ({serial}): stopped={res.get('stopped')}"
    _emit(res, state.as_json, msg)


@daemon_stream.command(name="status")
@pass_state
def daemon_stream_status(state: ContextState) -> None:
    """Show active background video streams inside the running daemon."""
    from .daemon import is_daemon_running, send_daemon_request

    if not (is_daemon_running(session=state.session) if state.session else is_daemon_running()):
        payload = {"ok": True, "running": False, "count": 0, "streams": {}}
        _emit(payload, state.as_json, "Daemon is not running (no active streams).")
        return
    req_kw: dict[str, Any] = {"timeout": 5.0}
    if state.session:
        req_kw["session"] = state.session
    res = send_daemon_request({"action": "stream_status", "serial": state.serial}, **req_kw)
    if state.as_json:
        _emit(res, True)
        return
    if state.serial:
        st = res.get("stream")
        if st:
            ctrl_note = f" control_ready={st['control_ready']}" if "control_ready" in st else ""
            click.echo(
                f"Stream {st['serial']}: running={st['running']} backend={st['backend']}{ctrl_note} "
                f"degraded={st['degraded']} frames={st['frames_received']} {st['max_size']}px@{st['fps']}fps"
            )
        else:
            click.echo(f"No stream active for {state.serial}")
    else:
        streams = res.get("streams") or {}
        if not streams:
            click.echo("No active streams.")
        else:
            for s, st in streams.items():
                ctrl_note = f" control_ready={st['control_ready']}" if "control_ready" in st else ""
                click.echo(
                    f"Stream {s}: running={st['running']} backend={st['backend']}{ctrl_note} "
                    f"degraded={st['degraded']} frames={st['frames_received']} {st['max_size']}px@{st['fps']}fps"
                )


@cli.group()
def record() -> None:
    """Record MP4 screen video (zero-extra-load stream tee or scrcpy fallback) and run 0-Token temporal anomaly analysis."""


def _format_record_stop_text(res: dict[str, Any]) -> str:
    summary_note = ""
    if res.get("analysis"):
        a = res["analysis"]
        summary_note += (
            f" | frames={a['frames_analyzed']} transitions={a['transitions_count']} "
            f"flash={a['flash_count']} black={a['black_frame_count']} white={a['white_frame_count']}"
        )
    if res.get("annotated") and isinstance(res.get("annotation"), dict):
        ann = res["annotation"]
        ann_frames = ann.get("frames_annotated", ann.get("annotated_frames", 0))
        ann_ms = ann.get("elapsed_ms", 0)
        summary_note += f" | annotated_frames={ann_frames} ({ann_ms} ms)"
    return (
        f"Recording stopped [{res['mode']}]: {res['path']} "
        f"({res['bytes']} bytes, {res['duration_ms']} ms{summary_note})"
    )


@record.command(name="start")
@click.option("--out", "-o", "output_path", default=None, help="Output MP4 file path (defaults to temp MP4).")
@click.option("--max-size", type=int, default=540, show_default=True, help="Max video width/dimension in pixels.")
@click.option("--fps", type=int, default=20, show_default=True, help="Recording target FPS.")
@click.option("--analyze/--no-analyze", default=True, show_default=True, help="Run 48x48 temporal anomaly analysis (flash/black/white/transitions).")
@click.option("--annotate/--no-annotate", default=False, show_default=True, help="Burn action overlays & temporal anomaly badges onto MP4 on stop.")
@pass_state
def record_start(
    state: ContextState,
    output_path: Optional[str],
    max_size: int,
    fps: int,
    analyze: bool,
    annotate: bool,
) -> None:
    """Start recording the device screen to MP4."""
    from .stream import get_record_manager

    serial = resolve_serial(state.serial)
    res = get_record_manager().start_recording(
        serial,
        output_path=output_path,
        max_size=max_size,
        fps=fps,
        analyze=analyze,
        annotate=annotate,
    )
    ann_note = " (annotate=on)" if res.get("annotate") else ""
    _emit(res, state.as_json, f"Recording started [{res['mode']}] -> {res['path']}{ann_note}")


@record.command(name="stop")
@click.option("--analyze/--no-analyze", default=None, help="Override whether to run temporal anomaly analysis on stop.")
@click.option("--annotate/--no-annotate", default=None, help="Override whether to burn action/anomaly overlays onto MP4 on stop.")
@pass_state
def record_stop(state: ContextState, analyze: Optional[bool], annotate: Optional[bool]) -> None:
    """Stop active recording, finalize MP4, and optionally return 0-Token temporal anomaly analysis."""
    from .daemon import is_in_daemon_exec, set_deferred_annotation_job
    from .stream import get_record_manager

    serial = resolve_serial(state.serial)
    rec_mgr = get_record_manager()

    if is_in_daemon_exec() and hasattr(rec_mgr, "stop_recording_split"):
        res, annotation_job = rec_mgr.stop_recording_split(serial, analyze=analyze, annotate=annotate)
        if annotation_job is not None:
            set_deferred_annotation_job(
                annotation_job,
                res,
                as_json=state.as_json,
                formatter=_format_record_stop_text,
            )
            return
    elif annotate is not None:
        res = rec_mgr.stop_recording(serial, analyze=analyze, annotate=annotate)
    else:
        res = rec_mgr.stop_recording(serial, analyze=analyze)

    if state.as_json:
        _emit(res, True)
    elif not res.get("ok"):
        click.echo(f"Error: {res.get('error', 'No active recording')}", err=True)
    else:
        click.echo(_format_record_stop_text(res))
    if not res.get("ok"):
        sys.exit(1)


@record.command(name="status")
@pass_state
def record_status(state: ContextState) -> None:
    """Inspect active screen recordings."""
    from .stream import get_record_manager

    res = get_record_manager().status(state.serial)
    if state.as_json:
        _emit(res, True)
        return
    if state.serial:
        sess = res.get("session")
        if sess:
            click.echo(f"Recording ACTIVE [{sess['mode']}] {sess['serial']} -> {sess['path']} ({sess['elapsed_ms']} ms)")
        else:
            click.echo(f"No active recording for {state.serial}")
    else:
        recs = res.get("recordings") or {}
        if not recs:
            click.echo("No active recordings.")
        else:
            for s, sess in recs.items():
                click.echo(f"Recording ACTIVE [{sess['mode']}] {s} -> {sess['path']} ({sess['elapsed_ms']} ms)")


@record.command(name="analyze")
@click.argument("mp4_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--transition-threshold", type=float, default=8.0, show_default=True, help="Adjacent-frame MAD rising-edge threshold.")
@click.option("--flash-return-threshold", type=float, default=2.0, show_default=True, help="Max MAD(i-2, i) to confirm single-frame flash return.")
@click.option("--flash-jump-threshold", type=float, default=12.0, show_default=True, help="Min MAD(i-1, i) to flag single-frame flash jump.")
@pass_state
def record_analyze(
    state: ContextState,
    mp4_path: str,
    transition_threshold: float,
    flash_return_threshold: float,
    flash_jump_threshold: float,
) -> None:
    """Analyze an existing MP4 video offline for transitions, single-frame flashes, black/white frames."""
    from .visual_ops import analyze_video_file

    res = analyze_video_file(
        mp4_path,
        transition_threshold=transition_threshold,
        flash_return_threshold=flash_return_threshold,
        flash_jump_threshold=flash_jump_threshold,
    )
    msg = (
        f"Analyzed {res['frames_analyzed']} frames ({res['duration_ms']} ms, {res['effective_fps']} fps) "
        f"in {res['analyze_elapsed_ms']} ms | transitions={res['transitions_count']} "
        f"flash={res['flash_count']} black={res['black_frame_count']} white={res['white_frame_count']} "
        f"anomalies={res['anomalies_detected']}"
    )
    _emit(res, state.as_json, msg)


def main() -> None:
    try:
        rv = cli(standalone_mode=False)
        if isinstance(rv, int) and not isinstance(rv, bool) and rv != 0:
            sys.exit(rv)
    except click.exceptions.Exit as exc:
        sys.exit(exc.exit_code)
    except click.ClickException as exc:
        exc.show()
        sys.exit(exc.exit_code)
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
