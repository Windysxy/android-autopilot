from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict
from typing import Any, Optional

import click

from . import __version__
from .actions import (
    dump_ui_tree,
    open_target,
    perform_click,
    perform_swipe,
    perform_type,
    press_key,
    scroll_to_element,
    wait_for_condition,
)
from .device import connect_u2, list_devices, resolve_serial, run_adb
from .inspect import get_logcat, get_notifications, inspect_device_state


def _emit(data: Any, as_json: bool, text_fallback: Optional[str] = None) -> None:
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    elif text_fallback is not None:
        click.echo(text_fallback)
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


class ContextState:
    def __init__(self, serial: Optional[str], as_json: bool, timeout_scale: float = 1.0) -> None:
        self.serial = serial
        self.as_json = as_json
        self.timeout_scale = max(0.5, float(timeout_scale))


pass_state = click.make_pass_decorator(ContextState)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "-v", "--version")
@click.option("-s", "--serial", envvar="ANDROID_SERIAL", default=None, help="Target ADB device serial.")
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
    as_json: bool,
    timeout_scale: float,
    slow: bool,
    no_daemon: bool,
) -> None:
    """Android Autopilot (aap) — Fast, semantic-first Android debugging CLI for AI agents."""
    effective_scale = max(timeout_scale, 2.0) if slow else timeout_scale
    ctx.obj = ContextState(serial=serial, as_json=as_json, timeout_scale=effective_scale)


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
@click.option("--stay-awake/--no-stay-awake", default=True, help="Keep screen awake while connected via USB.")
@pass_state
def prep(state: ContextState, no_animations: bool, stay_awake: bool) -> None:
    """Prepare a test device (disable animations, keep awake, verify uiautomator2 & input permissions)."""
    from .setup_device import prepare_device

    serial, d = connect_u2(state.serial)
    res = prepare_device(serial, d, disable_animations=no_animations, stay_awake=stay_awake)
    _emit(res, state.as_json)
    if not res["ok"]:
        sys.exit(1)


@cli.command()
@click.option("--interactive-only", "-i", is_flag=True, help="Only show clickable/editable/scrollable/checkable elements.")
@click.option("--max", "max_elements", default=150, show_default=True, help="Maximum elements to emit.")
@click.option("--compressed", is_flag=True, help="Use compressed UI hierarchy dump.")
@pass_state
def tree(state: ContextState, interactive_only: bool, max_elements: int, compressed: bool) -> None:
    """Dump pruned semantic UI tree and cache element indices for instant `click --index`."""
    t0 = time.perf_counter()
    serial, d = connect_u2(state.serial)
    elements, warnings = dump_ui_tree(
        serial,
        d,
        interactive_only=interactive_only,
        max_elements=max_elements,
        compressed=compressed,
        timeout_scale=state.timeout_scale,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    if state.as_json:
        _emit(
            {
                "ok": True,
                "serial": serial,
                "count": len(elements),
                "warnings": warnings,
                "elapsed_ms": elapsed_ms,
                "elements": [asdict(e) for e in elements],
            },
            True,
        )
        return

    lines = [f"# {len(elements)} elements ({elapsed_ms} ms) — use `aap click --index N`"]
    for warn in warnings:
        lines.append(f"[WARN] {warn['code']}: {warn['message']} -> {warn['hint']}")
    lines.extend(e.format_line() for e in elements)
    click.echo("\n".join(lines))


@cli.command()
@click.option("--index", "-n", type=int, default=None, help="1-based element index from last `tree` or `snap --som`.")
@click.option("--text", "-t", default=None, help="Match element text.")
@click.option("--id", "resource_id", default=None, help="Match resource-id (short name or full pkg:id/name).")
@click.option("--desc", "-d", default=None, help="Match content-desc.")
@click.option("--xy", default=None, help="Fallback raw pixel coordinates as `x,y`.")
@click.option("--contains", "-c", is_flag=True, help="Use substring match for --text / --desc.")
@click.option("--long", "long_press", is_flag=True, help="Perform a long click.")
@click.option("--wait", "wait_timeout", type=float, default=3.0, show_default=True, help="Max wait seconds for selector.")
@pass_state
def click_cmd(
    state: ContextState,
    index: Optional[int],
    text: Optional[str],
    resource_id: Optional[str],
    desc: Optional[str],
    xy: Optional[str],
    contains: bool,
    long_press: bool,
    wait_timeout: float,
) -> None:
    """Click an element by cached index, resource-id, text, content-desc, or raw x,y."""
    parsed_xy: Optional[tuple[int, int]] = None
    if xy:
        parts = [p.strip() for p in xy.split(",")]
        if len(parts) != 2:
            raise click.BadParameter("Expected format `x,y`, e.g. `500,800`")
        parsed_xy = (int(parts[0]), int(parts[1]))

    if parsed_xy is not None or index is not None:
        serial = resolve_serial(state.serial)
        d = None
    else:
        serial, d = connect_u2(state.serial)
    res = perform_click(
        serial,
        d,
        index=index,
        text=text,
        resource_id=resource_id,
        desc=desc,
        xy=parsed_xy,
        contains=contains,
        long_press=long_press,
        wait_timeout=wait_timeout,
        timeout_scale=state.timeout_scale,
    )
    _emit(res, state.as_json, f"Clicked {res['target']} via {res['method']} ({res['elapsed_ms']} ms)")


cli.add_command(click_cmd, name="click")


@cli.command(name="type")
@click.argument("content")
@click.option("--index", "-n", type=int, default=None, help="Optional cached element index to focus first.")
@click.option("--id", "resource_id", default=None, help="Optional resource-id to focus first.")
@click.option("--text", "-t", default=None, help="Optional text selector to focus first.")
@click.option("--clear", is_flag=True, help="Clear existing text before typing.")
@click.option("--enter", is_flag=True, help="Press Enter after typing.")
@pass_state
def type_cmd(
    state: ContextState,
    content: str,
    index: Optional[int],
    resource_id: Optional[str],
    text: Optional[str],
    clear: bool,
    enter: bool,
) -> None:
    """Type Unicode/Chinese text into the focused or specified input field."""
    serial, d = connect_u2(state.serial)
    res = perform_type(
        serial,
        d,
        content=content,
        index=index,
        resource_id=resource_id,
        text=text,
        clear=clear,
        enter=enter,
        timeout_scale=state.timeout_scale,
    )
    _emit(res, state.as_json, f"Typed {res['typed_len']} chars ({res['elapsed_ms']} ms)")


@cli.command()
@click.argument("direction", type=click.Choice(["up", "down", "left", "right"], case_sensitive=False))
@click.option("--scale", type=float, default=0.65, show_default=True, help="Swipe distance ratio (0.1 - 0.9).")
@pass_state
def swipe(state: ContextState, direction: str, scale: float) -> None:
    """Swipe up, down, left, or right."""
    _, d = connect_u2(state.serial)
    res = perform_swipe(d, direction=direction, scale=scale)
    _emit(res, state.as_json, f"Swiped {res['direction']} ({res['elapsed_ms']} ms)")


@cli.command(name="scroll-to")
@click.option("--text", "-t", default=None, help="Target text to scroll to.")
@click.option("--id", "resource_id", default=None, help="Target resource-id to scroll to.")
@click.option("--desc", "-d", default=None, help="Target content-desc to scroll to.")
@click.option("--exact", is_flag=True, help="Require exact match instead of substring.")
@click.option("--direction", default="up", show_default=True, type=click.Choice(["up", "down", "left", "right"]))
@click.option("--max-swipes", default=8, show_default=True)
@click.option("--click", "click_found", is_flag=True, help="Click immediately once found.")
@pass_state
def scroll_to_cmd(
    state: ContextState,
    text: Optional[str],
    resource_id: Optional[str],
    desc: Optional[str],
    exact: bool,
    direction: str,
    max_swipes: int,
    click_found: bool,
) -> None:
    """Scroll until a target element appears (and optionally click it)."""
    serial, d = connect_u2(state.serial)
    res = scroll_to_element(
        d,
        text=text,
        resource_id=resource_id,
        desc=desc,
        contains=not exact,
        direction=direction,
        max_swipes=max_swipes,
        click_found=click_found,
        serial=serial,
        timeout_scale=state.timeout_scale,
    )
    _emit(res, state.as_json, f"Found after {res['swipes']} swipes ({res['elapsed_ms']} ms)")


@cli.command()
@click.option("--text", "-t", default=None, help="Wait for element text.")
@click.option("--id", "resource_id", default=None, help="Wait for resource-id.")
@click.option("--desc", "-d", default=None, help="Wait for content-desc.")
@click.option("--activity", default=None, help="Wait for top activity substring.")
@click.option("--pkg", "package", default=None, help="Wait for top package substring.")
@click.option("--exact", is_flag=True, help="Require exact match for --text / --desc.")
@click.option("--gone", is_flag=True, help="Wait until the UI element disappears.")
@click.option("--timeout", type=float, default=10.0, show_default=True, help="Max wait seconds.")
@pass_state
def wait(
    state: ContextState,
    text: Optional[str],
    resource_id: Optional[str],
    desc: Optional[str],
    activity: Optional[str],
    package: Optional[str],
    exact: bool,
    gone: bool,
    timeout: float,
) -> None:
    """Poll until a UI element or activity condition is met (replaces blind sleep)."""
    if any(v is not None for v in (text, resource_id, desc)):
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
        activity=activity,
        package=package,
        contains=not exact,
        gone=gone,
        timeout=timeout,
        timeout_scale=state.timeout_scale,
    )
    _emit(res, state.as_json, f"Condition matched in {res['elapsed_ms']} ms")


@cli.command()
@click.argument("key_name")
@pass_state
def key(state: ContextState, key_name: str) -> None:
    """Press a system key (back, home, recent, enter, volume_up, power, ...)."""
    serial = resolve_serial(state.serial)
    res = press_key(serial, None, key_name)
    _emit(res, state.as_json, f"Pressed {res['key']} ({res['elapsed_ms']} ms)")


@cli.command(name="open")
@click.argument("target")
@pass_state
def open_cmd(state: ContextState, target: str) -> None:
    """Open an app package, component (`pkg/.Activity`), or deeplink URL (`scheme://...`)."""
    serial, d = connect_u2(state.serial)
    res = open_target(serial, d, target)
    _emit(res, state.as_json, f"Opened {res['target']} via {res['mode']} ({res['elapsed_ms']} ms)")


@cli.command()
@click.option("--out", "-o", "output_path", default=None, help="Output image file path (defaults to temp JPEG).")
@click.option("--max-width", type=int, default=1080, show_default=True, help="Downscale max width in pixels (0 = native).")
@click.option("--quality", type=int, default=80, show_default=True, help="JPEG quality (1-95).")
@click.option("--som", is_flag=True, help="Overlay Set-of-Mark numbered bounding boxes and print element legend.")
@pass_state
def snap(state: ContextState, output_path: Optional[str], max_width: int, quality: int, som: bool) -> None:
    """Capture a fast downscaled screenshot (optionally with Set-of-Mark #N boxes)."""
    from .vision import capture_snapshot

    serial, d = connect_u2(state.serial)
    res = capture_snapshot(
        serial,
        d,
        output_path=output_path,
        max_width=max_width,
        quality=quality,
        som=som,
    )
    elements = res.pop("elements")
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
            if e.clickable or e.editable or e.checkable or e.long_clickable:
                lines.append(e.format_line())
    click.echo("\n".join(lines))


@cli.command(name="state")
@click.option("--pkg", "package", default=None, help="Filter notifications & error logs by package name.")
@click.option("--no-notifs", is_flag=True, help="Skip notification dump for extra speed.")
@click.option("--log-lines", type=int, default=15, show_default=True)
@pass_state
def state_cmd(state: ContextState, package: Optional[str], no_notifs: bool, log_lines: int) -> None:
    """Inspect structured device state: top activity, screen orientation, notifications, recent errors."""
    serial = resolve_serial(state.serial)
    res = inspect_device_state(
        serial,
        None,
        package=package,
        include_notifications=not no_notifs,
        log_lines=log_lines,
    )
    _emit(res, True)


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
    _emit({"ok": True, "serial": serial, "count": len(records), "notifications": records}, True)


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


@cli.command(name="batch")
@click.argument("script_file", required=False, default=None)
@click.option("-c", "--commands", "commands_text", default=None, help="Inline semicolon/newline-separated commands or JSON array.")
@click.option("-f", "--file", "file_path", default=None, help="Read steps from file path or '-' for stdin (lines or JSON array).")
@click.option("--continue-on-error", is_flag=True, help="Keep running subsequent steps if a step fails.")
@pass_state
def batch_cmd(
    state: ContextState,
    script_file: Optional[str],
    commands_text: Optional[str],
    file_path: Optional[str],
    continue_on_error: bool,
) -> None:
    """Execute multiple aap steps in a single process reusing one uiautomator2 connection."""
    from .batch import parse_batch_steps, run_batch

    resolved_file = file_path or script_file
    if commands_text is None and resolved_file is None:
        if not sys.stdin.isatty():
            resolved_file = "-"
        else:
            raise click.UsageError("Provide steps via `-c \"cmd1; cmd2\"`, `-f file`, or pipe via stdin (`aap batch -`).")

    steps = parse_batch_steps(commands_text=commands_text, file_path=resolved_file)
    res = run_batch(
        cli,
        steps=steps,
        serial=state.serial,
        timeout_scale=state.timeout_scale,
        continue_on_error=continue_on_error,
        step_json=state.as_json,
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
        click.echo("\n".join(lines))
    if not res["ok"]:
        sys.exit(1)


@cli.group()
def daemon() -> None:
    """Manage the local Unix-socket daemon to eliminate per-command startup & u2 connect latency."""


@daemon.command(name="start")
@click.option("--idle-timeout", type=int, default=1800, show_default=True, help="Auto-exit after N idle seconds (0 disables).")
@click.option("--foreground", is_flag=True, help="Run daemon in foreground instead of detaching.")
@pass_state
def daemon_start(state: ContextState, idle_timeout: int, foreground: bool) -> None:
    """Start the local background daemon (subsequent `aap` calls auto-route through it)."""
    from .daemon import start_daemon

    res = start_daemon(idle_timeout=idle_timeout, foreground=foreground)
    msg = (
        f"Daemon already running (pid={res.get('pid')}, socket={res['socket']})"
        if res.get("already_running")
        else f"Daemon started (pid={res.get('pid')}, socket={res['socket']}, idle_timeout={idle_timeout}s)"
    )
    _emit(res, state.as_json, msg)


@daemon.command(name="stop")
@pass_state
def daemon_stop(state: ContextState) -> None:
    """Stop the local background daemon."""
    from .daemon import stop_daemon

    res = stop_daemon()
    msg = f"Daemon stopped (socket={res['socket']})" if res["stopped"] else f"Daemon was not running (socket={res['socket']})"
    _emit(res, state.as_json, msg)


@daemon.command(name="status")
@pass_state
def daemon_status_cmd(state: ContextState) -> None:
    """Check whether the local background daemon is running."""
    from .daemon import daemon_status

    res = daemon_status()
    if state.as_json:
        _emit(res, True)
        return
    if res["running"]:
        cached = ", ".join(res.get("cached_devices") or []) or "(none)"
        click.echo(
            f"Daemon RUNNING (pid={res.get('pid')}, uptime={res.get('uptime_sec')}s, "
            f"requests={res.get('requests_served')}, cached_u2={cached}, socket={res['socket']})"
        )
    else:
        click.echo(f"Daemon STOPPED (socket={res['socket']})")


def main() -> None:
    try:
        cli(standalone_mode=False)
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
