from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

from .device import get_cached_u2, get_cached_window_size, run_adb, set_cached_window_size

NOTIF_RECORD_RE = re.compile(r"NotificationRecord\([^:]+:\s+pkg=([^\s]+).*?flags=([^\s)]+)")
RESUMED_ACTIVITY_RE = re.compile(
    r"(?:topResumedActivity|mResumedActivity)=ActivityRecord\{[^\s]+\s+u\d+\s+([^/\s]+)/([^\s}]+)"
)
FOCUS_WINDOW_RE = re.compile(r"mCurrentFocus=Window\{[^\s]+\s+u\d+\s+([^/\s]+)/([^\s}]+)")
WM_OVERRIDE_RE = re.compile(r"Override size:\s*(\d+)x(\d+)")
WM_PHYSICAL_RE = re.compile(r"Physical size:\s*(\d+)x(\d+)")
ORIENTATION_RE = re.compile(r"(?:orientation=|SurfaceOrientation:\s*|mCurrentRotation=ROTATION_)(\d+)")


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


def get_screen_size(serial: str, d: Optional["u2.Device"] = None) -> tuple[int, int]:
    """Return physical pixel `[width, height]` matching UI tree coordinate units."""
    hot = d or get_cached_u2(serial)
    if hot is not None:
        cached = get_cached_window_size(serial, hot)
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
        set_cached_window_size(serial, (w, h))
        return (w, h)

    # Secondary fallback: DisplayViewport deviceWidth/deviceHeight (also pixels, never dp)
    dv_w = re.search(r"deviceWidth=(\d+)", out)
    dv_h = re.search(r"deviceHeight=(\d+)", out)
    if dv_w and dv_h:
        size = (int(dv_w.group(1)), int(dv_h.group(1)))
        set_cached_window_size(serial, size)
        return size

    return (0, 0)


def get_top_activity(serial: str) -> dict[str, str]:
    res = run_adb(
        ["shell", "dumpsys activity activities | grep -E 'topResumedActivity|mResumedActivity' | head -n 4"],
        serial=serial,
        check=False,
    )
    for line in res.stdout.splitlines():
        m = RESUMED_ACTIVITY_RE.search(line)
        if m:
            pkg, act = m.group(1), m.group(2)
            if act.startswith("."):
                act = pkg + act
            return {"package": pkg, "activity": act}

    win = run_adb(
        ["shell", "dumpsys window displays | grep -E 'mCurrentFocus|mFocusedApp' | head -n 4"],
        serial=serial,
        check=False,
    )
    for line in win.stdout.splitlines():
        m = FOCUS_WINDOW_RE.search(line)
        if m:
            pkg, act = m.group(1), m.group(2)
            if act.startswith("."):
                act = pkg + act
            return {"package": pkg, "activity": act}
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


def inspect_device_state(
    serial: str,
    d: Optional["u2.Device"] = None,
    package: Optional[str] = None,
    include_notifications: bool = True,
    log_lines: int = 15,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    current = get_top_activity(serial)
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

    w, h = get_screen_size(serial, d=d)
    target_pkg = package or current.get("package") or None

    state: dict[str, Any] = {
        "ok": True,
        "serial": serial,
        "model": model,
        "android_version": android_ver,
        "sdk": sdk,
        "wakefulness": wakefulness or "Unknown",
        "screen_size": [w, h],
        "orientation": "landscape" if w > h else "portrait",
        "top_app": current,
        "recent_errors": get_logcat(serial, package=target_pkg, lines=log_lines, level="E"),
    }
    if include_notifications:
        state["notifications"] = get_notifications(serial, package=target_pkg)

    state["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return state
