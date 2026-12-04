from __future__ import annotations

import re
import time
from typing import Any, Optional

import uiautomator2 as u2

from .device import run_adb
from .diagnostics import (
    detect_inject_events_error,
    detect_non_exported_error,
    detect_opaque_surface,
)
from .inspect import get_top_activity
from .ui_tree import UiElement, find_cached_element, parse_hierarchy_xml, save_tree_cache


def dump_ui_tree(
    serial: str,
    d: u2.Device,
    interactive_only: bool = False,
    max_elements: int = 200,
    compressed: bool = False,
) -> tuple[list[UiElement], list[dict[str, str]]]:
    xml_content = d.dump_hierarchy(compressed=compressed)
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
) -> dict[str, Any]:
    t0 = time.perf_counter()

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
    if not sel.wait(timeout=wait_timeout):
        raise RuntimeError(
            f"Target element not found within {wait_timeout:.1f}s "
            f"(text={text!r}, id={resource_id!r}, desc={desc!r}, contains={contains})"
        )

    # Guard against mid-flight transition animations (e.g., HyperOS zoom/slide):
    # wait briefly until the target bounds settle so taps never land on a shifting view.
    def _read_center() -> tuple[int, int]:
        info = sel.info
        b = info.get("bounds", {})
        return (b.get("left", 0) + b.get("right", 0)) // 2, (b.get("top", 0) + b.get("bottom", 0)) // 2

    cx, cy = _read_center()
    for _ in range(4):
        time.sleep(0.08)
        if not sel.exists:
            break
        nx, ny = _read_center()
        if abs(nx - cx) <= 2 and abs(ny - cy) <= 2:
            cx, cy = nx, ny
            break
        cx, cy = nx, ny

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
) -> dict[str, Any]:
    t0 = time.perf_counter()
    if index is not None or resource_id is not None or text is not None:
        perform_click(
            serial,
            d,
            index=index,
            resource_id=resource_id,
            text=text,
            wait_timeout=wait_timeout,
        )
        time.sleep(0.15)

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
) -> dict[str, Any]:
    t0 = time.perf_counter()
    sel = _build_selector(d, text=text, resource_id=resource_id, desc=desc, contains=contains)

    for attempt in range(max_swipes + 1):
        if sel.exists:
            if click_found:
                sel.click()
            return {
                "ok": True,
                "found": True,
                "swipes": attempt,
                "clicked": click_found,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        if attempt < max_swipes:
            perform_swipe(d, direction=direction, scale=0.6)
            time.sleep(0.25)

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
) -> dict[str, Any]:
    t0 = time.perf_counter()
    deadline = t0 + timeout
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
                f"Timed out after {timeout:.1f}s waiting for condition "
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
