from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

from .device import get_cached_u2, get_cached_window_size, run_adb, set_cached_fg_app, set_cached_window_size

NOTIF_RECORD_RE = re.compile(r"NotificationRecord\([^:]+:\s+pkg=([^\s]+).*?flags=([^\s)]+)")
RESUMED_ACTIVITY_RE = re.compile(
    r"(?:topResumedActivity|mResumedActivity)\s*[:=]\s*ActivityRecord\{[^\s]+\s+u\d+\s+([^/\s]+)/([^\s}]+)"
)
TOP_RESUMED_ACTIVITY_RE = re.compile(
    r"topResumedActivity\s*[:=]\s*ActivityRecord\{[^\s]+\s+u\d+\s+([^/\s]+)/([^\s}]+)"
)
FOCUS_WINDOW_RE = re.compile(r"mCurrentFocus=Window\{[^\s]+\s+u\d+\s+([^/\s]+)/([^\s}]+)")
FOCUSED_APP_RE = re.compile(r"mFocusedApp=ActivityRecord\{[^\s]+\s+u\d+\s+([^/\s]+)/([^\s}]+)")
DISPLAY_ACTIVITY_HEADER_RE = re.compile(r"Display\s+#(\d+)")
DISPLAY_WINDOW_HEADER_RE = re.compile(r"Display:\s*mDisplayId=(\d+)")
WM_OVERRIDE_RE = re.compile(r"Override size:\s*(\d+)x(\d+)")
WM_PHYSICAL_RE = re.compile(r"Physical size:\s*(\d+)x(\d+)")
ORIENTATION_RE = re.compile(r"(?:orientation=|SurfaceOrientation:\s*|mCurrentRotation=ROTATION_)(\d+)")
CUR_SIZE_RE = re.compile(r"\bcur=(\d+)x(\d+)")
INIT_SIZE_RE = re.compile(r"\binit=(\d+)x(\d+)")


def parse_wm_size_output(wm_output: str, rotation: int = 0) -> tuple[int, int]:
    """Parse `wm size` physical/override pixels and orient them according to current rotation.

    Avoids the Android 16/17 One UI pitfall where `dumpsys window displays` `cur=`
    can report logical dp (e.g. 360x780) instead of real physical pixels (1080x2340).
    """
    m = WM_OVERRIDE_RE.search(wm_output or "") or WM_PHYSICAL_RE.search(wm_output or "")
    if not m:
        return (0, 0)
    w, h = int(m.group(1)), int(m.group(2))
    # rotation 1 (90°) or 3 (270°) swaps natural width/height
    if rotation in (1, 3, 90, 270):
        return (h, w)
    return (w, h)


def parse_display_size_output(
    window_displays_out: str,
    display_id: int,
    dumpsys_display_out: str = "",
) -> tuple[int, int]:
    """Extract `[width, height]` strictly for `display_id` from `dumpsys window displays` or `dumpsys display`.

    Never falls back to Display 0's dimensions.
    """
    target_id = int(display_id)

    # 1. `dumpsys window displays` block matching `Display: mDisplayId=<id>`
    if window_displays_out:
        in_target = False
        block_lines: list[str] = []
        for line in window_displays_out.splitlines():
            hm = DISPLAY_WINDOW_HEADER_RE.search(line)
            if hm:
                if in_target:
                    break
                in_target = int(hm.group(1)) == target_id
                if in_target:
                    block_lines.append(line)
                continue
            if in_target:
                block_lines.append(line)

        if block_lines:
            block = "\n".join(block_lines)
            cur_m = CUR_SIZE_RE.search(block)
            if cur_m:
                w, h = int(cur_m.group(1)), int(cur_m.group(2))
                if w > 0 and h > 0:
                    return (w, h)
            init_m = INIT_SIZE_RE.search(block)
            if init_m:
                w, h = int(init_m.group(1)), int(init_m.group(2))
                if w > 0 and h > 0:
                    rot_m = ORIENTATION_RE.search(block)
                    rot = int(rot_m.group(1)) if rot_m else 0
                    if rot in (1, 3, 90, 270):
                        return (h, w)
                    return (w, h)

    # 2. `dumpsys display` `DisplayInfo{..., displayId <id>, ..., real W x H}` or `DisplayViewport`
    combined_disp = dumpsys_display_out or ""
    if combined_disp:
        info_re = re.compile(
            rf"displayId\s+{target_id}\b[^\n}}]*?\breal\s+(\d+)\s*x\s*(\d+)"
        )
        im = info_re.search(combined_disp)
        if im:
            w, h = int(im.group(1)), int(im.group(2))
            if w > 0 and h > 0:
                return (w, h)

        for vp_match in re.finditer(r"DisplayViewport\{([^}]+)\}", combined_disp):
            vp = vp_match.group(1)
            if not re.search(rf"\bdisplayId={target_id}\b", vp):
                continue
            dw = re.search(r"\bdeviceWidth=(\d+)", vp)
            dh = re.search(r"\bdeviceHeight=(\d+)", vp)
            if dw and dh:
                w, h = int(dw.group(1)), int(dh.group(1))
                if w > 0 and h > 0:
                    return (w, h)

    return (0, 0)


def parse_top_activity_output(output: str, display_id: int = 0) -> dict[str, str]:
    """Parse `dumpsys activity activities` or `dumpsys window displays` strictly for `display_id`.

    Android 17+ lists the most recently focused display first (e.g. `Display #11` before `Display #0`),
    so when `Display #N` / `Display: mDisplayId=N` headers are present, only lines inside the matching
    display block are considered. When no display headers appear (e.g. minimal mock fixtures), falls
    back to direct matching for backward compatibility.
    """
    if not output:
        return {"package": "", "activity": ""}

    target_id = int(display_id)
    lines = output.splitlines()
    has_headers = any(
        DISPLAY_ACTIVITY_HEADER_RE.search(ln) or DISPLAY_WINDOW_HEADER_RE.search(ln)
        for ln in lines
    )

    def _format_pair(pkg: str, act: str) -> dict[str, str]:
        if act.startswith("."):
            act = pkg + act
        return {"package": pkg, "activity": act}

    def _pick_from_lines(candidate_lines: list[str]) -> dict[str, str]:
        # Prefer topResumedActivity if present, then mResumedActivity, then window focus/app
        for line in candidate_lines:
            m = TOP_RESUMED_ACTIVITY_RE.search(line)
            if m:
                return _format_pair(m.group(1), m.group(2))
        for line in candidate_lines:
            m = RESUMED_ACTIVITY_RE.search(line)
            if m:
                return _format_pair(m.group(1), m.group(2))
        for line in candidate_lines:
            m = FOCUS_WINDOW_RE.search(line) or FOCUSED_APP_RE.search(line)
            if m:
                return _format_pair(m.group(1), m.group(2))
        return {"package": "", "activity": ""}

    if not has_headers:
        return _pick_from_lines(lines)

    current_display: Optional[int] = None
    target_lines: list[str] = []
    for line in lines:
        hm = DISPLAY_ACTIVITY_HEADER_RE.search(line) or DISPLAY_WINDOW_HEADER_RE.search(line)
        if hm:
            current_display = int(hm.group(1))
            continue
        if current_display == target_id:
            target_lines.append(line)

    return _pick_from_lines(target_lines)


def get_screen_size(
    serial: Optional[str] = None,
    d: Optional["u2.Device"] = None,
    display_id: int = 0,
) -> tuple[int, int]:
    """Return physical pixel `[width, height]` matching UI tree coordinate units for `display_id`."""
    eff_display = int(display_id or 0)
    if eff_display == 0:
        hot = d or (get_cached_u2(serial) if serial else None)
        if hot is not None and serial:
            cached = get_cached_window_size(serial, hot, display_id=0)
            if cached and cached[0] > 0 and cached[1] > 0:
                return cached

        res = run_adb(
            [
                "shell",
                "wm size; dumpsys display | grep -m1 'mViewports='; dumpsys input | grep -m1 'SurfaceOrientation'",
            ],
            serial=serial,
            check=False,
        )
        out = res.stdout or ""
        rot_m = ORIENTATION_RE.search(out)
        rotation = int(rot_m.group(1)) if rot_m else 0
        w, h = parse_wm_size_output(out, rotation=rotation)
        if w > 0 and h > 0:
            if serial:
                set_cached_window_size(serial, (w, h), display_id=0)
            return (w, h)

        # Secondary fallback: DisplayViewport deviceWidth/deviceHeight (also pixels, never dp)
        dv_w = re.search(r"deviceWidth=(\d+)", out)
        dv_h = re.search(r"deviceHeight=(\d+)", out)
        if dv_w and dv_h:
            size = (int(dv_w.group(1)), int(dv_h.group(1)))
            if serial:
                set_cached_window_size(serial, size, display_id=0)
            return size

        return (0, 0)

    # Secondary / virtual display (`display_id != 0`): never fall back to Display 0!
    if serial:
        cached = get_cached_window_size(serial, None, display_id=eff_display)
        if cached and cached[0] > 0 and cached[1] > 0:
            return cached

    win_res = run_adb(["shell", "dumpsys window displays"], serial=serial, check=False)
    size = parse_display_size_output(win_res.stdout or "", eff_display)
    if size[0] > 0 and size[1] > 0:
        if serial:
            set_cached_window_size(serial, size, display_id=eff_display)
        return size

    disp_res = run_adb(["shell", "dumpsys display"], serial=serial, check=False)
    size = parse_display_size_output("", eff_display, dumpsys_display_out=disp_res.stdout or "")
    if size[0] > 0 and size[1] > 0:
        if serial:
            set_cached_window_size(serial, size, display_id=eff_display)
        return size

    return (0, 0)


def get_top_activity(serial: Optional[str] = None, display_id: int = 0) -> dict[str, str]:
    eff_display = int(display_id or 0)
    res = run_adb(
        [
            "shell",
            "dumpsys activity activities | grep -E 'Display #[0-9]+|topResumedActivity|mResumedActivity'",
        ],
        serial=serial,
        check=False,
    )
    parsed = parse_top_activity_output(res.stdout or "", display_id=eff_display)
    if parsed.get("package"):
        if serial:
            set_cached_fg_app(serial, parsed["package"], display_id=eff_display)
        return parsed

    if res.returncode != 0:
        err_low = (res.stderr or "").lower()
        if any(tok in err_low for tok in ("not found", "offline", "cannot connect", "daemon", "operation not permitted")):
            return {"package": "", "activity": ""}

    win = run_adb(
        [
            "shell",
            "dumpsys window displays | grep -E 'Display: mDisplayId=[0-9]+|mCurrentFocus|mFocusedApp'",
        ],
        serial=serial,
        check=False,
    )
    parsed_win = parse_top_activity_output(win.stdout or "", display_id=eff_display)
    if parsed_win.get("package"):
        if serial:
            set_cached_fg_app(serial, parsed_win["package"], display_id=eff_display)
        return parsed_win
    return {"package": "", "activity": ""}


def get_notifications(serial: str, package: Optional[str] = None) -> list[dict[str, Any]]:
    res = run_adb(["shell", "dumpsys", "notification", "--noredact"], serial=serial, check=False)
    lines = res.stdout.splitlines()
    records: list[dict[str, Any]] = []

    i = 0
    while i < len(lines):
        line = lines[i]
        m = NOTIF_RECORD_RE.search(line)
        if not m:
            i += 1
            continue
        pkg = m.group(1)
        flags = m.group(2)
        if package and pkg != package:
            i += 1
            continue

        block_lines: list[str] = []
        j = i + 1
        while j < len(lines) and j < i + 70:
            if "NotificationRecord(" in lines[j]:
                break
            block_lines.append(lines[j])
            j += 1
        block = "\n".join(block_lines)

        def _extract_extra(key: str) -> Optional[str]:
            pat = re.compile(rf"^\s*{re.escape(key)}=String \((.*)\)\s*$", re.MULTILINE)
            em = pat.search(block)
            return em.group(1) if em else None

        records.append(
            {
                "package": pkg,
                "flags": flags,
                "title": _extract_extra("android.title"),
                "text": _extract_extra("android.text"),
                "sub_text": _extract_extra("android.subText"),
                "short_critical_text": _extract_extra("android.shortCriticalText"),
                "promoted_requested": "android.requestPromotedOngoing=Boolean (true)" in block,
            }
        )
        i = j

    return records


def get_logcat(
    serial: str,
    package: Optional[str] = None,
    lines: int = 40,
    level: str = "E",
) -> list[str]:
    if lines <= 0:
        return []
    pid: Optional[str] = None
    if package:
        pid_res = run_adb(["shell", "pidof", package], serial=serial, check=False)
        pids = pid_res.stdout.strip().split()
        if pids:
            pid = pids[0]

    tail_count = max(lines * 8, 200) if (package and not pid) else max(lines, 50)
    cmd = ["logcat", "-d", "-t", str(tail_count), "-v", "time", f"*:{level.upper()}"]
    if pid:
        cmd.extend(["--pid", pid])
    res = run_adb(cmd, serial=serial, check=False)
    out_lines = [ln for ln in res.stdout.splitlines() if ln.strip() and not ln.startswith("---------")]
    if package and not pid:
        out_lines = [ln for ln in out_lines if package in ln]
    return out_lines[-lines:]


def format_top_app(top_app: Optional[dict[str, str]]) -> str:
    if not top_app:
        return ""
    pkg = (top_app.get("package") or "").strip()
    act = (top_app.get("activity") or "").strip()
    if pkg and act:
        if act.startswith(pkg + "."):
            return f"{pkg}/{act[len(pkg):]}"
        return f"{pkg}/{act}"
    return pkg or act


def _compact_str(value: Optional[str], max_len: int) -> str:
    clean = " ".join((value or "").split())
    if len(clean) > max_len:
        return clean[: max_len - 3] + "..."
    return clean


def format_state_summary(
    state: dict[str, Any],
    include_notifications: bool = True,
    requested_log_lines: int = 0,
) -> str:
    model = state.get("model") or state.get("serial") or "unknown"
    ver = state.get("android_version") or "?"
    sdk = state.get("sdk") or "?"
    wake = state.get("wakefulness") or "Unknown"
    size = state.get("screen_size") or [0, 0]
    orient = state.get("orientation") or "unknown"
    elapsed = state.get("elapsed_ms", 0)

    top_str = format_top_app(state.get("top_app")) or "(unknown)"
    lines = [
        f"Device: {model} (Android {ver} API {sdk}, wake={wake}) | {size[0]}x{size[1]} {orient} ({elapsed} ms)",
        f"Top: {top_str}",
    ]

    if include_notifications:
        notif_count = len(state.get("notifications") or [])
        notif_part = f"Notifs: {notif_count}" + (" (`aap notifs`)" if notif_count > 0 else "")
    else:
        notif_part = "Notifs: skipped"

    errors = state.get("recent_errors") or []
    if requested_log_lines > 0:
        err_part = f"Errors: {len(errors)} (limit={requested_log_lines})"
    else:
        err_part = "Errors: skipped (`--log-lines N`)"

    lines.append(f"{notif_part} | {err_part}")
    if requested_log_lines > 0 and errors:
        for err_line in errors:
            lines.append(f"  {err_line}")
    return "\n".join(lines)


def format_notifications_text(records: list[dict[str, Any]], package: Optional[str] = None) -> str:
    if not records:
        return f"No active notifications for {package}." if package else "No active notifications."
    header = f"# {len(records)} active notification(s)" + (f" ({package})" if package else "")
    lines = [header]
    for idx, rec in enumerate(records, start=1):
        head = f"[{idx}] {rec.get('package') or '?'}"
        parts = [head]
        if rec.get("title"):
            parts.append(f'title="{_compact_str(rec["title"], 80)}"')
        if rec.get("text"):
            parts.append(f'text="{_compact_str(rec["text"], 140)}"')
        if rec.get("sub_text"):
            parts.append(f'sub="{_compact_str(rec["sub_text"], 60)}"')
        if rec.get("short_critical_text"):
            parts.append(f'short="{_compact_str(rec["short_critical_text"], 40)}"')
        if rec.get("promoted_requested"):
            parts.append("promoted")
        if rec.get("flags"):
            parts.append(f"flags={rec['flags']}")
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def inspect_device_state(
    serial: str,
    d: Optional["u2.Device"] = None,
    package: Optional[str] = None,
    include_notifications: bool = True,
    log_lines: int = 15,
    display_id: int = 0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    eff_display = int(display_id or 0)
    current = get_top_activity(serial, display_id=eff_display)
    meta_res = run_adb(
        [
            "shell",
            "getprop ro.product.model; getprop ro.build.version.release; getprop ro.build.version.sdk; dumpsys power | grep -m1 'mWakefulness='",
        ],
        serial=serial,
        check=False,
    )
    meta_lines = [ln.strip() for ln in meta_res.stdout.splitlines()]
    model = meta_lines[0] if len(meta_lines) > 0 else ""
    android_ver = meta_lines[1] if len(meta_lines) > 1 else ""
    sdk = meta_lines[2] if len(meta_lines) > 2 else ""
    wakefulness = ""
    for ln in meta_lines[3:]:
        if "mWakefulness=" in ln:
            wakefulness = ln.split("mWakefulness=", 1)[1].strip()

    w, h = get_screen_size(serial, d=d, display_id=eff_display)
    target_pkg = package or current.get("package") or None

    recent_errors = (
        get_logcat(serial, package=target_pkg, lines=log_lines, level="E")
        if log_lines > 0
        else []
    )
    state: dict[str, Any] = {
        "ok": True,
        "serial": serial,
        "display_id": eff_display,
        "model": model,
        "android_version": android_ver,
        "sdk": sdk,
        "wakefulness": wakefulness or "Unknown",
        "screen_size": [w, h],
        "orientation": "landscape" if w > h else "portrait",
        "top_app": current,
        "recent_errors": recent_errors,
    }
    if include_notifications:
        state["notifications"] = get_notifications(serial, package=target_pkg)

    state["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return state
