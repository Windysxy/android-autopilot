from __future__ import annotations

import hashlib
import re
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

from .device import run_adb
from .diagnostics import (
    detect_inject_events_error,
    detect_non_exported_error,
    detect_opaque_surface,
)
from .inspect import get_top_activity
from .ui_tree import UiElement, find_cached_element, parse_hierarchy_xml, save_tree_cache


def _clamp_scale(timeout_scale: float) -> float:
    return max(0.5, float(timeout_scale))


def dump_ui_tree(
    serial: str,
    d: u2.Device,
    interactive_only: bool = False,
    max_elements: int = 200,
    compressed: bool = False,
    timeout_scale: float = 1.0,
    retries: int = 1,
) -> tuple[list[UiElement], list[dict[str, str]]]:
    scale = _clamp_scale(timeout_scale)
    last_exc: Optional[Exception] = None
    xml_content = ""
    for attempt in range(retries + 1):
        try:
            xml_content = d.dump_hierarchy(compressed=compressed)
            if xml_content and "<node" in xml_content:
                break
        except Exception as exc:
            last_exc = exc
        if attempt < retries:
            time.sleep(0.3 * scale)
    else:
        if last_exc is not None and not xml_content:
            raise last_exc

    elements = parse_hierarchy_xml(
        xml_content,
        interactive_only=interactive_only,
        include_text=not interactive_only,
        max_elements=max_elements,
    )
    save_tree_cache(serial, elements)
    warnings: list[dict[str, str]] = []
    interactive_count = sum(1 for e in elements if e.clickable or e.editable or e.checkable or e.long_clickable)
    opaque = detect_opaque_surface(xml_content, interactive_count)
    if opaque:
        warnings.append(opaque)
    return elements, warnings


def _build_selector(
    d: u2.Device,
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    contains: bool = False,
) -> Any:
    kwargs: dict[str, Any] = {}
    if text is not None:
        if contains:
            kwargs["textContains"] = text
        else:
            kwargs["text"] = text
    if resource_id is not None:
        if ":id/" in resource_id:
            kwargs["resourceId"] = resource_id
        else:
            kwargs["resourceIdMatches"] = f".*:id/{re.escape(resource_id)}$"
    if desc is not None:
        if contains:
            kwargs["descriptionContains"] = desc
        else:
            kwargs["description"] = desc
    if not kwargs:
        raise ValueError("Provide at least one selector: --index, --text, --id, --desc, or --xy")
    return d(**kwargs)


KEYCODE_MAP = {
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "recent": "KEYCODE_APP_SWITCH",
    "recents": "KEYCODE_APP_SWITCH",
    "enter": "KEYCODE_ENTER",
    "wakeup": "KEYCODE_WAKEUP",
    "sleep": "KEYCODE_SLEEP",
    "power": "KEYCODE_POWER",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "tab": "KEYCODE_TAB",
    "del": "KEYCODE_DEL",
    "delete": "KEYCODE_DEL",
    "escape": "KEYCODE_ESCAPE",
}


def _check_input_result(serial: str, res: Any) -> None:
    if res.returncode == 0 and "INJECT_EVENTS" not in (res.stderr or ""):
        return
    mfg = run_adb(["shell", "getprop", "ro.product.manufacturer"], serial=serial, check=False).stdout.strip()
    diag = detect_inject_events_error(res.stderr or "", manufacturer=mfg)
    if diag:
        raise RuntimeError(f"[{diag['code']}] {diag['message']} Hint: {diag['hint']}")
    raise RuntimeError(f"ADB input command failed (exit {res.returncode}): {(res.stderr or res.stdout or '').strip()}")


def _adb_tap(serial: str, x: int, y: int, long_press: bool = False) -> None:
    if long_press:
        res = run_adb(["shell", "input", "swipe", str(x), str(y), str(x), str(y), "650"], serial=serial, check=False)
    else:
        res = run_adb(["shell", "input", "tap", str(x), str(y)], serial=serial, check=False)
    _check_input_result(serial, res)


def _read_selector_rect(sel: Any) -> Optional[tuple[int, int, int, int]]:
    try:
        info = sel.info
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    b = info.get("bounds")
    if not isinstance(b, dict):
        return None
    return (
        int(b.get("left", 0)),
        int(b.get("top", 0)),
        int(b.get("right", 0)),
        int(b.get("bottom", 0)),
    )


def _rect_center(r: tuple[int, int, int, int]) -> tuple[int, int]:
    return (r[0] + r[2]) // 2, (r[1] + r[3]) // 2


def _wait_bounds_stable(
    sel: Any,
    poll_interval: float = 0.08,
    max_wait: float = 1.5,
    tolerance_px: int = 2,
    min_dim_px: int = 12,
    screen_size: Optional[tuple[int, int]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.perf_counter,
) -> tuple[int, int]:
    """Wait until a selector's full rect (position + size) is non-collapsed,
    within the visible screen viewport, and stabilizes within `tolerance_px`.

    - Rejects degenerate/collapsed slivers (<12px width or height) reported by
      OEM zoom-in animations (e.g. HyperOS 4px pre-zoom frame).
    - Rejects off-screen rects (center outside `[0..sw, 0..sh)`) reported during
      slide-in activity transitions (e.g. `left=3878` on a 3200px-wide display).
    - Fast devices on settled UI exit on the 1st poll (~80ms); laggy or
      animating screens keep polling up to `max_wait`.
    """
    deadline = clock_fn() + max(poll_interval, max_wait)
    last = _read_selector_rect(sel)
    fallback = last

    def _is_usable(r: Optional[tuple[int, int, int, int]]) -> bool:
        if r is None:
            return False
        if (r[2] - r[0]) < min_dim_px or (r[3] - r[1]) < min_dim_px:
            return False
        if screen_size is not None:
            sw, sh = screen_size
            cx, cy = _rect_center(r)
            if sw > 0 and sh > 0 and not (0 <= cx < sw and 0 <= cy < sh):
                return False
        return True

    if not _is_usable(last):
        last = None

    while clock_fn() < deadline:
        sleep_fn(poll_interval)
        curr = _read_selector_rect(sel)
        if curr is not None:
            fallback = curr
        if not _is_usable(curr):
            last = None
            continue
        if last is not None and all(abs(curr[i] - last[i]) <= tolerance_px for i in range(4)):
            return _rect_center(curr)
        last = curr

    if last is not None:
        return _rect_center(last)
    if fallback is not None:
        return _rect_center(fallback)
    return (0, 0)


def _wait_input_focused(
    d: Any,
    sel: Any = None,
    timeout: float = 1.5,
    poll_interval: float = 0.06,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.perf_counter,
) -> bool:
    """Poll until the target (or any editable) field reports `focused=True`.

    Returns True as soon as focus is observed (often <60ms on fast devices) and
    falls back cleanly to False on timeout for custom views that omit focus flags.
    """
    deadline = clock_fn() + max(poll_interval, timeout)
    while True:
        if sel is not None:
            try:
                info = sel.info
                if isinstance(info, dict) and info.get("focused"):
                    return True
            except Exception:
                # Clicking a search-bar trigger often navigates to a new EditText screen;
                # fall through to check global focused widget instead of skipping it.
                pass
        try:
            if d(focused=True).exists:
                return True
        except Exception:
            pass
        if clock_fn() >= deadline:
            return False
        sleep_fn(poll_interval)


def _hierarchy_digest(d: Any) -> Optional[str]:
    try:
        xml = d.dump_hierarchy(compressed=True)
    except Exception:
        return None
    if not xml:
        return None
    return hashlib.sha1(xml.encode("utf-8", errors="ignore")).hexdigest()


def perform_click(
    serial: str,
    d: Optional[u2.Device],
    index: Optional[int] = None,
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    xy: Optional[tuple[int, int]] = None,
    contains: bool = False,
    long_press: bool = False,
    wait_timeout: float = 3.0,
    timeout_scale: float = 1.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    scale = _clamp_scale(timeout_scale)
    effective_wait = wait_timeout * scale

    if xy is not None:
        x, y = xy
        _adb_tap(serial, x, y, long_press=long_press)
        return {
            "ok": True,
            "method": "xy",
            "target": [x, y],
            "long_press": long_press,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    if index is not None:
        elem = find_cached_element(serial, index)
        if elem is None:
            raise RuntimeError(
                f"Element index [{index}] not found in cached tree. Run `aap tree` or `aap snap --som` first."
            )
        cx, cy = elem.center
        _adb_tap(serial, cx, cy, long_press=long_press)
        return {
            "ok": True,
            "method": "index",
            "index": index,
            "label": elem.text or elem.content_desc or elem.short_id(),
            "target": [cx, cy],
            "long_press": long_press,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    if d is None:
        raise RuntimeError("uiautomator2 connection required for semantic selectors")

    sel = _build_selector(d, text=text, resource_id=resource_id, desc=desc, contains=contains)
    if not sel.wait(timeout=effective_wait):
        raise RuntimeError(
            f"Target element not found within {effective_wait:.1f}s "
            f"(text={text!r}, id={resource_id!r}, desc={desc!r}, contains={contains})"
        )

    # Dynamic bounds-stability guard: rejects collapsed zoom slivers and off-screen
    # slide-in rects; exits on 1st poll on settled UI (~80ms), waits up to 1.5s * scale.
    try:
        win_size: Optional[tuple[int, int]] = d.window_size()
    except Exception:
        win_size = None
    cx, cy = _wait_bounds_stable(sel, poll_interval=0.08, max_wait=1.5 * scale, screen_size=win_size)

    if cx > 0 or cy > 0:
        _adb_tap(serial, cx, cy, long_press=long_press)
    elif long_press:
        sel.long_click()
    else:
        sel.click()
    return {
        "ok": True,
        "method": "selector",
        "selector": {"text": text, "id": resource_id, "desc": desc, "contains": contains},
        "target": [cx, cy],
        "long_press": long_press,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def perform_type(
    serial: str,
    d: u2.Device,
    content: str,
    index: Optional[int] = None,
    resource_id: Optional[str] = None,
    text: Optional[str] = None,
    clear: bool = False,
    enter: bool = False,
    wait_timeout: float = 3.0,
    timeout_scale: float = 1.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    scale = _clamp_scale(timeout_scale)
    focus_confirmed: Optional[bool] = None

    if index is not None or resource_id is not None or text is not None:
        perform_click(
            serial,
            d,
            index=index,
            resource_id=resource_id,
            text=text,
            wait_timeout=wait_timeout,
            timeout_scale=scale,
        )
        focus_sel = (
            _build_selector(d, text=text, resource_id=resource_id)
            if (resource_id is not None or text is not None)
            else None
        )
        focus_confirmed = _wait_input_focused(d, sel=focus_sel, timeout=1.5 * scale)

    if clear:
        d.clear_text()
    d.send_keys(content, clear=False)
    if enter:
        d.press("enter")

    return {
        "ok": True,
        "typed_len": len(content),
        "cleared": clear,
        "enter": enter,
        "focus_confirmed": focus_confirmed,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def perform_swipe(
    d: u2.Device,
    direction: str,
    scale: float = 0.65,
    steps: int = 12,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    w, h = d.window_size()
    cx, cy = w // 2, h // 2
    dx = int(w * scale / 2)
    dy = int(h * scale / 2)

    dir_lower = direction.lower()
    if dir_lower == "up":
        x1, y1, x2, y2 = cx, min(h - 40, cy + dy), cx, max(40, cy - dy)
    elif dir_lower == "down":
        x1, y1, x2, y2 = cx, max(40, cy - dy), cx, min(h - 40, cy + dy)
    elif dir_lower == "left":
        x1, y1, x2, y2 = min(w - 40, cx + dx), cy, max(40, cx - dx), cy
    elif dir_lower == "right":
        x1, y1, x2, y2 = max(40, cx - dx), cy, min(w - 40, cx + dx), cy
    else:
        raise ValueError("Direction must be one of: up, down, left, right")

    d.swipe(x1, y1, x2, y2, steps=steps)
    return {
        "ok": True,
        "direction": dir_lower,
        "from": [x1, y1],
        "to": [x2, y2],
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def scroll_to_element(
    d: u2.Device,
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    contains: bool = True,
    direction: str = "up",
    max_swipes: int = 8,
    click_found: bool = False,
    serial: Optional[str] = None,
    timeout_scale: float = 1.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    scale = _clamp_scale(timeout_scale)
    sel = _build_selector(d, text=text, resource_id=resource_id, desc=desc, contains=contains)

    prev_digest: Optional[str] = None
    unchanged_swipes = 0

    for attempt in range(max_swipes + 1):
        if sel.exists:
            if click_found:
                try:
                    win_size: Optional[tuple[int, int]] = d.window_size()
                except Exception:
                    win_size = None
                cx, cy = _wait_bounds_stable(
                    sel, poll_interval=0.08, max_wait=1.5 * scale, screen_size=win_size, sleep_fn=sleep_fn
                )
                if serial and (cx > 0 or cy > 0):
                    _adb_tap(serial, cx, cy)
                else:
                    sel.click()
            return {
                "ok": True,
                "found": True,
                "swipes": attempt,
                "clicked": click_found,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if attempt < max_swipes:
            if prev_digest is None:
                prev_digest = _hierarchy_digest(d)
            perform_swipe(d, direction=direction, scale=0.6)
            # Wait for fling inertia + lazy list rendering to settle
            sleep_fn(0.25 * scale)
            if sel.exists:
                continue
            # On slower devices, poll briefly until hierarchy stops shifting
            curr_digest = _hierarchy_digest(d)
            settle_deadline = time.perf_counter() + 0.9 * scale
            while curr_digest is not None and time.perf_counter() < settle_deadline:
                if sel.exists:
                    break
                sleep_fn(0.12)
                next_digest = _hierarchy_digest(d)
                if next_digest == curr_digest:
                    break
                curr_digest = next_digest

            if curr_digest is not None and prev_digest is not None:
                if curr_digest == prev_digest:
                    unchanged_swipes += 1
                    if unchanged_swipes >= 2:
                        raise RuntimeError(
                            f"Reached end of scrollable area after {attempt + 1} swipes without finding element "
                            f"(text={text!r}, id={resource_id!r}, desc={desc!r})"
                        )
                else:
                    unchanged_swipes = 0
                prev_digest = curr_digest

    raise RuntimeError(
        f"Element not found after {max_swipes} swipes "
        f"(text={text!r}, id={resource_id!r}, desc={desc!r})"
    )


def wait_for_condition(
    serial: str,
    d: Optional[u2.Device],
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    activity: Optional[str] = None,
    package: Optional[str] = None,
    contains: bool = True,
    gone: bool = False,
    timeout: float = 10.0,
    poll_interval: float = 0.15,
    timeout_scale: float = 1.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    scale = _clamp_scale(timeout_scale)
    effective_timeout = timeout * scale
    deadline = t0 + effective_timeout
    has_ui_sel = any(v is not None for v in (text, resource_id, desc))
    if not has_ui_sel and activity is None and package is None:
        raise ValueError("Provide at least one condition: --text, --id, --desc, --activity, or --package")

    sel = _build_selector(d, text=text, resource_id=resource_id, desc=desc, contains=contains) if has_ui_sel else None

    while True:
        matched = True
        current_app: dict[str, Any] = {}
        if activity is not None or package is not None:
            current_app = get_top_activity(serial)
            if package is not None and package not in (current_app.get("package") or ""):
                matched = False
            if activity is not None and activity not in (current_app.get("activity") or ""):
                matched = False
        if sel is not None:
            exists = sel.exists
            if gone and exists:
                matched = False
            if not gone and not exists:
                matched = False

        if matched:
            return {
                "ok": True,
                "matched": True,
                "gone": gone,
                "current_app": current_app or get_top_activity(serial),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if time.perf_counter() >= deadline:
            raise RuntimeError(
                f"Timed out after {effective_timeout:.1f}s waiting for condition "
                f"(text={text!r}, id={resource_id!r}, desc={desc!r}, activity={activity!r}, pkg={package!r}, gone={gone})"
            )
        time.sleep(poll_interval)


def open_target(serial: str, d: u2.Device, target: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    if "://" in target:
        res = run_adb(["shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", target], serial=serial, check=False)
        diag = detect_non_exported_error(res.stderr, res.stdout)
        if diag:
            raise RuntimeError(f"[{diag['code']}] {diag['message']} Hint: {diag['hint']}")
        if res.returncode != 0:
            raise RuntimeError(f"Failed to open deeplink {target}: {(res.stderr or res.stdout).strip()}")
        return {
            "ok": True,
            "mode": "deeplink",
            "target": target,
            "output": res.stdout.strip(),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    if "/" in target:
        res = run_adb(["shell", "am", "start", "-n", target], serial=serial, check=False)
        diag = detect_non_exported_error(res.stderr, res.stdout)
        if diag:
            raise RuntimeError(f"[{diag['code']}] {diag['message']} Hint: {diag['hint']}")
        if res.returncode != 0 or "Error:" in res.stderr or "Exception" in res.stderr:
            raise RuntimeError(f"Failed to start component {target}: {(res.stderr or res.stdout).strip()}")
        return {
            "ok": True,
            "mode": "component",
            "target": target,
            "output": res.stdout.strip(),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    d.app_start(target)
    return {
        "ok": True,
        "mode": "package",
        "target": target,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def press_key(serial: str, d: Optional[u2.Device], key: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    normalized = key.lower()
    keycode = KEYCODE_MAP.get(normalized)
    if keycode:
        res = run_adb(["shell", "input", "keyevent", keycode], serial=serial, check=False)
        _check_input_result(serial, res)
    elif d is not None:
        d.press(normalized)
    else:
        res = run_adb(["shell", "input", "keyevent", key.upper()], serial=serial, check=False)
        _check_input_result(serial, res)
    return {
        "ok": True,
        "key": normalized,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
