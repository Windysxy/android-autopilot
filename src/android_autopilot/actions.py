from __future__ import annotations

import hashlib
import math
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

from .device import (
    get_cached_anim_scale,
    get_cached_window_size,
    invalidate_fg_app,
    invalidate_u2,
    record_original_ime,
    restore_original_ime,
    run_adb,
)
from .device_lock import device_write_lock
from .diagnostics import (
    detect_inject_events_error,
    detect_non_exported_error,
    detect_opaque_surface,
    detect_partial_opaque_ui,
)
from .inspect import (
    capture_process_checkpoint,
    collect_crash_evidence,
    get_top_activity,
    load_verify_checkpoint,
    save_verify_checkpoint,
)
from .policy import get_active_policy
from .ui_tree import (
    DEFAULT_DUMP_TIMEOUT,
    HierarchyTimeoutError,
    StateSnapshot,
    UiElement,
    compute_tree_quality,
    dump_hierarchy_bounded,
    extract_visible_node_signatures,
    find_cached_element,
    find_clickable_ancestor_bounds,
    generate_state_id,
    get_default_dump_timeout,
    get_latest_state_snapshot,
    get_state_snapshot,
    parse_hierarchy_with_meta,
    save_tree_cache,
)

_SAFE_ASCII_TEXT_RE = re.compile(r"^[A-Za-z0-9 ._,:@/+-]+$")
_SYSTEM_BAR_PACKAGES = frozenset({"com.android.systemui"})


def _clamp_scale(timeout_scale: float) -> float:
    return max(0.5, float(timeout_scale))


def _get_window_size_compat(
    serial: Optional[str],
    d: Any = None,
    display_id: int = 0,
) -> Optional[tuple[int, int]]:
    if not serial:
        return None
    eff = int(display_id or 0)
    try:
        return get_cached_window_size(serial, d, display_id=eff)
    except TypeError:
        return get_cached_window_size(serial, d)


def _get_top_activity_compat(serial: str, display_id: int = 0) -> dict[str, str]:
    eff = int(display_id or 0)
    try:
        return get_top_activity(serial, display_id=eff)
    except TypeError:
        return get_top_activity(serial)


def _get_latest_stream_frame(serial: Optional[str], *, require_alive: bool = False) -> Optional[Any]:
    if not serial:
        return None
    try:
        from .stream import get_stream_manager

        slot = get_stream_manager().get_slot(serial)
        if slot is None:
            return None
        if require_alive and not slot.stream_alive:
            return None
        return slot.get_latest(allow_stale_if_alive=True)
    except Exception:
        return None


def _normalize_blocked_payload(blk: dict[str, Any], t0: float) -> dict[str, Any]:
    out = dict(blk)
    out["ok"] = False
    out["blocked"] = True
    msg = out.get("message") or out.get("error") or f"Action blocked ({out.get('error_code', 'blocked')})."
    out.setdefault("message", msg)
    out.setdefault("error", msg)
    out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return out


def _emit_blocked_telemetry(
    serial: Optional[str],
    cmd: str,
    blk: dict[str, Any],
    *,
    xy: Optional[tuple[int, int] | list[int]] = None,
    bounds: Optional[list[int]] = None,
    index: Optional[int] = None,
    label: str = "",
    guard_roi: Optional[list[int]] = None,
) -> None:
    err_code = str(blk.get("error_code") or "blocked")
    ev: dict[str, Any] = {
        "cmd": cmd,
        "status": err_code,
        "error_code": err_code,
        "blocked": True,
        "index": index,
        "label": label,
    }
    if xy is not None:
        ev["xy"] = [int(xy[0]), int(xy[1])]
        ev["point"] = [int(xy[0]), int(xy[1])]
    if bounds is not None:
        ev["bounds"] = list(bounds)
    if guard_roi is not None:
        ev["guard_roi"] = list(guard_roi)
    _emit_action_telemetry(serial, ev)


def _save_on_change_snapshot(
    serial: str,
    d: Optional["u2.Device"],
    on_change_out: Optional[str],
    *,
    actual_pkg: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    if not on_change_out:
        return None, None, None
    try:
        from .vision import capture_fresh_frame, save_pil_image

        fresh_img, guard_source, fresh_screen, fresh_frame_id, fresh_fg, _ = capture_fresh_frame(serial, d)
        saved_path, _ = save_pil_image(
            fresh_img,
            on_change_out,
            max_width=540,
            quality=60,
            screen_size=fresh_screen or fresh_img.size,
            fg_app=actual_pkg or fresh_fg,
            frame_id=fresh_frame_id,
            serial=serial,
            session=session,
            display_id=display_id,
        )
        return saved_path, guard_source, fresh_frame_id
    except Exception:
        return None, None, None


def dump_ui_tree_detailed(
    serial: str,
    d: "u2.Device",
    interactive_only: bool = False,
    max_elements: int = 200,
    compressed: bool = False,
    timeout_scale: float = 1.0,
    retries: int = 1,
    include_offscreen: bool = False,
    include_occluded: bool = False,
    settle_ms: int = 0,
    dump_timeout: Optional[float] = None,
    *,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    scale = _clamp_scale(timeout_scale)
    eff_display = int(display_id or 0)
    screen_size = _get_window_size_compat(serial, d, display_id=eff_display)
    if settle_ms > 0:
        try:
            _wait_hierarchy_settled(d, settle_ms=settle_ms, timeout_scale=scale, dump_timeout=dump_timeout)
        except HierarchyTimeoutError:
            invalidate_u2(serial or getattr(d, "serial", None))
            raise

    last_exc: Optional[Exception] = None
    xml_content = ""
    elements: list[UiElement] = []
    meta: dict[str, Any] = {"offscreen_filtered": 0, "occluded_filtered": 0}

    # Up to `retries + 1` attempts for transient RPC drops, plus up to 3 quick
    # settle retries when a freshly transitioning activity is still mostly off-screen
    # (ignoring SystemUI status/nav bar nodes that are always on-screen).
    max_slide_retries = 3
    slide_attempts = 0
    attempt = 0
    mid_transition = False
    app_elements_count = 0

    while True:
        try:
            xml_content = dump_hierarchy_bounded(d, compressed=compressed, timeout=dump_timeout)
        except HierarchyTimeoutError:
            invalidate_u2(serial or getattr(d, "serial", None))
            raise
        except Exception as exc:
            last_exc = exc
            xml_content = ""

        if not xml_content or "<node" not in xml_content:
            if attempt < retries:
                attempt += 1
                time.sleep(0.3 * scale)
                continue
            if last_exc is not None and not xml_content:
                raise last_exc

        elements, meta = parse_hierarchy_with_meta(
            xml_content,
            interactive_only=interactive_only,
            include_text=not interactive_only,
            max_elements=max_elements,
            screen_size=screen_size,
            include_offscreen=include_offscreen,
            include_occluded=include_occluded,
            display_id=eff_display,
        )

        # If page is mid-slide-in (many offscreen nodes & few/no non-SystemUI visible nodes),
        # wait briefly & re-dump so callers don't receive a half-rendered status-bar-only tree.
        offscreen = int(meta.get("offscreen_filtered") or 0)
        app_elements_count = sum(1 for e in elements if e.package not in _SYSTEM_BAR_PACKAGES)
        mid_transition = bool(
            screen_size
            and not include_offscreen
            and offscreen >= 3
            and (app_elements_count <= 2 or offscreen >= max(3, app_elements_count * 2))
        )
        if mid_transition and slide_attempts < max_slide_retries:
            slide_attempts += 1
            time.sleep(0.18 * scale)
            continue
        break

    meta["app_elements_count"] = app_elements_count
    meta["slide_retries"] = slide_attempts
    meta["transition_in_progress"] = mid_transition

    gen_state_id = generate_state_id(xml_text=xml_content, elements=elements)
    pinned_frame = _get_latest_stream_frame(serial, require_alive=False)
    try:
        save_tree_cache(
            serial,
            elements,
            session=session,
            display_id=eff_display,
            xml_text=xml_content,
            screen_size=screen_size,
            pinned_frame=pinned_frame,
            state_id=gen_state_id,
        )
    except TypeError:
        save_tree_cache(serial, elements)

    quality = compute_tree_quality(xml_content, elements, screen_size=screen_size, display_id=eff_display)
    warnings: list[dict[str, str]] = []
    if mid_transition:
        warnings.append(
            {
                "code": "transition_in_progress",
                "message": (
                    f"Screen appears to be mid-transition ({meta.get('offscreen_filtered', 0)} off-screen "
                    f"nodes filtered, only {app_elements_count} non-SystemUI visible element(s))."
                ),
                "hint": "Wait briefly or pass `--settle` to `aap wait` / `aap tree`, then re-run `aap tree`.",
            }
        )
    opaque = detect_opaque_surface(xml_content, int(quality["interactive_count"]))
    if opaque:
        warnings.append(opaque)
    else:
        partial = detect_partial_opaque_ui(quality)
        if partial:
            warnings.append(partial)

    return {
        "state_id": gen_state_id,
        "elements": elements,
        "warnings": warnings,
        "meta": meta,
        "quality": quality,
        "xml_bytes": len(xml_content.encode("utf-8")) if xml_content else 0,
    }


def dump_ui_tree(
    serial: str,
    d: "u2.Device",
    interactive_only: bool = False,
    max_elements: int = 200,
    compressed: bool = False,
    timeout_scale: float = 1.0,
    retries: int = 1,
    include_offscreen: bool = False,
    include_occluded: bool = False,
    dump_timeout: Optional[float] = None,
    *,
    session: Optional[str] = None,
    display_id: int = 0,
) -> tuple[list[UiElement], list[dict[str, str]]]:
    res = dump_ui_tree_detailed(
        serial,
        d,
        interactive_only=interactive_only,
        max_elements=max_elements,
        compressed=compressed,
        timeout_scale=timeout_scale,
        retries=retries,
        include_offscreen=include_offscreen,
        include_occluded=include_occluded,
        dump_timeout=dump_timeout,
        session=session,
        display_id=display_id,
    )
    return res["elements"], res["warnings"]


def _build_selector(
    d: "u2.Device",
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    contains: bool = False,
    clickable: Optional[bool] = None,
    instance: Optional[int] = None,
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
    if clickable is not None:
        kwargs["clickable"] = clickable
    if instance is not None:
        kwargs["instance"] = instance
    if not kwargs:
        raise ValueError("Provide at least one selector: --index, --text, --desc, --label, --id, or --xy")
    return d(**kwargs)


def _candidate_selectors(
    d: "u2.Device",
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    contains: bool = False,
    clickable: Optional[bool] = None,
    instance: Optional[int] = None,
) -> list[Any]:
    if label is not None:
        return [
            _build_selector(d, text=label, resource_id=resource_id, contains=contains, clickable=clickable, instance=instance),
            _build_selector(d, desc=label, resource_id=resource_id, contains=contains, clickable=clickable, instance=instance),
        ]
    return [
        _build_selector(
            d,
            text=text,
            resource_id=resource_id,
            desc=desc,
            contains=contains,
            clickable=clickable,
            instance=instance,
        )
    ]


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


def _adb_swipe(serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 250) -> None:
    res = run_adb(
        ["shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(max(50, int(duration_ms)))],
        serial=serial,
        check=False,
    )
    _check_input_result(serial, res)


def _resolve_phys_screen_size(
    serial: str,
    d: Optional["u2.Device"] = None,
    screen_size: Optional[tuple[int, int]] = None,
) -> tuple[int, int]:
    if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
        return (int(screen_size[0]), int(screen_size[1]))
    cached = get_cached_window_size(serial, d)
    if cached and cached[0] > 0 and cached[1] > 0:
        return cached
    try:
        from .inspect import get_screen_size

        sz = get_screen_size(serial, d=d)
        if sz and sz[0] > 0 and sz[1] > 0:
            return sz
    except Exception:
        pass
    return (0, 0)


def _fast_tap(
    serial: str,
    x: int,
    y: int,
    *,
    long_press: bool = False,
    screen_size: Optional[tuple[int, int]] = None,
    d: Optional["u2.Device"] = None,
) -> tuple[bool, str]:
    """Dispatch tap via persistent `ScrcpyController` when alive (~1-5ms), else `_adb_tap`."""
    try:
        from .stream import get_stream_manager

        ctrl = get_stream_manager().get_controller(serial)
    except Exception:
        ctrl = None

    if ctrl is not None and ctrl.is_alive:
        phys_w, phys_h = _resolve_phys_screen_size(serial, d=d, screen_size=screen_size)
        if phys_w <= 0 or phys_h <= 0:
            phys_w, phys_h = ctrl.video_size
        try:
            ok = (
                ctrl.long_press(x, y, phys_w, phys_h)
                if long_press
                else ctrl.tap(x, y, phys_w, phys_h)
            )
            if ok:
                return (True, "scrcpy_control")
        except Exception:
            pass

    _adb_tap(serial, x, y, long_press=long_press)
    return (True, "adb_input")


def _emit_action_telemetry(serial: Optional[str], event: dict[str, Any]) -> None:
    """Safely record action telemetry onto any active `--annotate` recording session."""
    if not serial:
        return
    try:
        from .stream import get_record_manager

        get_record_manager().record_action_event(serial, event)
    except Exception:
        pass


def _read_selector_info(sel: Any) -> Optional[dict[str, Any]]:
    try:
        # Check `exists` first (~25ms) so missing selectors don't trigger u2's ~1s implicit wait on `.info`
        if hasattr(sel, "exists") and not sel.exists:
            return None
        info = sel.info
    except Exception:
        return None
    return info if isinstance(info, dict) else None


def _info_to_rect(info: Optional[dict[str, Any]]) -> Optional[tuple[int, int, int, int]]:
    if not info:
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


def _read_selector_rect(sel: Any) -> Optional[tuple[int, int, int, int]]:
    return _info_to_rect(_read_selector_info(sel))


def _rect_center(r: tuple[int, int, int, int]) -> tuple[int, int]:
    return (r[0] + r[2]) // 2, (r[1] + r[3]) // 2


def _rect_is_usable(
    r: Optional[tuple[int, int, int, int]],
    min_dim_px: int = 12,
    screen_size: Optional[tuple[int, int]] = None,
) -> bool:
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


def _wait_bounds_stable(
    sel: Any,
    poll_interval: float = 0.08,
    max_wait: float = 1.5,
    tolerance_px: int = 2,
    min_dim_px: int = 12,
    screen_size: Optional[tuple[int, int]] = None,
    initial_rect: Optional[tuple[int, int, int, int]] = None,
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
    last = initial_rect if initial_rect is not None else _read_selector_rect(sel)
    fallback = last

    if not _rect_is_usable(last, min_dim_px=min_dim_px, screen_size=screen_size):
        last = None

    while clock_fn() < deadline:
        sleep_fn(poll_interval)
        curr = _read_selector_rect(sel)
        if curr is not None:
            fallback = curr
        if not _rect_is_usable(curr, min_dim_px=min_dim_px, screen_size=screen_size):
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


def _resolve_semantic_target(
    d: "u2.Device",
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    contains: bool = False,
    prefer_clickable: bool = True,
    clickable_only: bool = False,
    instance: Optional[int] = None,
    wait_timeout: float = 3.0,
    poll_interval: float = 0.10,
    screen_size: Optional[tuple[int, int]] = None,
) -> tuple[Optional[Any], Optional[tuple[int, int, int, int]]]:
    """Resolve the best matching selector (and its initial rect in 1 RPC when visible).

    - Supports `--label` (matches either `text` or `content-desc`).
    - Prefers `clickable=True` matches (or clickable ancestors via XML) so non-clickable
      section headers never steal clicks from identically-named menu items.
    """
    deadline = time.perf_counter() + max(0.0, wait_timeout)

    while True:
        # 1. Explicit instance requested
        if instance is not None:
            sels = _candidate_selectors(
                d,
                text=text,
                resource_id=resource_id,
                desc=desc,
                label=label,
                contains=contains,
                clickable=True if clickable_only else None,
                instance=instance,
            )
            for s in sels:
                rect = _read_selector_rect(s)
                if rect is not None:
                    return s, rect
        else:
            # 2. Clickable-first pass: avoids hitting non-clickable headers with the same text
            if prefer_clickable or clickable_only:
                click_sels = _candidate_selectors(
                    d,
                    text=text,
                    resource_id=resource_id,
                    desc=desc,
                    label=label,
                    contains=contains,
                    clickable=True,
                )
                for s in click_sels:
                    rect = _read_selector_rect(s)
                    if rect is not None:
                        return s, rect

            # 3. General pass (handles clickable containers whose label lives on a non-clickable child)
            base_sels = _candidate_selectors(
                d,
                text=text,
                resource_id=resource_id,
                desc=desc,
                label=label,
                contains=contains,
            )
            for s in base_sels:
                info = _read_selector_info(s)
                if info is None:
                    continue
                rect = _info_to_rect(info)
                if info.get("clickable"):
                    return s, rect
                # Matched node is non-clickable: if clickable preference is on, look for a clickable
                # ancestor (skips non-clickable section headers sitting above clickable list rows!)
                if prefer_clickable or clickable_only:
                    try:
                        xml = dump_hierarchy_bounded(
                            d,
                            compressed=False,
                            timeout=min(get_default_dump_timeout(), 4.0),
                        )
                        anc = find_clickable_ancestor_bounds(
                            xml,
                            text=text,
                            desc=desc,
                            label=label,
                            resource_id=resource_id,
                            contains=contains,
                            screen_w=screen_size[0] if screen_size else None,
                            screen_h=screen_size[1] if screen_size else None,
                        )
                        if anc is not None:
                            return None, (anc[0], anc[1], anc[2], anc[3])
                    except Exception:
                        pass
                    if clickable_only:
                        continue
                if rect is not None:
                    return s, rect

        if time.perf_counter() >= deadline:
            return None, None
        time.sleep(poll_interval)


def _call_bounded(fn: Callable[[], Any], timeout: float) -> tuple[bool, Any]:
    """Run a potentially blocking u2 RPC call on a daemon thread with a strict timeout."""
    result: list[Any] = []
    error: list[BaseException] = []

    def _worker() -> None:
        try:
            result.append(fn())
        except BaseException as exc:  # noqa: BLE001
            error.append(exc)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(max(0.05, float(timeout)))
    if t.is_alive():
        return False, None
    if error:
        raise error[0]
    return True, result[0] if result else None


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
    falls back cleanly to False on timeout (or if u2 RPC stalls) for custom views
    that omit focus flags or live video surfaces.
    """
    if d is None and sel is None:
        return False
    rpc_cap = max(0.05, min(float(timeout), 1.5))
    deadline = clock_fn() + max(poll_interval, timeout)
    while True:
        remaining = max(0.05, min(rpc_cap, deadline - clock_fn()))
        if sel is not None:
            try:
                done, info = _call_bounded(lambda: sel.info, remaining)
                if not done:
                    return False
                if isinstance(info, dict) and info.get("focused"):
                    return True
            except Exception:
                # Clicking a search-bar trigger often navigates to a new EditText screen;
                # fall through to check global focused widget instead of skipping it.
                pass
        if d is not None:
            try:
                done, exists = _call_bounded(lambda: bool(d(focused=True).exists), remaining)
                if not done:
                    return False
                if exists:
                    return True
            except Exception:
                pass
        if clock_fn() >= deadline:
            return False
        sleep_fn(poll_interval)


def _hierarchy_digest(d: Any, dump_timeout: Optional[float] = None) -> Optional[str]:
    try:
        t_bound = dump_timeout if dump_timeout is not None else min(get_default_dump_timeout(), 4.0)
        xml = dump_hierarchy_bounded(d, compressed=True, timeout=t_bound)
    except HierarchyTimeoutError:
        raise
    except Exception:
        return None
    if not xml:
        return None
    return hashlib.sha1(xml.encode("utf-8", errors="ignore")).hexdigest()


def _visible_nodes_signature(
    d: Any,
    dump_timeout: Optional[float] = None,
    screen_size: Optional[tuple[int, int]] = None,
) -> Optional[Any]:
    try:
        t_bound = dump_timeout if dump_timeout is not None else min(get_default_dump_timeout(), 4.0)
        xml = dump_hierarchy_bounded(d, compressed=False, timeout=t_bound)
    except Exception:
        return None
    if not xml:
        return None
    sigs = extract_visible_node_signatures(xml, exclude_system_ui=True, screen_size=screen_size)
    if sigs:
        return sigs
    return hashlib.sha1(xml.encode("utf-8", errors="ignore")).hexdigest()


def _wait_hierarchy_settled(
    d: Any,
    settle_ms: int,
    timeout_scale: float = 1.0,
    max_wait: Optional[float] = None,
    dump_timeout: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.perf_counter,
) -> tuple[bool, float]:
    """Wait until consecutive `_hierarchy_digest` samples stay unchanged for `settle_ms`.

    Handles activity/dialog transition animations without oversleeping on static screens,
    and exits cleanly at `max_wait` if a live animation (e.g. timer/video progress) never stops.
    """
    scale = _clamp_scale(timeout_scale)
    target_quiet = max(0.05, (settle_ms / 1000.0) * scale)
    t0 = clock_fn()
    if d is None:
        sleep_fn(target_quiet)
        return True, round((clock_fn() - t0) * 1000, 1)

    step = min(target_quiet, max(0.08, target_quiet / 2.0))
    cap = max_wait if max_wait is not None else max(target_quiet * 4.0, 1.5 * scale)
    deadline = t0 + cap
    prev_digest = _hierarchy_digest(d, dump_timeout=dump_timeout)
    stable_since = clock_fn()

    while clock_fn() < deadline:
        remaining_quiet = target_quiet - (clock_fn() - stable_since)
        if remaining_quiet <= 1e-6:
            return True, round((clock_fn() - t0) * 1000, 1)
        remaining_cap = deadline - clock_fn()
        if remaining_cap <= 1e-6:
            break
        sleep_fn(min(step, remaining_quiet, remaining_cap))
        curr_digest = _hierarchy_digest(d, dump_timeout=dump_timeout)
        if curr_digest is not None and curr_digest == prev_digest:
            if (clock_fn() - stable_since) >= target_quiet - 1e-6:
                return True, round((clock_fn() - t0) * 1000, 1)
        else:
            prev_digest = curr_digest
            stable_since = clock_fn()

    return False, round((clock_fn() - t0) * 1000, 1)


def _evaluate_click_guard(
    serial: str,
    d: Optional["u2.Device"],
    cx: int,
    cy: int,
    *,
    ref_info: Optional[dict[str, Any]],
    expected_pkg: Optional[str],
    actual_pkg: Optional[str],
    roi_radius: float,
    guard_threshold: float,
    on_change_out: Optional[str],
    t_guard_start: float,
    t_action_start: float,
) -> tuple[bool, dict[str, Any]]:
    """Evaluate click-centered local ROI MAD guard. Returns `(passed, payload)`."""
    if ref_info is None:
        return True, {
            "passed": True,
            "expected_app": expected_pkg,
            "current_app": actual_pkg,
            "expected_pkg": expected_pkg,
            "actual_pkg": actual_pkg,
            "guard_elapsed_ms": round((time.perf_counter() - t_guard_start) * 1000, 1),
        }

    from .vision import capture_fresh_frame, save_pil_image
    from .visual_ops import compute_mad, crop_click_roi, frame_fingerprint

    ref_img = ref_info["img"]
    fresh_img, guard_source, fresh_screen, fresh_frame_id, fresh_fg, _ = capture_fresh_frame(serial, d)

    eff_fresh_screen = fresh_screen or get_cached_window_size(serial, d) or fresh_img.size
    eff_ref_screen = ref_info.get("screen_size") or eff_fresh_screen

    ref_roi, _ = crop_click_roi(ref_img, cx, cy, eff_ref_screen, roi_radius=roi_radius)
    fresh_roi, fresh_box = crop_click_roi(fresh_img, cx, cy, eff_fresh_screen, roi_radius=roi_radius)

    roi_mad = compute_mad(frame_fingerprint(ref_roi), frame_fingerprint(fresh_roi))
    full_mad = compute_mad(frame_fingerprint(ref_img), frame_fingerprint(fresh_img))
    guard_elapsed_ms = round((time.perf_counter() - t_guard_start) * 1000, 1)

    if roi_mad > guard_threshold:
        saved_on_change: Optional[str] = None
        if on_change_out:
            saved_on_change, _ = save_pil_image(
                fresh_img,
                on_change_out,
                max_width=540,
                quality=60,
                screen_size=eff_fresh_screen,
                fg_app=actual_pkg or fresh_fg,
                frame_id=fresh_frame_id,
                serial=serial,
            )
        blocked_payload: dict[str, Any] = {
            "ok": False,
            "blocked": True,
            "error_code": "guard_roi_changed",
            "error": (
                f"Click target ROI changed before tap (roi_mad={roi_mad:.2f} > threshold={guard_threshold:.2f}); "
                "click aborted."
            ),
            "target": [cx, cy],
            "roi_mad": round(roi_mad, 3),
            "full_mad": round(full_mad, 3),
            "guard_threshold": float(guard_threshold),
            "roi_radius": float(roi_radius),
            "roi_box": list(fresh_box),
            "guard_source": guard_source,
            "guard_elapsed_ms": guard_elapsed_ms,
            "on_change_path": saved_on_change,
            "frame_id": fresh_frame_id,
            "elapsed_ms": round((time.perf_counter() - t_action_start) * 1000, 1),
        }
        return False, blocked_payload

    passed_info: dict[str, Any] = {
        "passed": True,
        "roi_mad": round(roi_mad, 3),
        "full_mad": round(full_mad, 3),
        "guard_threshold": float(guard_threshold),
        "roi_radius": float(roi_radius),
        "roi_box": list(fresh_box),
        "guard_source": guard_source,
        "guard_elapsed_ms": guard_elapsed_ms,
        "frame_id": fresh_frame_id,
    }
    if expected_pkg:
        passed_info["expected_app"] = expected_pkg
        passed_info["current_app"] = actual_pkg
        passed_info["expected_pkg"] = expected_pkg
        passed_info["actual_pkg"] = actual_pkg
    return True, passed_info


def _evaluate_state_occ(
    serial: str,
    d: Optional["u2.Device"],
    state_snap: StateSnapshot,
    cx: int,
    cy: int,
    *,
    elem: Optional[UiElement] = None,
    roi_radius: float = 0.08,
    guard_threshold: float = 8.0,
    on_change_out: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
    t_action_start: float,
) -> tuple[bool, int, int, Optional[UiElement], dict[str, Any]]:
    """Dual-tier `--state` OCC pre-check: Tier-A (`d=None`, <=20ms) -> Tier-B lazy `u2`."""
    latest_frame = _get_latest_stream_frame(serial, require_alive=True)
    if state_snap.pinned_frame is not None and latest_frame is not None:
        from .vision import evaluate_state_frame_stability

        eff_scr = (
            state_snap.screen_size
            or _get_window_size_compat(serial, d, display_id=display_id)
            or getattr(latest_frame, "screen_size", None)
            or (latest_frame.width, latest_frame.height)
        )
        stab = evaluate_state_frame_stability(
            state_snap.pinned_frame,
            latest_frame,
            cx,
            cy,
            eff_scr,
            roi_radius=roi_radius,
            roi_mad_threshold=guard_threshold,
        )
        if stab.get("rotated"):
            saved_path, _, _ = _save_on_change_snapshot(
                serial, d, on_change_out, session=session, display_id=display_id
            )
            return (
                False,
                cx,
                cy,
                elem,
                _normalize_blocked_payload(
                    {
                        "error_code": "stale_state_ref",
                        "message": "Screen orientation changed since observed state.",
                        "state_id": state_snap.state_id,
                        "state_check": stab,
                        "target": [cx, cy],
                        "on_change_path": saved_path,
                    },
                    t_action_start,
                ),
            )
        if stab.get("stable"):
            return (
                True,
                cx,
                cy,
                elem,
                {
                    "tier": stab["tier"],
                    "mad": stab.get("mad"),
                    "state_id": state_snap.state_id,
                },
            )

    # Tier-B: lazy u2 structural verification
    top = _get_top_activity_compat(serial, display_id=display_id)
    cur_pkg = (top.get("package") or "").strip()
    if state_snap.fg_pkg and cur_pkg and cur_pkg != state_snap.fg_pkg:
        saved_path, guard_source, fresh_frame_id = _save_on_change_snapshot(
            serial, d, on_change_out, actual_pkg=cur_pkg, session=session, display_id=display_id
        )
        return (
            False,
            cx,
            cy,
            elem,
            _normalize_blocked_payload(
                {
                    "error_code": "guard_fg_app_changed",
                    "message": f"Foreground app changed from {state_snap.fg_pkg!r} to {cur_pkg!r}; click aborted.",
                    "expected_app": state_snap.fg_pkg,
                    "current_app": cur_pkg,
                    "expected_pkg": state_snap.fg_pkg,
                    "actual_pkg": cur_pkg,
                    "state_id": state_snap.state_id,
                    "guard_source": guard_source,
                    "on_change_path": saved_path,
                    "frame_id": fresh_frame_id,
                },
                t_action_start,
            ),
        )

    dev = d
    if dev is None:
        from .device import connect_u2

        _, dev = connect_u2(serial)

    fresh_xml = dump_hierarchy_bounded(
        dev,
        compressed=False,
        timeout=min(get_default_dump_timeout(), 4.0),
    )
    fresh_scr = state_snap.screen_size or _get_window_size_compat(serial, dev, display_id=display_id)
    fresh_elements, _ = parse_hierarchy_with_meta(
        fresh_xml,
        interactive_only=False,
        include_text=True,
        max_elements=250,
        screen_size=fresh_scr,
        include_offscreen=False,
        include_occluded=False,
        display_id=display_id,
    )

    # Check new-window occlusion at (cx, cy)
    expected_pkg = (elem.package if (elem is not None and elem.package) else state_snap.fg_pkg) or ""
    if expected_pkg:
        covering = [
            e
            for e in fresh_elements
            if e.bounds[0] <= cx <= e.bounds[2]
            and e.bounds[1] <= cy <= e.bounds[3]
            and (e.package or "").strip()
        ]
        if covering:
            covering.sort(key=lambda e: max(0, e.bounds[2] - e.bounds[0]) * max(0, e.bounds[3] - e.bounds[1]))
            top_cover = covering[0]
            if top_cover.package != expected_pkg:
                saved_path, _, _ = _save_on_change_snapshot(
                    serial, dev, on_change_out, actual_pkg=top_cover.package, session=session, display_id=display_id
                )
                return (
                    False,
                    cx,
                    cy,
                    elem,
                    _normalize_blocked_payload(
                        {
                            "error_code": "blocked_by_new_window",
                            "message": (
                                f"Target at ({cx},{cy}) is occluded by a new window from "
                                f"'{top_cover.package}' (expected '{expected_pkg}')."
                            ),
                            "state_id": state_snap.state_id,
                            "occluding_package": top_cover.package,
                            "expected_package": expected_pkg,
                            "target": [cx, cy],
                            "on_change_path": saved_path,
                        },
                        t_action_start,
                    ),
                )

    if elem is not None:
        old_cx, old_cy = elem.center
        candidates = [
            e
            for e in fresh_elements
            if e.resource_id == elem.resource_id
            and e.class_name == elem.class_name
            and e.label == elem.label
        ]
        eff_sw, eff_sh = fresh_scr if (fresh_scr and fresh_scr[0] > 0 and fresh_scr[1] > 0) else (1080, 2400)
        tol_px = max(16, round(0.015 * min(eff_sw, eff_sh)))
        if not candidates:
            saved_path, _, _ = _save_on_change_snapshot(
                serial, dev, on_change_out, actual_pkg=cur_pkg or None, session=session, display_id=display_id
            )
            return (
                False,
                cx,
                cy,
                elem,
                _normalize_blocked_payload(
                    {
                        "error_code": "stale_state_ref",
                        "message": f"Element [{elem.index}] no longer present since state '{state_snap.state_id}'.",
                        "state_id": state_snap.state_id,
                        "delta_px": None,
                        "tol_px": tol_px,
                        "target": [old_cx, old_cy],
                        "on_change_path": saved_path,
                    },
                    t_action_start,
                ),
            )
        best = min(candidates, key=lambda e: math.hypot(e.center[0] - old_cx, e.center[1] - old_cy))
        delta = math.hypot(best.center[0] - old_cx, best.center[1] - old_cy)
        if delta > tol_px:
            saved_path, _, _ = _save_on_change_snapshot(
                serial, dev, on_change_out, actual_pkg=cur_pkg or None, session=session, display_id=display_id
            )
            return (
                False,
                cx,
                cy,
                elem,
                _normalize_blocked_payload(
                    {
                        "error_code": "stale_state_ref",
                        "message": (
                            f"Element [{elem.index}] drifted by {delta:.1f}px "
                            f"(tolerance {tol_px}px) since state '{state_snap.state_id}'."
                        ),
                        "state_id": state_snap.state_id,
                        "delta_px": round(delta, 1),
                        "tol_px": tol_px,
                        "target": [old_cx, old_cy],
                        "on_change_path": saved_path,
                    },
                    t_action_start,
                ),
            )
        return (
            True,
            best.center[0],
            best.center[1],
            best,
            {
                "tier": "tier_b_follow",
                "state_id": state_snap.state_id,
                "delta_px": round(delta, 1),
                "tol_px": tol_px,
            },
        )

    return (
        True,
        cx,
        cy,
        elem,
        {
            "tier": "tier_b_structural",
            "state_id": state_snap.state_id,
        },
    )


def _check_xy_label_policy(
    serial: str,
    d: Optional["u2.Device"],
    policy: Any,
    x: int,
    y: int,
    *,
    state_snap: Optional[StateSnapshot] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> Optional[dict[str, Any]]:
    if not policy.block_labels:
        return None
    snap = state_snap or get_latest_state_snapshot(serial, session=session, display_id=display_id)
    xy_elements: Optional[list[UiElement]] = None
    if snap is not None and snap.elements:
        age_s = max(0.0, time.time() - float(snap.timestamp))
        if age_s <= 1.5:
            xy_elements = snap.elements
        elif age_s <= 15.0 and snap.pinned_frame is not None:
            live_frm = _get_latest_stream_frame(serial, require_alive=True)
            if live_frm is not None:
                from .vision import evaluate_state_frame_stability

                eff_s = (
                    snap.screen_size
                    or getattr(live_frm, "screen_size", None)
                    or (live_frm.width, live_frm.height)
                )
                stab = evaluate_state_frame_stability(
                    snap.pinned_frame,
                    live_frm,
                    x,
                    y,
                    eff_s,
                    full_mad_threshold=1.0,
                )
                if stab.get("stable") and stab.get("tier") in ("frame_id", "full_mad"):
                    xy_elements = snap.elements
    if xy_elements is None:
        dev = d
        if dev is None:
            from .device import connect_u2

            _, dev = connect_u2(serial)
        fresh_xml = dump_hierarchy_bounded(
            dev,
            compressed=False,
            timeout=min(get_default_dump_timeout(), 4.0),
        )
        scr_sz = _get_window_size_compat(serial, dev, display_id=display_id)
        xy_elements, _ = parse_hierarchy_with_meta(
            fresh_xml,
            interactive_only=False,
            include_text=True,
            max_elements=250,
            screen_size=scr_sz,
            include_offscreen=False,
            include_occluded=False,
            display_id=display_id,
        )
    return policy.check_xy_elements_blocked(x, y, xy_elements)


def perform_click(
    serial: str,
    d: Optional["u2.Device"],
    index: Optional[int] = None,
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    xy: Optional[tuple[int, int]] = None,
    contains: bool = False,
    long_press: bool = False,
    clickable_only: bool = False,
    instance: Optional[int] = None,
    wait_timeout: float = 3.0,
    timeout_scale: float = 1.0,
    *,
    guard_ref: Optional[str] = None,
    roi_radius: float = 0.08,
    guard_threshold: float = 8.0,
    on_change_out: Optional[str] = None,
    guard_pkg: Optional[str] = None,
    wait_stable: bool = False,
    roi: Optional[tuple[float, float, float, float]] = None,
    max_ms: int = 850,
    mad_threshold: float = 1.5,
    out_path: Optional[str] = None,
    lock_timeout: Optional[float] = None,
    space: str = "screen",
    state_id: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    scale = _clamp_scale(timeout_scale)
    eff_display = int(display_id or 0)
    effective_wait = wait_timeout * scale
    guard_enabled = bool(guard_ref or guard_pkg)
    policy = get_active_policy()

    with device_write_lock(serial, timeout=lock_timeout):
        t_guard = time.perf_counter()
        ref_info: Optional[dict[str, Any]] = None
        expected_pkg: Optional[str] = guard_pkg
        actual_pkg: Optional[str] = None
        coord_space_warning: Optional[str] = None

        # Single-entry coordinate conversion (--space screen|capture) BEFORE guard/OCC/policy/telemetry
        if xy is not None:
            from .vision import resolve_input_coords

            scr_size = _get_window_size_compat(serial, d, display_id=eff_display)
            coord_res = resolve_input_coords(
                xy[0],
                xy[1],
                space=space,
                guard_ref=guard_ref,
                state_id=state_id,
                serial=serial,
                session=session,
                display_id=eff_display,
                screen_size=scr_size,
            )
            if not coord_res.get("ok"):
                blk = _normalize_blocked_payload(coord_res, t0)
                _emit_blocked_telemetry(serial, "click", blk, xy=xy)
                return blk
            xy = (int(coord_res["x"]), int(coord_res["y"]))
            if coord_res.get("warning"):
                coord_space_warning = str(coord_res["warning"])

        # Step 0: --state <state_id> lookup (0.1ms, d=None)
        state_snap: Optional[StateSnapshot] = None
        if state_id:
            state_snap = get_state_snapshot(serial, state_id, session=session, display_id=eff_display)
            if state_snap is None:
                blk = _normalize_blocked_payload(
                    {
                        "error_code": "stale_state_ref",
                        "message": f"State '{state_id}' expired or superseded.",
                        "state_id": state_id,
                    },
                    t0,
                )
                _emit_blocked_telemetry(
                    serial,
                    "click",
                    blk,
                    xy=xy,
                    index=index,
                    label=label or text or desc or resource_id or "",
                )
                return blk

        if guard_ref:
            from .vision import load_guard_reference

            ref_info = load_guard_reference(guard_ref)
            if not expected_pkg and ref_info.get("fg_app"):
                expected_pkg = str(ref_info["fg_app"])

        # Guard Step 1: check foreground package before tapping
        if expected_pkg:
            top = _get_top_activity_compat(serial, display_id=eff_display)
            actual_pkg = (top.get("package") or "").strip()
            if actual_pkg and actual_pkg != expected_pkg:
                saved_on_change: Optional[str] = None
                guard_source: Optional[str] = None
                fresh_frame_id: Optional[str] = None
                try:
                    from .vision import capture_fresh_frame, save_pil_image

                    fresh_img, guard_source, fresh_screen, fresh_frame_id, _, _ = capture_fresh_frame(serial, d)
                    if on_change_out:
                        saved_on_change, _ = save_pil_image(
                            fresh_img,
                            on_change_out,
                            max_width=540,
                            quality=60,
                            screen_size=fresh_screen or fresh_img.size,
                            fg_app=actual_pkg,
                            frame_id=fresh_frame_id,
                            serial=serial,
                            session=session,
                            display_id=eff_display,
                        )
                except Exception:
                    pass
                fg_blocked = {
                    "ok": False,
                    "blocked": True,
                    "error_code": "guard_fg_app_changed",
                    "error": (
                        f"Foreground app changed from {expected_pkg!r} to {actual_pkg!r}; click aborted."
                    ),
                    "expected_app": expected_pkg,
                    "current_app": actual_pkg,
                    "expected_pkg": expected_pkg,
                    "actual_pkg": actual_pkg,
                    "guard_source": guard_source,
                    "guard_elapsed_ms": round((time.perf_counter() - t_guard) * 1000, 1),
                    "on_change_path": saved_on_change,
                    "frame_id": fresh_frame_id,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                }
                _emit_action_telemetry(
                    serial,
                    {
                        "cmd": "click",
                        "status": "guard_fg_app_changed",
                        "error_code": "guard_fg_app_changed",
                        "blocked": True,
                        "xy": list(xy) if xy is not None else None,
                        "point": list(xy) if xy is not None else None,
                        "index": index,
                        "label": label or text or desc or resource_id or "",
                    },
                )
                return fg_blocked

        def _resolve_fg_for_policy(state_check_info: Optional[dict[str, Any]] = None) -> str:
            nonlocal actual_pkg
            if actual_pkg:
                return actual_pkg
            if (
                state_check_info is not None
                and state_check_info.get("tier") in ("frame_id", "full_mad")
                and state_snap is not None
                and state_snap.fg_pkg
            ):
                actual_pkg = state_snap.fg_pkg
                return actual_pkg
            top_now = _get_top_activity_compat(serial, display_id=eff_display)
            actual_pkg = (top_now.get("package") or "").strip()
            return actual_pkg

        def _finalize_result(
            res: dict[str, Any],
            guard_info: Optional[dict[str, Any]],
            state_check_info: Optional[dict[str, Any]] = None,
        ) -> dict[str, Any]:
            invalidate_fg_app(serial)
            if guard_info is not None:
                res["guard"] = guard_info
            if state_check_info is not None:
                res["state_check"] = state_check_info
            if coord_space_warning:
                res["coord_space_warning"] = coord_space_warning
            if wait_stable:
                from .vision import wait_until_stable

                ws = wait_until_stable(
                    serial,
                    d,
                    roi=roi,
                    max_ms=max_ms,
                    mad_threshold=mad_threshold,
                    out_path=out_path,
                )
                res["wait_stable"] = ws
                if ws.get("path"):
                    res["screenshot"] = ws["path"]
            res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return res

        if xy is not None:
            x, y = xy
            state_check_info: Optional[dict[str, Any]] = None
            if state_snap is not None:
                ok_occ, x, y, _, occ_payload = _evaluate_state_occ(
                    serial,
                    d,
                    state_snap,
                    x,
                    y,
                    elem=None,
                    roi_radius=roi_radius,
                    guard_threshold=guard_threshold,
                    on_change_out=on_change_out,
                    session=session,
                    display_id=eff_display,
                    t_action_start=t0,
                )
                if not ok_occ:
                    _emit_blocked_telemetry(serial, "click", occ_payload, xy=(x, y))
                    return occ_payload
                state_check_info = occ_payload

            if policy.is_active():
                if policy.allow_pkgs or policy.readonly_pkgs:
                    cur_pkg = _resolve_fg_for_policy(state_check_info)
                    blk = policy.check_pkg_allowed(cur_pkg, action="click")
                    if blk is not None:
                        blk_out = _normalize_blocked_payload(blk, t0)
                        _emit_blocked_telemetry(serial, "click", blk_out, xy=(x, y))
                        return blk_out
                if policy.block_labels:
                    blk = _check_xy_label_policy(
                        serial,
                        d,
                        policy,
                        x,
                        y,
                        state_snap=state_snap,
                        session=session,
                        display_id=eff_display,
                    )
                    if blk is not None:
                        blk_out = _normalize_blocked_payload(blk, t0)
                        _emit_blocked_telemetry(serial, "click", blk_out, xy=(x, y))
                        return blk_out

            guard_info: Optional[dict[str, Any]] = None
            if guard_enabled:
                passed, g_payload = _evaluate_click_guard(
                    serial,
                    d,
                    x,
                    y,
                    ref_info=ref_info,
                    expected_pkg=expected_pkg,
                    actual_pkg=actual_pkg,
                    roi_radius=roi_radius,
                    guard_threshold=guard_threshold,
                    on_change_out=on_change_out,
                    t_guard_start=t_guard,
                    t_action_start=t0,
                )
                if not passed:
                    _emit_action_telemetry(
                        serial,
                        {
                            "cmd": "click",
                            "status": g_payload.get("error_code", "guard_roi_changed"),
                            "error_code": g_payload.get("error_code", "guard_roi_changed"),
                            "blocked": True,
                            "xy": [x, y],
                            "point": [x, y],
                            "guard_roi": g_payload.get("roi_box"),
                            "index": None,
                            "label": "",
                        },
                    )
                    return g_payload
                guard_info = g_payload
            _, backend = _fast_tap(serial, x, y, long_press=long_press, d=d)
            _emit_action_telemetry(
                serial,
                {
                    "cmd": "click",
                    "status": "ok",
                    "xy": [x, y],
                    "point": [x, y],
                    "guard_roi": guard_info.get("roi_box") if guard_info else None,
                    "index": None,
                    "label": "",
                    "input_backend": backend,
                },
            )
            return _finalize_result(
                {
                    "ok": True,
                    "method": "xy",
                    "input_backend": backend,
                    "target": [x, y],
                    "long_press": long_press,
                },
                guard_info,
                state_check_info,
            )

        if index is not None:
            if state_snap is not None:
                elem = next((e for e in state_snap.elements if e.index == index), None)
                if elem is None:
                    raise RuntimeError(
                        f"Element index [{index}] not found in state '{state_id}'."
                    )
            else:
                elem = find_cached_element(serial, index, session=session, display_id=eff_display)
                if elem is None:
                    raise RuntimeError(
                        f"Element index [{index}] not found in cached tree. Run `aap tree` or `aap snap --som` first."
                    )
            cx, cy = elem.center
            state_check_info = None
            if state_snap is not None:
                ok_occ, cx, cy, new_elem, occ_payload = _evaluate_state_occ(
                    serial,
                    d,
                    state_snap,
                    cx,
                    cy,
                    elem=elem,
                    roi_radius=roi_radius,
                    guard_threshold=guard_threshold,
                    on_change_out=on_change_out,
                    session=session,
                    display_id=eff_display,
                    t_action_start=t0,
                )
                if not ok_occ:
                    _emit_blocked_telemetry(
                        serial,
                        "click",
                        occ_payload,
                        xy=(cx, cy),
                        bounds=list(elem.bounds),
                        index=index,
                        label=elem.display_label(),
                    )
                    return occ_payload
                if new_elem is not None:
                    elem = new_elem
                state_check_info = occ_payload

            if policy.is_active():
                elem_texts = [elem.text, elem.content_desc, elem.label, elem.resource_id]
                if policy.allow_pkgs or policy.readonly_pkgs:
                    cur_pkg = _resolve_fg_for_policy(state_check_info)
                    blk = policy.check_pkg_allowed(cur_pkg, action="click")
                    if blk is not None:
                        blk_out = _normalize_blocked_payload(blk, t0)
                        _emit_blocked_telemetry(
                            serial, "click", blk_out, xy=(cx, cy), bounds=list(elem.bounds), index=index, label=elem.display_label()
                        )
                        return blk_out
                    blk = policy.check_readonly_action(
                        cur_pkg, action="click", resource_id=elem.resource_id, texts=elem_texts
                    )
                    if blk is not None:
                        blk_out = _normalize_blocked_payload(blk, t0)
                        _emit_blocked_telemetry(
                            serial, "click", blk_out, xy=(cx, cy), bounds=list(elem.bounds), index=index, label=elem.display_label()
                        )
                        return blk_out
                if policy.block_labels:
                    blk = policy.check_label_blocked(elem_texts, target_desc=f"index={index}")
                    if blk is None:
                        snap_for_parent = state_snap or get_latest_state_snapshot(
                            serial, session=session, display_id=eff_display
                        )
                        if snap_for_parent is not None and snap_for_parent.elements:
                            blk = policy.check_xy_elements_blocked(cx, cy, snap_for_parent.elements)
                    if blk is not None:
                        blk_out = _normalize_blocked_payload(blk, t0)
                        _emit_blocked_telemetry(
                            serial, "click", blk_out, xy=(cx, cy), bounds=list(elem.bounds), index=index, label=elem.display_label()
                        )
                        return blk_out

            guard_info = None
            if guard_enabled:
                passed, g_payload = _evaluate_click_guard(
                    serial,
                    d,
                    cx,
                    cy,
                    ref_info=ref_info,
                    expected_pkg=expected_pkg,
                    actual_pkg=actual_pkg,
                    roi_radius=roi_radius,
                    guard_threshold=guard_threshold,
                    on_change_out=on_change_out,
                    t_guard_start=t_guard,
                    t_action_start=t0,
                )
                if not passed:
                    _emit_action_telemetry(
                        serial,
                        {
                            "cmd": "click",
                            "status": g_payload.get("error_code", "guard_roi_changed"),
                            "error_code": g_payload.get("error_code", "guard_roi_changed"),
                            "blocked": True,
                            "xy": [cx, cy],
                            "point": [cx, cy],
                            "bounds": list(elem.bounds),
                            "guard_roi": g_payload.get("roi_box"),
                            "index": index,
                            "label": elem.display_label(),
                        },
                    )
                    return g_payload
                guard_info = g_payload
            _, backend = _fast_tap(serial, cx, cy, long_press=long_press, d=d)
            _emit_action_telemetry(
                serial,
                {
                    "cmd": "click",
                    "status": "ok",
                    "xy": [cx, cy],
                    "point": [cx, cy],
                    "bounds": list(elem.bounds),
                    "guard_roi": guard_info.get("roi_box") if guard_info else None,
                    "index": index,
                    "label": elem.display_label(),
                    "input_backend": backend,
                },
            )
            return _finalize_result(
                {
                    "ok": True,
                    "method": "index",
                    "input_backend": backend,
                    "index": index,
                    "label": elem.display_label(),
                    "target": [cx, cy],
                    "long_press": long_press,
                },
                guard_info,
                state_check_info,
            )

        if d is None:
            raise RuntimeError("uiautomator2 connection required for semantic selectors")

        if policy.is_active() and policy.allow_pkgs:
            cur_pkg = _resolve_fg_for_policy()
            blk = policy.check_pkg_allowed(cur_pkg, action="click")
            if blk is not None:
                blk_out = _normalize_blocked_payload(blk, t0)
                _emit_blocked_telemetry(serial, "click", blk_out, label=label or text or desc or resource_id or "")
                return blk_out

        win_size = _get_window_size_compat(serial, d, display_id=eff_display)
        sel, initial_rect = _resolve_semantic_target(
            d,
            text=text,
            resource_id=resource_id,
            desc=desc,
            label=label,
            contains=contains,
            prefer_clickable=True,
            clickable_only=clickable_only,
            instance=instance,
            wait_timeout=effective_wait,
            screen_size=win_size,
        )
        if sel is None and initial_rect is None:
            raise RuntimeError(
                f"Target element not found within {effective_wait:.1f}s "
                f"(text={text!r}, desc={desc!r}, label={label!r}, id={resource_id!r}, "
                f"contains={contains}, clickable={clickable_only}, instance={instance})"
            )

        anim_scale = get_cached_anim_scale(serial)

        if sel is None and initial_rect is not None:
            # Resolved via clickable ancestor bounds directly from XML
            cx, cy = _rect_center(initial_rect)
        elif (
            anim_scale == 0.0
            and scale <= 1.0
            and _rect_is_usable(initial_rect, screen_size=win_size)
        ):
            # Fast path when animations are off (0.0x) and initial rect is already on-screen & non-collapsed
            cx, cy = _rect_center(initial_rect)  # type: ignore[arg-type]
        else:
            poll_iv = 0.04 if anim_scale == 0.0 else 0.08
            cx, cy = _wait_bounds_stable(
                sel,
                poll_interval=poll_iv,
                max_wait=1.5 * scale,
                screen_size=win_size,
                initial_rect=initial_rect,
            )

        target_bounds = list(initial_rect) if initial_rect is not None else None
        target_label = label or text or desc or resource_id or ""

        state_check_info = None
        if state_snap is not None:
            ok_occ, cx, cy, _, occ_payload = _evaluate_state_occ(
                serial,
                d,
                state_snap,
                cx,
                cy,
                elem=None,
                roi_radius=roi_radius,
                guard_threshold=guard_threshold,
                on_change_out=on_change_out,
                session=session,
                display_id=eff_display,
                t_action_start=t0,
            )
            if not ok_occ:
                _emit_blocked_telemetry(
                    serial, "click", occ_payload, xy=(cx, cy), bounds=target_bounds, label=target_label
                )
                return occ_payload
            state_check_info = occ_payload

        if policy.is_active():
            sel_info = _read_selector_info(sel) if sel is not None else None
            sem_texts: list[str | None] = [text, desc, label, resource_id]
            sem_res_id = resource_id
            if isinstance(sel_info, dict):
                sem_texts.extend(
                    [
                        sel_info.get("text"),
                        sel_info.get("contentDescription"),
                        sel_info.get("resourceName"),
                    ]
                )
                if not sem_res_id and sel_info.get("resourceName"):
                    sem_res_id = str(sel_info.get("resourceName"))
            if policy.block_labels:
                blk = policy.check_label_blocked(sem_texts, target_desc=target_label)
                if blk is not None:
                    blk_out = _normalize_blocked_payload(blk, t0)
                    _emit_blocked_telemetry(
                        serial, "click", blk_out, xy=(cx, cy), bounds=target_bounds, label=target_label
                    )
                    return blk_out
            if policy.readonly_pkgs:
                cur_pkg = _resolve_fg_for_policy(state_check_info)
                blk = policy.check_readonly_action(
                    cur_pkg, action="click", resource_id=sem_res_id, texts=sem_texts
                )
                if blk is not None:
                    blk_out = _normalize_blocked_payload(blk, t0)
                    _emit_blocked_telemetry(
                        serial, "click", blk_out, xy=(cx, cy), bounds=target_bounds, label=target_label
                    )
                    return blk_out

        guard_info = None
        if guard_enabled:
            passed, g_payload = _evaluate_click_guard(
                serial,
                d,
                cx,
                cy,
                ref_info=ref_info,
                expected_pkg=expected_pkg,
                actual_pkg=actual_pkg,
                roi_radius=roi_radius,
                guard_threshold=guard_threshold,
                on_change_out=on_change_out,
                t_guard_start=t_guard,
                t_action_start=t0,
            )
            if not passed:
                _emit_action_telemetry(
                    serial,
                    {
                        "cmd": "click",
                        "status": g_payload.get("error_code", "guard_roi_changed"),
                        "error_code": g_payload.get("error_code", "guard_roi_changed"),
                        "blocked": True,
                        "xy": [cx, cy],
                        "point": [cx, cy],
                        "bounds": target_bounds,
                        "guard_roi": g_payload.get("roi_box"),
                        "index": None,
                        "label": target_label,
                    },
                )
                return g_payload
            guard_info = g_payload

        backend = "adb_input"
        if cx > 0 or cy > 0:
            _, backend = _fast_tap(serial, cx, cy, long_press=long_press, screen_size=win_size, d=d)
        elif sel is not None:
            backend = "u2_selector"
            if long_press:
                sel.long_click()
            else:
                sel.click()
        _emit_action_telemetry(
            serial,
            {
                "cmd": "click",
                "status": "ok",
                "xy": [cx, cy],
                "point": [cx, cy],
                "bounds": target_bounds,
                "guard_roi": guard_info.get("roi_box") if guard_info else None,
                "index": None,
                "label": target_label,
                "input_backend": backend,
            },
        )
        return _finalize_result(
            {
                "ok": True,
                "method": "selector" if sel is not None else "clickable_ancestor",
                "input_backend": backend,
                "selector": {
                    "text": text,
                    "desc": desc,
                    "label": label,
                    "id": resource_id,
                    "contains": contains,
                    "clickable": clickable_only,
                    "instance": instance,
                },
                "target": [cx, cy],
                "long_press": long_press,
            },
            guard_info,
            state_check_info,
        )


def perform_type(
    serial: str,
    d: Optional["u2.Device"],
    content: str,
    index: Optional[int] = None,
    resource_id: Optional[str] = None,
    text: Optional[str] = None,
    label: Optional[str] = None,
    xy: Optional[tuple[int, int]] = None,
    clear: bool = False,
    enter: bool = False,
    restore_ime: bool = True,
    use_ime: bool = False,
    wait_timeout: float = 3.0,
    timeout_scale: float = 1.0,
    *,
    lock_timeout: Optional[float] = None,
    space: str = "screen",
    state_id: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    with device_write_lock(serial, timeout=lock_timeout):
        return _perform_type_locked(
            serial,
            d,
            content=content,
            index=index,
            resource_id=resource_id,
            text=text,
            label=label,
            xy=xy,
            clear=clear,
            enter=enter,
            restore_ime=restore_ime,
            use_ime=use_ime,
            wait_timeout=wait_timeout,
            timeout_scale=timeout_scale,
            space=space,
            state_id=state_id,
            session=session,
            display_id=display_id,
        )


def _perform_type_locked(
    serial: str,
    d: Optional["u2.Device"],
    content: str,
    index: Optional[int] = None,
    resource_id: Optional[str] = None,
    text: Optional[str] = None,
    label: Optional[str] = None,
    xy: Optional[tuple[int, int]] = None,
    clear: bool = False,
    enter: bool = False,
    restore_ime: bool = True,
    use_ime: bool = False,
    wait_timeout: float = 3.0,
    timeout_scale: float = 1.0,
    *,
    space: str = "screen",
    state_id: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    scale = _clamp_scale(timeout_scale)
    eff_display = int(display_id or 0)
    focus_confirmed: Optional[bool] = None
    coord_space_warning: Optional[str] = None
    policy = get_active_policy()

    # Single-entry coordinate conversion BEFORE focusing/policy/telemetry (NEVER double-scale!)
    if xy is not None:
        from .vision import resolve_input_coords

        scr_size = _get_window_size_compat(serial, d, display_id=eff_display)
        coord_res = resolve_input_coords(
            xy[0],
            xy[1],
            space=space,
            state_id=state_id,
            serial=serial,
            session=session,
            display_id=eff_display,
            screen_size=scr_size,
        )
        if not coord_res.get("ok"):
            blk = _normalize_blocked_payload(coord_res, t0)
            _emit_blocked_telemetry(serial, "type", blk, xy=xy)
            return blk
        xy = (int(coord_res["x"]), int(coord_res["y"]))
        if coord_res.get("warning"):
            coord_space_warning = str(coord_res["warning"])

    if policy.is_active():
        cur_pkg = (_get_top_activity_compat(serial, display_id=eff_display).get("package") or "").strip()
        blk = policy.check_pkg_allowed(cur_pkg, action="type")
        if blk is not None:
            blk_out = _normalize_blocked_payload(blk, t0)
            _emit_blocked_telemetry(serial, "type", blk_out, xy=xy, index=index, label=label or text or resource_id or "")
            return blk_out

        target_res_id = resource_id
        if not target_res_id and index is not None:
            cached_el = find_cached_element(serial, index, session=session, display_id=eff_display)
            if cached_el is not None:
                target_res_id = cached_el.resource_id
        elif not target_res_id and xy is not None:
            snap_latest = (
                get_state_snapshot(serial, state_id, session=session, display_id=eff_display)
                if state_id
                else get_latest_state_snapshot(serial, session=session, display_id=eff_display)
            )
            if snap_latest is not None and snap_latest.elements:
                hits = [
                    e
                    for e in snap_latest.elements
                    if e.bounds[0] <= xy[0] <= e.bounds[2] and e.bounds[1] <= xy[1] <= e.bounds[3]
                ]
                if hits:
                    hits.sort(key=lambda e: max(0, e.bounds[2] - e.bounds[0]) * max(0, e.bounds[3] - e.bounds[1]))
                    target_res_id = hits[0].resource_id

        blk = policy.check_readonly_action(
            cur_pkg,
            action="type",
            enter=enter,
            resource_id=target_res_id,
            texts=[label, text, resource_id],
        )
        if blk is not None:
            blk_out = _normalize_blocked_payload(blk, t0)
            _emit_blocked_telemetry(serial, "type", blk_out, xy=xy, index=index, label=label or text or resource_id or "")
            return blk_out

    click_scope_kw: dict[str, Any] = {}
    if state_id is not None:
        click_scope_kw["state_id"] = state_id
    if session is not None:
        click_scope_kw["session"] = session
    if eff_display != 0:
        click_scope_kw["display_id"] = eff_display

    if xy is not None:
        click_res = perform_click(
            serial,
            d,
            xy=xy,
            space="screen",
            wait_timeout=wait_timeout,
            timeout_scale=scale,
            **click_scope_kw,
        )
        if isinstance(click_res, dict) and (click_res.get("blocked") or not click_res.get("ok")):
            return click_res
        if d is not None:
            focus_confirmed = _wait_input_focused(d, sel=None, timeout=1.5 * scale)
        else:
            time.sleep(0.25 * scale)
            focus_confirmed = False
    elif index is not None or resource_id is not None or text is not None or label is not None:
        click_res = perform_click(
            serial,
            d,
            index=index,
            resource_id=resource_id,
            text=text,
            label=label,
            wait_timeout=wait_timeout,
            timeout_scale=scale,
            **click_scope_kw,
        )
        if isinstance(click_res, dict) and (click_res.get("blocked") or not click_res.get("ok")):
            return click_res
        focus_sel = (
            _build_selector(d, text=text or label, resource_id=resource_id)
            if (d is not None and (resource_id is not None or text is not None or label is not None))
            else None
        )
        focus_confirmed = _wait_input_focused(d, sel=focus_sel, timeout=1.5 * scale)
    elif state_id is not None:
        if get_state_snapshot(serial, state_id, session=session, display_id=eff_display) is None:
            blk = _normalize_blocked_payload(
                {
                    "error_code": "stale_state_ref",
                    "message": f"State '{state_id}' expired or superseded.",
                    "state_id": state_id,
                },
                t0,
            )
            _emit_blocked_telemetry(serial, "type", blk)
            return blk

    ime_restored: Optional[str] = None
    used_ascii_fast_path = False
    used_a11y_set_text = False
    used_scrcpy_clipboard = False
    type_method = "adb_keyboard"
    clip_ack_ms: Optional[float] = None

    try:
        from .stream import get_stream_manager

        ctrl = get_stream_manager().get_controller(serial)
    except Exception:
        ctrl = None

    if not use_ime and not clear and content and _SAFE_ASCII_TEXT_RE.match(content):
        # Tier 1: pure safe ASCII — prefer ScrcpyController.inject_text (~2ms), else `adb shell input text`
        if ctrl is not None and ctrl.is_alive:
            try:
                if ctrl.inject_text(content):
                    used_ascii_fast_path = True
                    type_method = "scrcpy_inject_text"
            except Exception:
                pass
        if not used_ascii_fast_path:
            escaped = content.replace(" ", "%s")
            res = run_adb(["shell", "input", "text", escaped], serial=serial, check=False)
            if res.returncode == 0 and "INJECT_EVENTS" not in (res.stderr or ""):
                used_ascii_fast_path = True
                type_method = "adb_input_text"

    if not used_ascii_fast_path and not use_ime and d is not None:
        # Tier 2: native Accessibility ACTION_SET_TEXT (supports Chinese/Unicode,
        # never installs AdbKeyboard.apk, and never switches the user's system IME!)
        explicitly_targeted = any(v is not None for v in (index, resource_id, text, label))
        target_sel = (
            _build_selector(d, text=text or label, resource_id=resource_id)
            if (resource_id is not None or text is not None or label is not None)
            else None
        )
        candidates: list[Any] = [
            target_sel,
            d(focused=True, classNameMatches=".*EditText.*"),
            d(focused=True),
        ]
        # Only fall back to an unfocused EditText when it is unambiguous (single EditText on screen)
        # or when the caller explicitly clicked a semantic/index target field right above — never guess
        # field #0 on multi-input forms (especially when focusing via raw `--xy` on a custom view)!
        any_edit = d(classNameMatches=".*EditText.*")
        try:
            edit_count = getattr(any_edit, "count", None)
            if xy is not None and not explicitly_targeted:
                if edit_count == 1:
                    candidates.append(any_edit)
            elif explicitly_targeted or edit_count == 1 or (edit_count is None and getattr(any_edit, "exists", False)):
                candidates.append(any_edit)
        except Exception:
            pass

        for cand in candidates:
            if cand is None:
                continue
            try:
                if hasattr(cand, "exists") and not cand.exists:
                    continue
                if clear:
                    cand.set_text("")
                cand.set_text(content)
                info = _read_selector_info(cand)
                if info is not None:
                    actual_text = info.get("text") or ""
                    is_password = bool(info.get("password"))
                    if content in actual_text or (is_password and len(actual_text) >= len(content)):
                        used_a11y_set_text = True
                        type_method = "a11y_set_text"
                        break
            except Exception:
                continue

    if not used_ascii_fast_path and not used_a11y_set_text and not use_ime:
        # Tier 3: ScrcpyController clipboard paste (works for Compose / WebView / coordinate --xy Unicode without IME switch!)
        if ctrl is not None and ctrl.is_alive:
            backup: Optional[str] = ctrl.last_device_clipboard
            if backup is None and d is not None:
                try:
                    raw_clip = d.clipboard
                    if isinstance(raw_clip, str):
                        backup = raw_clip
                except Exception:
                    backup = None
            try:
                clip_res = ctrl.set_clipboard_paste(
                    content,
                    clear=clear,
                    restore_delay_s=0.30,
                    backup_clipboard=backup,
                )
                if isinstance(clip_res, dict) and clip_res.get("ok") is True:
                    used_scrcpy_clipboard = True
                    type_method = "scrcpy_clipboard_paste"
                    clip_ack_ms = clip_res.get("ack_ms")
            except Exception:
                pass

    if not used_ascii_fast_path and not used_a11y_set_text and not used_scrcpy_clipboard:
        # Tier 4: AdbKeyboard fallback
        if d is None:
            raise RuntimeError(
                "uiautomator2 connection required for non-ASCII / clear / IME typing when ADB ASCII fast path is unavailable."
            )
        type_method = "adb_keyboard"
        record_original_ime(serial)
        try:
            if clear:
                d.clear_text()
            d.send_keys(content, clear=False)
        except Exception as exc:
            if "INSTALL_FAILED_USER_RESTRICTED" in str(exc):
                raise RuntimeError(
                    "[adb_keyboard_install_blocked] Device blocked silent AdbKeyboard.apk installation for Unicode input. "
                    "Hint: Target the input field explicitly (`aap type \"...\" --id <edit_id>`) to use native Accessibility set_text, "
                    "or enable 'Install via USB' in Developer options."
                ) from exc
            raise
        finally:
            if restore_ime:
                ime_restored = restore_original_ime(serial)

    if enter:
        run_adb(["shell", "input", "keyevent", "KEYCODE_ENTER"], serial=serial, check=False)

    _emit_action_telemetry(
        serial,
        {
            "cmd": "type",
            "status": "ok",
            "xy": list(xy) if xy is not None else None,
            "point": list(xy) if xy is not None else None,
            "index": index,
            "label": label or text or resource_id or "",
            "method": type_method,
        },
    )

    result_payload: dict[str, Any] = {
        "ok": True,
        "method": type_method,
        "typed_len": len(content),
        "cleared": clear,
        "enter": enter,
        "focus_confirmed": focus_confirmed,
        "ascii_fast_path": used_ascii_fast_path,
        "a11y_set_text": used_a11y_set_text,
        "scrcpy_clipboard_paste": used_scrcpy_clipboard,
        "ime_restored": ime_restored,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
    if clip_ack_ms is not None:
        result_payload["ack_ms"] = clip_ack_ms
    if coord_space_warning:
        result_payload["coord_space_warning"] = coord_space_warning
    return result_payload


def _resolve_container_bounds(
    serial: Optional[str],
    d: Optional["u2.Device"],
    index: Optional[int] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    *,
    state_snap: Optional[StateSnapshot] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> Optional[tuple[int, int, int, int]]:
    if index is not None:
        if not serial:
            raise RuntimeError("Device serial required to resolve --index bounds")
        if state_snap is not None:
            elem = next((e for e in state_snap.elements if e.index == index), None)
        else:
            elem = find_cached_element(serial, index, session=session, display_id=display_id)
        if elem is None:
            raise RuntimeError(f"Element index [{index}] not found in cached tree. Run `aap tree` first.")
        b = elem.bounds
        return (b[0], b[1], b[2], b[3])

    if resource_id is not None or desc is not None or label is not None:
        if d is None:
            raise RuntimeError("uiautomator2 connection required to locate target swipe container")
        _, rect = _resolve_semantic_target(
            d,
            resource_id=resource_id,
            desc=desc,
            label=label,
            prefer_clickable=False,
            wait_timeout=3.0,
        )
        if rect is None:
            raise RuntimeError(f"Swipe target element not found (id={resource_id!r}, desc={desc!r}, label={label!r})")
        return rect
    return None


def perform_swipe(
    d: Optional["u2.Device"],
    direction: Optional[str] = None,
    scale: float = 0.65,
    steps: int = 12,
    serial: Optional[str] = None,
    index: Optional[int] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    from_xy: Optional[tuple[int, int]] = None,
    to_xy: Optional[tuple[int, int]] = None,
    duration_ms: Optional[int] = None,
    *,
    wait_stable: bool = False,
    roi: Optional[tuple[float, float, float, float]] = None,
    max_ms: int = 850,
    mad_threshold: float = 1.5,
    out_path: Optional[str] = None,
    lock_timeout: Optional[float] = None,
    space: str = "screen",
    state_id: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    with device_write_lock(serial, timeout=lock_timeout):
        return _perform_swipe_locked(
            d,
            direction=direction,
            scale=scale,
            steps=steps,
            serial=serial,
            index=index,
            resource_id=resource_id,
            desc=desc,
            label=label,
            from_xy=from_xy,
            to_xy=to_xy,
            duration_ms=duration_ms,
            wait_stable=wait_stable,
            roi=roi,
            max_ms=max_ms,
            mad_threshold=mad_threshold,
            out_path=out_path,
            space=space,
            state_id=state_id,
            session=session,
            display_id=display_id,
        )


def _perform_swipe_locked(
    d: Optional["u2.Device"],
    direction: Optional[str] = None,
    scale: float = 0.65,
    steps: int = 12,
    serial: Optional[str] = None,
    index: Optional[int] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    from_xy: Optional[tuple[int, int]] = None,
    to_xy: Optional[tuple[int, int]] = None,
    duration_ms: Optional[int] = None,
    *,
    wait_stable: bool = False,
    roi: Optional[tuple[float, float, float, float]] = None,
    max_ms: int = 850,
    mad_threshold: float = 1.5,
    out_path: Optional[str] = None,
    space: str = "screen",
    state_id: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    eff_display = int(display_id or 0)
    coord_space_warning: Optional[str] = None
    policy = get_active_policy()

    state_snap: Optional[StateSnapshot] = None
    if state_id and serial:
        state_snap = get_state_snapshot(serial, state_id, session=session, display_id=eff_display)
        if state_snap is None:
            blk = _normalize_blocked_payload(
                {
                    "error_code": "stale_state_ref",
                    "message": f"State '{state_id}' expired or superseded.",
                    "state_id": state_id,
                },
                t0,
            )
            _emit_blocked_telemetry(serial, "swipe", blk)
            return blk

    if policy.is_active() and serial and policy.allow_pkgs:
        cur_pkg = (_get_top_activity_compat(serial, display_id=eff_display).get("package") or "").strip()
        blk = policy.check_pkg_allowed(cur_pkg, action="swipe")
        if blk is not None:
            blk_out = _normalize_blocked_payload(blk, t0)
            _emit_blocked_telemetry(serial, "swipe", blk_out)
            return blk_out

    container: Optional[tuple[int, int, int, int]] = None
    if from_xy is not None or to_xy is not None:
        if from_xy is None or to_xy is None:
            raise ValueError("Provide both --from x1,y1 and --to x2,y2 for custom coordinate swipe.")
        from .vision import resolve_input_coords

        scr_size = _get_window_size_compat(serial, d, display_id=eff_display) if serial else None
        r_from = resolve_input_coords(
            from_xy[0],
            from_xy[1],
            space=space,
            state_id=state_id,
            serial=serial,
            session=session,
            display_id=eff_display,
            screen_size=scr_size,
        )
        if not r_from.get("ok"):
            blk = _normalize_blocked_payload(r_from, t0)
            _emit_blocked_telemetry(serial, "swipe", blk, xy=from_xy)
            return blk
        r_to = resolve_input_coords(
            to_xy[0],
            to_xy[1],
            space=space,
            state_id=state_id,
            serial=serial,
            session=session,
            display_id=eff_display,
            screen_size=scr_size,
        )
        if not r_to.get("ok"):
            blk = _normalize_blocked_payload(r_to, t0)
            _emit_blocked_telemetry(serial, "swipe", blk, xy=to_xy)
            return blk
        x1, y1 = int(r_from["x"]), int(r_from["y"])
        x2, y2 = int(r_to["x"]), int(r_to["y"])
        coord_space_warning = r_from.get("warning") or r_to.get("warning")
        dir_label = direction.lower() if direction else "custom"
    else:
        if not direction:
            raise ValueError("Provide a direction (up/down/left/right) or --from & --to coordinates.")
        container = _resolve_container_bounds(
            serial,
            d,
            index=index,
            resource_id=resource_id,
            desc=desc,
            label=label,
            state_snap=state_snap,
            session=session,
            display_id=eff_display,
        )
        if container is not None:
            bx1, by1, bx2, by2 = container
            pad_x = max(4, int((bx2 - bx1) * 0.10))
            pad_y = max(4, int((by2 - by1) * 0.10))
            left, top, right, bottom = bx1 + pad_x, by1 + pad_y, bx2 - pad_x, by2 - pad_y
            cx, cy = (left + right) // 2, (top + bottom) // 2
            dx = max(1, int((right - left) * min(scale, 0.9) / 2))
            dy = max(1, int((bottom - top) * min(scale, 0.9) / 2))
        else:
            size = _get_window_size_compat(serial, d, display_id=eff_display) if serial else None
            if size is None and d is not None:
                w, h = d.window_size()
            elif size is not None:
                w, h = size
            else:
                raise RuntimeError("Unable to determine screen size for swipe")
            left, top, right, bottom = 40, 40, w - 40, h - 40
            cx, cy = w // 2, h // 2
            dx = int(w * scale / 2)
            dy = int(h * scale / 2)

        dir_label = direction.lower()
        if dir_label == "up":
            x1, y1, x2, y2 = cx, min(bottom, cy + dy), cx, max(top, cy - dy)
        elif dir_label == "down":
            x1, y1, x2, y2 = cx, max(top, cy - dy), cx, min(bottom, cy + dy)
        elif dir_label == "left":
            x1, y1, x2, y2 = min(right, cx + dx), cy, max(left, cx - dx), cy
        elif dir_label == "right":
            x1, y1, x2, y2 = max(left, cx - dx), cy, min(right, cx + dx), cy
        else:
            raise ValueError("Direction must be one of: up, down, left, right")

    swipe_backend = "adb_input"
    used_scrcpy_swipe = False
    eff_swipe_ms = duration_ms if duration_ms is not None else 250
    if serial and eff_swipe_ms >= 20:
        try:
            from .stream import get_stream_manager

            ctrl = get_stream_manager().get_controller(serial)
        except Exception:
            ctrl = None
        if ctrl is not None and ctrl.is_alive:
            phys_w, phys_h = _resolve_phys_screen_size(serial, d=d)
            if phys_w <= 0 or phys_h <= 0:
                phys_w, phys_h = ctrl.video_size
            try:
                if ctrl.swipe(x1, y1, x2, y2, phys_w, phys_h, duration_ms=eff_swipe_ms, steps=steps):
                    used_scrcpy_swipe = True
                    swipe_backend = "scrcpy_control"
            except Exception:
                used_scrcpy_swipe = False

    if not used_scrcpy_swipe:
        if duration_ms is not None and serial:
            _adb_swipe(serial, x1, y1, x2, y2, duration_ms=duration_ms)
            swipe_backend = "adb_input"
        elif d is not None:
            swipe_backend = "u2_swipe"
            if duration_ms is not None:
                d.swipe(x1, y1, x2, y2, duration=max(0.05, duration_ms / 1000.0))
            else:
                d.swipe(x1, y1, x2, y2, steps=steps)
        elif serial:
            _adb_swipe(serial, x1, y1, x2, y2, duration_ms=duration_ms or 250)
            swipe_backend = "adb_input"
        else:
            raise RuntimeError("Either device serial or uiautomator2 connection is required for swipe")

    if serial:
        invalidate_fg_app(serial)

    _emit_action_telemetry(
        serial,
        {
            "cmd": "swipe",
            "status": "ok",
            "from_xy": [x1, y1],
            "to_xy": [x2, y2],
            "from": [x1, y1],
            "to": [x2, y2],
            "bounds": list(container) if container is not None else None,
            "index": index,
            "label": dir_label,
            "input_backend": swipe_backend,
        },
    )

    payload: dict[str, Any] = {
        "ok": True,
        "direction": dir_label,
        "input_backend": swipe_backend,
        "from": [x1, y1],
        "to": [x2, y2],
        "duration_ms": duration_ms,
    }
    if coord_space_warning:
        payload["coord_space_warning"] = coord_space_warning
    if wait_stable:
        from .vision import wait_until_stable

        eff_serial = serial or getattr(d, "serial", "") or ""
        ws = wait_until_stable(
            eff_serial,
            d,
            roi=roi,
            max_ms=max_ms,
            mad_threshold=mad_threshold,
            out_path=out_path,
        )
        payload["wait_stable"] = ws
        if ws.get("path"):
            payload["screenshot"] = ws["path"]
    payload["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return payload


def scroll_to_element(
    d: "u2.Device",
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    contains: bool = True,
    direction: str = "up",
    max_swipes: int = 8,
    click_found: bool = False,
    clickable_only: bool = False,
    container_id: Optional[str] = None,
    container_index: Optional[int] = None,
    serial: Optional[str] = None,
    timeout_scale: float = 1.0,
    scale: float = 0.6,
    duration_ms: Optional[int] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    *,
    lock_timeout: Optional[float] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    with device_write_lock(serial, timeout=lock_timeout):
        return _scroll_to_element_locked(
            d,
            text=text,
            resource_id=resource_id,
            desc=desc,
            label=label,
            contains=contains,
            direction=direction,
            max_swipes=max_swipes,
            click_found=click_found,
            clickable_only=clickable_only,
            container_id=container_id,
            container_index=container_index,
            serial=serial,
            timeout_scale=timeout_scale,
            scale=scale,
            duration_ms=duration_ms,
            sleep_fn=sleep_fn,
            session=session,
            display_id=display_id,
        )


def _scroll_to_element_locked(
    d: "u2.Device",
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    contains: bool = True,
    direction: str = "up",
    max_swipes: int = 8,
    click_found: bool = False,
    clickable_only: bool = False,
    container_id: Optional[str] = None,
    container_index: Optional[int] = None,
    serial: Optional[str] = None,
    timeout_scale: float = 1.0,
    scale: float = 0.6,
    duration_ms: Optional[int] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    *,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    t_scale = _clamp_scale(timeout_scale)
    eff_display = int(display_id or 0)
    swipe_scale = max(0.1, min(0.95, float(scale)))
    swipe_steps = 18
    policy = get_active_policy()

    eff_serial = serial or getattr(d, "serial", None)
    if policy.is_active() and eff_serial and policy.allow_pkgs:
        cur_pkg = (_get_top_activity_compat(eff_serial, display_id=eff_display).get("package") or "").strip()
        blk = policy.check_pkg_allowed(cur_pkg, action="scroll_to")
        if blk is not None:
            blk_out = _normalize_blocked_payload(blk, t0)
            _emit_blocked_telemetry(eff_serial, "scroll_to", blk_out, label=label or text or desc or resource_id or "")
            return blk_out

    win_size: Optional[tuple[int, int]] = None
    if serial:
        win_size = _get_window_size_compat(serial, d, display_id=eff_display)
    elif hasattr(d, "window_size"):
        try:
            ws = d.window_size()
            if ws and len(ws) == 2:
                win_size = (int(ws[0]), int(ws[1]))
        except Exception:
            win_size = None

    def _find_now() -> tuple[Optional[Any], Optional[tuple[int, int, int, int]]]:
        if click_found or clickable_only or label is not None:
            return _resolve_semantic_target(
                d,
                text=text,
                resource_id=resource_id,
                desc=desc,
                label=label,
                contains=contains,
                prefer_clickable=click_found or clickable_only,
                clickable_only=clickable_only,
                wait_timeout=0.0,
                screen_size=win_size,
            )
        sel = _build_selector(d, text=text, resource_id=resource_id, desc=desc, contains=contains)
        if sel.exists:
            return sel, _read_selector_rect(sel)
        return None, None

    prev_sig: Optional[Any] = None
    unchanged_swipes = 0
    pending_found: Optional[tuple[Optional[Any], Optional[tuple[int, int, int, int]]]] = None

    for attempt in range(max_swipes + 1):
        if pending_found is not None:
            found_sel, found_rect = pending_found
            pending_found = None
        else:
            found_sel, found_rect = _find_now()

        if found_sel is not None or found_rect is not None:
            if click_found:
                if found_sel is None and found_rect is not None:
                    if not _rect_is_usable(found_rect, screen_size=win_size):
                        perform_swipe(
                            d,
                            direction=direction,
                            scale=0.25,
                            steps=swipe_steps,
                            serial=serial,
                            index=container_index,
                            resource_id=container_id,
                            duration_ms=duration_ms,
                        )
                        sleep_fn(0.2 * t_scale)
                        re_sel, re_rect = _find_now()
                        if re_sel is not None or re_rect is not None:
                            found_sel, found_rect = re_sel, re_rect

                if found_sel is None and found_rect is not None:
                    cx, cy = _rect_center(found_rect)
                else:
                    cx, cy = _wait_bounds_stable(
                        found_sel,
                        poll_interval=0.08,
                        max_wait=1.5 * t_scale,
                        screen_size=win_size,
                        initial_rect=found_rect,
                        sleep_fn=sleep_fn,
                    )
                if policy.is_active():
                    sel_info = _read_selector_info(found_sel) if found_sel is not None else None
                    scroll_texts: list[str | None] = [text, desc, label, resource_id]
                    scroll_res_id = resource_id
                    if isinstance(sel_info, dict):
                        scroll_texts.extend(
                            [
                                sel_info.get("text"),
                                sel_info.get("contentDescription"),
                                sel_info.get("resourceName"),
                            ]
                        )
                        if not scroll_res_id and sel_info.get("resourceName"):
                            scroll_res_id = str(sel_info.get("resourceName"))
                    if policy.block_labels:
                        blk = policy.check_label_blocked(
                            scroll_texts, target_desc=label or text or desc or resource_id or ""
                        )
                        if blk is not None:
                            blk_out = _normalize_blocked_payload(blk, t0)
                            _emit_blocked_telemetry(
                                eff_serial,
                                "click",
                                blk_out,
                                xy=(cx, cy),
                                bounds=list(found_rect) if found_rect is not None else None,
                                label=label or text or desc or resource_id or "",
                            )
                            return blk_out
                    if policy.readonly_pkgs and eff_serial:
                        cur_pkg = (_get_top_activity_compat(eff_serial, display_id=eff_display).get("package") or "").strip()
                        blk = policy.check_readonly_action(
                            cur_pkg, action="scroll_click", resource_id=scroll_res_id, texts=scroll_texts
                        )
                        if blk is not None:
                            blk_out = _normalize_blocked_payload(blk, t0)
                            _emit_blocked_telemetry(
                                eff_serial,
                                "click",
                                blk_out,
                                xy=(cx, cy),
                                bounds=list(found_rect) if found_rect is not None else None,
                                label=label or text or desc or resource_id or "",
                            )
                            return blk_out
                if serial and (cx > 0 or cy > 0):
                    _, tap_backend = _fast_tap(serial, cx, cy, screen_size=win_size, d=d)
                    _emit_action_telemetry(
                        serial,
                        {
                            "cmd": "click",
                            "status": "ok",
                            "xy": [cx, cy],
                            "point": [cx, cy],
                            "bounds": list(found_rect) if found_rect is not None else None,
                            "index": None,
                            "label": label or text or desc or resource_id or "",
                            "input_backend": tap_backend,
                        },
                    )
                elif found_sel is not None:
                    found_sel.click()
                elif d is not None and (cx > 0 or cy > 0):
                    d.click(cx, cy)
            return {
                "ok": True,
                "found": True,
                "swipes": attempt,
                "clicked": click_found,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if attempt < max_swipes:
            if prev_sig is None:
                prev_sig = _visible_nodes_signature(d, screen_size=win_size)
            perform_swipe(
                d,
                direction=direction,
                scale=swipe_scale,
                steps=swipe_steps,
                serial=serial,
                index=container_index,
                resource_id=container_id,
                duration_ms=duration_ms,
            )
            sleep_fn(0.25 * t_scale)
            s_now, r_now = _find_now()
            if s_now is not None or r_now is not None:
                pending_found = (s_now, r_now)
                continue

            curr_sig = _visible_nodes_signature(d, screen_size=win_size)
            found_during_settle = False
            settle_deadline = time.perf_counter() + 0.9 * t_scale
            while curr_sig is not None and time.perf_counter() < settle_deadline:
                s_chk, r_chk = _find_now()
                if s_chk is not None or r_chk is not None:
                    pending_found = (s_chk, r_chk)
                    found_during_settle = True
                    break
                sleep_fn(0.12)
                next_sig = _visible_nodes_signature(d, screen_size=win_size)
                if next_sig == curr_sig:
                    break
                curr_sig = next_sig

            if found_during_settle:
                continue

            if curr_sig is not None and prev_sig is not None:
                if curr_sig == prev_sig:
                    unchanged_swipes += 1
                    if unchanged_swipes >= 2:
                        raise RuntimeError(
                            f"Reached end of scrollable area after {attempt + 1} swipes without finding element "
                            f"(text={text!r}, desc={desc!r}, label={label!r}, id={resource_id!r})"
                        )
                else:
                    unchanged_swipes = 0
                prev_sig = curr_sig

    raise RuntimeError(
        f"Element not found after {max_swipes} swipes "
        f"(text={text!r}, desc={desc!r}, label={label!r}, id={resource_id!r})"
    )


def wait_for_condition(
    serial: str,
    d: Optional["u2.Device"],
    text: Optional[str] = None,
    resource_id: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    activity: Optional[str] = None,
    package: Optional[str] = None,
    contains: bool = True,
    gone: bool = False,
    timeout: float = 10.0,
    poll_interval: float = 0.15,
    timeout_scale: float = 1.0,
    settle: bool = False,
    settle_ms: Optional[int] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    t0 = clock_fn()
    scale = _clamp_scale(timeout_scale)
    effective_timeout = timeout * scale
    deadline = t0 + effective_timeout
    has_ui_sel = any(v is not None for v in (text, resource_id, desc, label))
    if not has_ui_sel and activity is None and package is None:
        raise ValueError("Provide at least one condition: --text, --desc, --label, --id, --activity, or --pkg")

    sels = (
        _candidate_selectors(d, text=text, resource_id=resource_id, desc=desc, label=label, contains=contains)
        if has_ui_sel and d is not None
        else []
    )
    eff_settle_ms = settle_ms if (settle_ms is not None and settle_ms > 0) else (250 if settle else 0)

    while True:
        matched = True
        current_app: dict[str, Any] = {}
        if activity is not None or package is not None:
            current_app = get_top_activity(serial)
            if package is not None and package not in (current_app.get("package") or ""):
                matched = False
            if activity is not None and activity not in (current_app.get("activity") or ""):
                matched = False
        if sels:
            exists = any(s.exists for s in sels)
            if gone and exists:
                matched = False
            if not gone and not exists:
                matched = False

        if matched:
            settled: Optional[bool] = None
            settle_elapsed_ms: Optional[float] = None
            if eff_settle_ms > 0:
                settled, settle_elapsed_ms = _wait_hierarchy_settled(
                    d,
                    settle_ms=eff_settle_ms,
                    timeout_scale=scale,
                    sleep_fn=sleep_fn,
                    clock_fn=clock_fn,
                )
            res: dict[str, Any] = {
                "ok": True,
                "matched": True,
                "gone": gone,
                "current_app": get_top_activity(serial) if eff_settle_ms > 0 else (current_app or get_top_activity(serial)),
                "elapsed_ms": round((clock_fn() - t0) * 1000, 1),
            }
            if eff_settle_ms > 0:
                res["settled"] = settled
                res["settle_ms"] = eff_settle_ms
                res["settle_elapsed_ms"] = settle_elapsed_ms
            return res

        if clock_fn() >= deadline:
            raise RuntimeError(
                f"Timed out after {effective_timeout:.1f}s waiting for condition "
                f"(text={text!r}, desc={desc!r}, label={label!r}, id={resource_id!r}, "
                f"activity={activity!r}, pkg={package!r}, gone={gone})"
            )
        sleep_fn(poll_interval)


def open_target(
    serial: str,
    d: Optional["u2.Device"],
    target: str,
    cold: bool = False,
    restart: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    *,
    lock_timeout: Optional[float] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    with device_write_lock(serial, timeout=lock_timeout):
        return _open_target_locked(
            serial, d, target, cold=cold, restart=restart, sleep_fn=sleep_fn, display_id=display_id
        )


def _open_target_locked(
    serial: str,
    d: Optional["u2.Device"],
    target: str,
    cold: bool = False,
    restart: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    *,
    display_id: int = 0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    policy = get_active_policy()
    if policy.is_active() and policy.allow_pkgs:
        if "://" in target:
            target_pkg: Optional[str] = None
        elif "/" in target:
            target_pkg = target.split("/", 1)[0].strip() or None
        else:
            target_pkg = target.strip() or None
        blk = policy.check_pkg_allowed(target_pkg, action="open")
        if blk is not None:
            blk_out = _normalize_blocked_payload(blk, t0)
            _emit_blocked_telemetry(serial, "open", blk_out, label=target)
            return blk_out

    invalidate_fg_app(serial)
    should_stop = bool(cold or restart)
    wait_sec = 0.8 if restart else 0.3

    if "://" in target:
        res = run_adb(["shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", target], serial=serial, check=False)
        diag = detect_non_exported_error(res.stderr, res.stdout)
        if diag:
            raise RuntimeError(f"[{diag['code']}] {diag['message']} Hint: {diag['hint']}")
        if res.returncode != 0:
            raise RuntimeError(f"Failed to open deeplink {target}: {(res.stderr or res.stdout).strip()}")
        payload: dict[str, Any] = {
            "ok": True,
            "mode": "deeplink",
            "target": target,
            "cold_launch": False,
            "restarted": False,
            "output": res.stdout.strip(),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if should_stop:
            payload["warnings"] = [
                {
                    "code": "cold_restart_ignored_for_deeplink",
                    "message": "Skipped force-stop for deeplink URL because package name cannot be inferred from URI.",
                    "hint": "Launch the target package or `pkg/.Activity` with `--cold` / `--restart` first if a clean cold start is required.",
                }
            ]
        return payload

    if "/" in target:
        pkg = target.split("/", 1)[0]
        if should_stop and pkg:
            run_adb(["shell", "am", "force-stop", pkg], serial=serial, check=False)
            sleep_fn(wait_sec)
        res = run_adb(["shell", "am", "start", "-n", target], serial=serial, check=False)
        diag = detect_non_exported_error(res.stderr, res.stdout)
        if diag:
            raise RuntimeError(f"[{diag['code']}] {diag['message']} Hint: {diag['hint']}")
        if res.returncode != 0 or "Error:" in res.stderr or "Exception" in res.stderr:
            raise RuntimeError(f"Failed to start component {target}: {(res.stderr or res.stdout).strip()}")
        payload = {
            "ok": True,
            "mode": "component",
            "target": target,
            "cold_launch": should_stop,
            "restarted": bool(restart),
            "output": res.stdout.strip(),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if should_stop:
            payload["force_stopped"] = pkg
        return payload

    if should_stop:
        run_adb(["shell", "am", "force-stop", target], serial=serial, check=False)
        sleep_fn(wait_sec)
    if d is None:
        raise RuntimeError("uiautomator2 connection required to launch package")
    d.app_start(target)
    payload = {
        "ok": True,
        "mode": "package",
        "target": target,
        "cold_launch": should_stop,
        "restarted": bool(restart),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
    if should_stop:
        payload["force_stopped"] = target
    return payload


def press_key(
    serial: str,
    d: Optional["u2.Device"],
    key: str,
    *,
    lock_timeout: Optional[float] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    with device_write_lock(serial, timeout=lock_timeout):
        return _press_key_locked(serial, d, key, display_id=display_id)


perform_key = press_key


def _press_key_locked(
    serial: str,
    d: Optional["u2.Device"],
    key: str,
    *,
    display_id: int = 0,
) -> dict[str, Any]:
    from .setup_device import dismiss_non_secure_keyguard

    t0 = time.perf_counter()
    eff_display = int(display_id or 0)
    policy = get_active_policy()
    if policy.is_active() and (policy.allow_pkgs or policy.readonly_pkgs):
        cur_pkg = (_get_top_activity_compat(serial, display_id=eff_display).get("package") or "").strip()
        blk = policy.check_pkg_allowed(cur_pkg, action="key", key=key)
        if blk is not None:
            blk_out = _normalize_blocked_payload(blk, t0)
            _emit_blocked_telemetry(serial, "key", blk_out, label=key)
            return blk_out
        blk = policy.check_readonly_action(cur_pkg, action="key", key=key)
        if blk is not None:
            blk_out = _normalize_blocked_payload(blk, t0)
            _emit_blocked_telemetry(serial, "key", blk_out, label=key)
            return blk_out

    invalidate_fg_app(serial)
    normalized = key.lower()
    if normalized == "unlock":
        res = dismiss_non_secure_keyguard(serial)
        res["key"] = normalized
        res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return res

    keycode = KEYCODE_MAP.get(normalized)
    if keycode:
        res = run_adb(["shell", "input", "keyevent", keycode], serial=serial, check=False)
        _check_input_result(serial, res)
    elif d is not None:
        d.press(normalized)
    else:
        res = run_adb(["shell", "input", "keyevent", key.upper()], serial=serial, check=False)
        _check_input_result(serial, res)

    payload: dict[str, Any] = {
        "ok": True,
        "key": normalized,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
    if normalized == "wakeup":
        payload["keyguard"] = dismiss_non_secure_keyguard(serial, send_wakeup=False)
        payload["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return payload


def perform_verify(
    serial: str,
    package: str,
    *,
    d: Optional["u2.Device"] = None,
    mark: bool = False,
    text: Optional[str] = None,
    id_str: Optional[str] = None,
    label: Optional[str] = None,
    since_state: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> dict[str, Any]:
    """Deterministic post-action verification: device-clock logcat crashes/ANRs, live UI tree & visual health."""
    t0 = time.perf_counter()
    eff_display = int(display_id or 0)

    if mark:
        cp = capture_process_checkpoint(serial, package)
        save_verify_checkpoint(serial, package, cp, session=session)
        return {
            "ok": True,
            "marked": True,
            **cp,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    cur_cp = capture_process_checkpoint(serial, package)
    saved_cp = load_verify_checkpoint(serial, package, session=session)
    if saved_cp is not None:
        since_device_epoch = float(
            saved_cp.get("device_epoch", max(0.0, float(cur_cp["device_epoch"]) - 60.0))
        )
        init_pids = [int(p) for p in (saved_cp.get("pids") or [])]
    elif since_state:
        snap = get_state_snapshot(serial, since_state, session=session, display_id=eff_display)
        if snap is not None:
            dt = max(0.0, float(cur_cp.get("host_ts", time.time())) - float(snap.timestamp))
            since_device_epoch = max(0.0, float(cur_cp["device_epoch"]) - dt)
        else:
            since_device_epoch = max(0.0, float(cur_cp["device_epoch"]) - 60.0)
        init_pids = []
    else:
        since_device_epoch = max(0.0, float(cur_cp["device_epoch"]) - 60.0)
        init_pids = []

    process_health = collect_crash_evidence(
        serial,
        package,
        since_device_epoch,
        init_pids,
        cur_cp["pids"],
    )

    top = _get_top_activity_compat(serial, display_id=eff_display)
    top_ok = (top.get("package") or "").strip() == package

    dev = d
    if dev is None:
        from .device import connect_u2

        _, dev = connect_u2(serial)

    final_state_id: Optional[str] = None
    elements: list[UiElement] = []
    hierarchy_timeout = False
    try:
        tree_res = dump_ui_tree_detailed(
            serial,
            dev,
            interactive_only=False,
            max_elements=200,
            session=session,
            display_id=eff_display,
        )
        elements = tree_res["elements"]
        final_state_id = tree_res.get("state_id")
    except HierarchyTimeoutError:
        hierarchy_timeout = True

    has_assertion = any(v is not None for v in (text, id_str, label))
    assertion_matched: Optional[bool] = None
    if has_assertion:
        matched = False
        for el in elements:
            t_ok = (text is None) or (text in (el.text or ""))
            l_ok = (label is None) or (
                label in (el.label or "") or label in (el.text or "") or label in (el.content_desc or "")
            )
            if id_str is None:
                i_ok = True
            elif ":id/" in id_str:
                i_ok = el.resource_id == id_str
            else:
                i_ok = el.short_id() == id_str or el.resource_id.endswith(f":id/{id_str}")
            if t_ok and l_ok and i_ok:
                matched = True
                break
        assertion_matched = matched

    ui_verified = bool(top_ok and not hierarchy_timeout and (assertion_matched is not False))

    from .stream import get_record_manager

    visual_health = get_record_manager().get_visual_health(serial, session=session, display_id=eff_display)

    verdict = bool(
        ui_verified
        and not process_health["pid_restarted"]
        and process_health["fatal_count"] == 0
        and process_health["anr_count"] == 0
    )
    return {
        "ok": verdict,
        "verdict": "pass" if verdict else "fail",
        "package": package,
        "final_state_id": final_state_id,
        "ui_verified": ui_verified,
        "top_activity": top,
        "assertion_matched": assertion_matched,
        "process_health": process_health,
        "visual_health": visual_health,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
