from __future__ import annotations

import collections
import hashlib
import inspect
import io
import json
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    import uiautomator2 as u2

from .actions import dump_ui_tree_detailed
from .device import capture_screencap_adb, get_cached_fg_app, get_cached_window_size
from .diagnostics import is_solid_black_image
from .stream import FrameData, get_stream_manager
from .ui_tree import HierarchyTimeoutError, UiElement
from .visual_ops import compute_mad, crop_roi, frame_fingerprint

_REF_META_CACHE: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
_REF_META_MAX = 64

PALETTE = [
    (239, 68, 68),   # red
    (37, 99, 235),   # blue
    (16, 185, 129),  # emerald
    (217, 119, 6),   # amber
    (147, 51, 234),  # purple
    (14, 165, 233),  # sky
]


def _load_font(size: int) -> ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _annotate_som(
    img: Image.Image,
    elements: list[UiElement],
    scale_x: float,
    scale_y: float,
    include_disabled: bool = False,
) -> Image.Image:
    annotated = img.convert("RGB")
    draw = ImageDraw.Draw(annotated)
    font_size = max(14, min(22, int(annotated.width / 55)))
    font = _load_font(font_size)

    for elem in elements:
        if not (elem.clickable or elem.editable or elem.checkable or elem.long_clickable):
            continue
        if not include_disabled and not elem.enabled:
            continue
        x1 = int(elem.bounds[0] * scale_x)
        y1 = int(elem.bounds[1] * scale_y)
        x2 = int(elem.bounds[2] * scale_x)
        y2 = int(elem.bounds[3] * scale_y)
        if x2 - x1 < 4 or y2 - y1 < 4:
            continue

        color = PALETTE[(elem.index - 1) % len(PALETTE)]
        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

        tag = f"#{elem.index}"
        bbox = draw.textbbox((0, 0), tag, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad_x, pad_y = 4, 2
        bx1 = max(0, min(x1, annotated.width - tw - pad_x * 2 - 1))
        by1 = max(0, y1 - th - pad_y * 2) if y1 >= th + pad_y * 2 else y1
        bx2 = bx1 + tw + pad_x * 2
        by2 = by1 + th + pad_y * 2
        draw.rectangle([bx1, by1, bx2, by2], fill=color)
        draw.text((bx1 + pad_x, by1 + pad_y - bbox[1]), tag, fill=(255, 255, 255), font=font)

    return annotated


def _call_dump_ui_tree_detailed(
    serial: str,
    d: Any,
    *,
    dump_timeout: Optional[float] = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Forward `dump_timeout` to `dump_ui_tree_detailed` when its signature accepts it."""
    try:
        sig = inspect.signature(dump_ui_tree_detailed)
        params = sig.parameters
        accepts_dump_timeout = "dump_timeout" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_dump_timeout = True
    if accepts_dump_timeout:
        kwargs["dump_timeout"] = dump_timeout
    return dump_ui_tree_detailed(serial, d, **kwargs)


def _ref_meta_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "android-autopilot-refs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ref_meta_key(path_str: str) -> str:
    resolved = str(Path(path_str).expanduser().resolve())
    return hashlib.sha1(resolved.encode("utf-8")).hexdigest()


def save_ref_meta(
    path_str: str,
    *,
    screen_size: Optional[tuple[int, int]] = None,
    output_size: Optional[tuple[int, int]] = None,
    fg_app: Optional[str] = None,
    frame_id: Optional[str] = None,
    serial: Optional[str] = None,
) -> dict[str, Any]:
    """Store lightweight screenshot metadata in a dedicated temp cache (no sidecars in output dirs)."""
    resolved = str(Path(path_str).expanduser().resolve())
    meta: dict[str, Any] = {
        "path": resolved,
        "screen_size": [int(screen_size[0]), int(screen_size[1])] if screen_size else None,
        "output_size": [int(output_size[0]), int(output_size[1])] if output_size else None,
        "fg_app": fg_app or None,
        "frame_id": frame_id or None,
        "serial": serial or None,
        "timestamp": time.time(),
    }
    key = _ref_meta_key(resolved)
    _REF_META_CACHE[key] = meta
    _REF_META_CACHE.move_to_end(key)
    while len(_REF_META_CACHE) > _REF_META_MAX:
        _REF_META_CACHE.popitem(last=False)
    try:
        (_ref_meta_dir() / f"{key}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return meta


def load_ref_meta(path_str: str) -> Optional[dict[str, Any]]:
    """Retrieve cached metadata (`screen_size`, `fg_app`, `frame_id`) for a saved snapshot path."""
    resolved = str(Path(path_str).expanduser().resolve())
    key = _ref_meta_key(resolved)
    cached = _REF_META_CACHE.get(key)
    if cached is not None:
        return cached
    meta_file = _ref_meta_dir() / f"{key}.json"
    if not meta_file.is_file():
        return None
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _REF_META_CACHE[key] = data
            return data
    except Exception:
        pass
    return None


def save_pil_image(
    img: Image.Image,
    output_path: str,
    *,
    max_width: int = 540,
    quality: int = 60,
    screen_size: Optional[tuple[int, int]] = None,
    fg_app: Optional[str] = None,
    frame_id: Optional[str] = None,
    serial: Optional[str] = None,
) -> tuple[str, tuple[int, int]]:
    """Downscale (if larger than `max_width`), save PIL image, and persist ref metadata."""
    dest = Path(output_path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    to_save = img
    if max_width > 0 and img.width > max_width:
        ratio = max_width / float(img.width)
        new_h = max(1, int(round(img.height * ratio)))
        to_save = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
    if dest.suffix.lower() == ".png":
        to_save.save(dest, format="PNG", optimize=True)
    else:
        to_save.convert("RGB").save(dest, format="JPEG", quality=max(1, min(95, int(quality))), optimize=True)
    eff_screen = screen_size or img.size
    save_ref_meta(
        str(dest),
        screen_size=(int(eff_screen[0]), int(eff_screen[1])),
        output_size=(to_save.width, to_save.height),
        fg_app=fg_app,
        frame_id=frame_id,
        serial=serial,
    )
    return str(dest), (to_save.width, to_save.height)


def _capture_pil_image(serial: str, d: Any) -> tuple[Image.Image, str]:
    """Capture a PIL Image using lightweight ADB screencap (when `d is None`) or u2 with ADB fallback."""
    if d is None:
        raw_png = capture_screencap_adb(serial)
        img = Image.open(io.BytesIO(raw_png))
        img.load()
        return img, "adb_screencap"

    try:
        img = d.screenshot()
        if img is None:
            raise RuntimeError("uiautomator2 screenshot returned None")
        return img, "u2"
    except Exception:
        raw_png = capture_screencap_adb(serial)
        img = Image.open(io.BytesIO(raw_png))
        img.load()
        return img, "adb_screencap"


def _sync_screen_size_orientation(
    img_size: tuple[int, int],
    screen_size: Optional[tuple[int, int]],
) -> tuple[int, int]:
    """Keep physical `screen_size` orientation aligned with the live frame's aspect ratio."""
    iw, ih = img_size
    if not screen_size or screen_size[0] <= 0 or screen_size[1] <= 0:
        return (iw, ih)
    sw, sh = int(screen_size[0]), int(screen_size[1])
    if iw != ih and sw != sh and (iw > ih) != (sw > sh):
        return (sh, sw)
    return (sw, sh)


def capture_fresh_frame(
    serial: str,
    d: Any = None,
    *,
    prefer_stream: bool = True,
    max_age_ms: float = 1500.0,
) -> tuple[Image.Image, str, Optional[tuple[int, int]], Optional[str], Optional[str], Optional[FrameData]]:
    """Capture a fresh frame, preferring active daemon `FrameSlot` over ADB/u2 screencap."""
    if prefer_stream and serial:
        sm = get_stream_manager()
        slot = sm.get_slot(serial)
        if slot is not None:
            frame = slot.get_latest(max_age_ms=max_age_ms, allow_stale_if_alive=True)
            if frame is None:
                worker = sm.get_worker(serial) if hasattr(sm, "get_worker") else None
                if worker is not None and getattr(worker, "frames_received", None) == 0:
                    frame = slot.wait_next(0, timeout_s=0.45)
            if frame is not None:
                img = frame.to_pil()
                raw_screen = frame.screen_size or get_cached_window_size(serial, d) or img.size
                screen_size = _sync_screen_size_orientation(img.size, raw_screen)
                if frame.screen_size != screen_size:
                    frame.screen_size = screen_size
                return img, "stream_slot", screen_size, frame.frame_id, frame.fg_pkg, frame

    img, backend = _capture_pil_image(serial, d)
    return img, backend, img.size, None, None, None


def load_guard_reference(guard_ref: str) -> dict[str, Any]:
    """Resolve a `--guard-ref` token from either in-memory `FrameSlot` (`frame_id`) or an image file path."""
    hit = get_stream_manager().get_frame_by_id(guard_ref)
    if hit is not None:
        _, frame = hit
        return {
            "img": frame.to_pil(),
            "screen_size": frame.screen_size,
            "fg_app": frame.fg_pkg,
            "source": "frame_id",
            "frame_id": frame.frame_id,
        }

    path = Path(guard_ref).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Guard reference not found as frame_id or file path: {guard_ref!r}")
    img = Image.open(path)
    img.load()
    meta = load_ref_meta(str(path)) or {}
    raw_sz = meta.get("screen_size")
    screen_size = (int(raw_sz[0]), int(raw_sz[1])) if isinstance(raw_sz, list) and len(raw_sz) == 2 else None
    return {
        "img": img,
        "screen_size": screen_size,
        "fg_app": meta.get("fg_app"),
        "source": "file_path",
        "frame_id": meta.get("frame_id"),
    }


def _hierarchy_timeout_warning(timeout: float) -> dict[str, str]:
    return {
        "code": "hierarchy_timeout",
        "message": (
            f"UI hierarchy dump timed out after {timeout:.1f}s "
            "(likely video/live/high-FPS surface). Attached raw screenshot; "
            "use `aap click --xy X,Y` or `aap type --xy X,Y`."
        ),
        "hint": "Use `aap click --xy X,Y` or `aap type --xy X,Y` with coordinates from the attached screenshot.",
    }


def _resolve_fresh_fg_app(
    serial: str,
    *,
    explicit_fg: Optional[str] = None,
    elements: Optional[list[UiElement]] = None,
    frame_data: Optional[FrameData] = None,
) -> Optional[str]:
    """Resolve current foreground package cleanly (elements -> cached -> lightweight get_top_activity -> frame_data)."""
    if explicit_fg:
        return explicit_fg
    if elements:
        for e in elements:
            if e.package and e.package != "com.android.systemui":
                return e.package
    cached = get_cached_fg_app(serial) if serial else None
    if cached:
        return cached
    if serial:
        try:
            from .inspect import get_top_activity

            top = get_top_activity(serial)
            pkg = (top.get("package") or "").strip()
            if pkg:
                return pkg
        except Exception:
            pass
    if frame_data is not None and frame_data.fg_pkg:
        return frame_data.fg_pkg
    return None


def capture_snapshot(
    serial: str,
    d: Any = None,
    output_path: Optional[str] = None,
    max_width: int = 1080,
    quality: int = 80,
    som: bool = False,
    include_occluded: bool = False,
    include_disabled: bool = False,
    precomputed_elements: Optional[list[UiElement]] = None,
    precomputed_warnings: Optional[list[dict[str, str]]] = None,
    dump_timeout: Optional[float] = None,
    fg_app: Optional[str] = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    img, capture_backend, stream_screen_size, frame_id, _frame_fg_pkg, frame_obj = capture_fresh_frame(serial, d)
    orig_w, orig_h = stream_screen_size if stream_screen_size is not None else img.size

    if max_width > 0 and img.width > max_width:
        ratio = max_width / float(img.width)
        new_w = max_width
        new_h = max(1, int(round(img.height * ratio)))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    else:
        new_w, new_h = img.size

    scale_x = new_w / float(orig_w)
    scale_y = new_h / float(orig_h)

    elements: list[UiElement] = []
    warnings: list[dict[str, str]] = []
    degraded = False
    error_code: Optional[str] = None
    som_elements_count = 0

    if is_solid_black_image(img):
        warnings.append(
            {
                "code": "secure_flag_or_screen_off",
                "message": "Captured screenshot is completely black.",
                "hint": "Either the screen is asleep (`aap key wakeup`) or the current screen sets FLAG_SECURE (payment/DRM). Try `aap tree` instead.",
            }
        )
    if som:
        if precomputed_elements is not None:
            elements = precomputed_elements
            if precomputed_warnings:
                warnings.extend(precomputed_warnings)
        else:
            dev_for_tree = d
            if dev_for_tree is None:
                from .device import connect_u2

                _, dev_for_tree = connect_u2(serial)
            try:
                tree_res = _call_dump_ui_tree_detailed(
                    serial,
                    dev_for_tree,
                    interactive_only=False,
                    max_elements=150,
                    include_occluded=include_occluded,
                    dump_timeout=dump_timeout,
                )
                elements = tree_res["elements"]
                warnings.extend(tree_res["warnings"])
            except HierarchyTimeoutError as exc:
                degraded = True
                error_code = exc.code
                elements = []
                warnings.append(_hierarchy_timeout_warning(exc.timeout))

        if not degraded:
            som_elements_count = sum(
                1
                for e in elements
                if (e.clickable or e.editable or e.checkable or e.long_clickable)
                and (include_disabled or e.enabled)
            )
            img = _annotate_som(img, elements, scale_x=scale_x, scale_y=scale_y, include_disabled=include_disabled)

    if output_path:
        dest = Path(output_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_dir = Path(tempfile.gettempdir()) / "android-autopilot"
        out_dir.mkdir(parents=True, exist_ok=True)
        suffix = "som.jpg" if (som and not degraded) else "snap.jpg"
        dest = out_dir / f"{serial}-{int(time.time() * 1000)}-{suffix}"

    if dest.suffix.lower() == ".png":
        img.save(dest, format="PNG", optimize=True)
    else:
        img.convert("RGB").save(dest, format="JPEG", quality=quality, optimize=True)

    resolved_fg = _resolve_fresh_fg_app(
        serial,
        explicit_fg=fg_app,
        elements=elements,
        frame_data=frame_obj,
    )
    if frame_obj is not None and resolved_fg:
        frame_obj.fg_pkg = resolved_fg

    save_ref_meta(
        str(dest),
        screen_size=(orig_w, orig_h),
        output_size=(new_w, new_h),
        fg_app=resolved_fg,
        frame_id=frame_id,
        serial=serial,
    )

    result: dict[str, Any] = {
        "ok": True,
        "path": str(dest),
        "original_size": [orig_w, orig_h],
        "output_size": [new_w, new_h],
        "som": som and not degraded,
        "capture_backend": capture_backend,
        "elements_count": len(elements),
        "som_elements": som_elements_count,
        "elements": elements,
        "warnings": warnings,
        "degraded": degraded,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
    if frame_id is not None:
        result["frame_id"] = frame_id
    if error_code is not None:
        result["error_code"] = error_code
    return result


def wait_until_stable(
    serial: str,
    d: Any = None,
    *,
    roi: Optional[tuple[float, float, float, float]] = None,
    max_ms: int = 850,
    mad_threshold: float = 1.5,
    out_path: Optional[str] = None,
    max_width: int = 540,
    quality: int = 60,
    poll_interval_ms: int = 60,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """Wait until consecutive 48x48 grayscale frames converge (`MAD < mad_threshold`).

    Uses `FrameSlot.wait_next()` when a live daemon video stream is active, and falls back
    cleanly to lightweight ADB screencap polling otherwise. When `out_path` is provided,
    writes the converged final frame directly without issuing an extra screenshot capture.
    """
    t0 = clock_fn()
    deadline = t0 + max(0.05, float(max_ms) / 1000.0)

    slot = get_stream_manager().get_slot(serial) if serial else None
    use_stream = slot is not None and slot.get_latest(max_age_ms=1500.0, allow_stale_if_alive=True) is not None
    source = "stream_slot" if use_stream else ("u2" if d is not None else "adb_screencap")

    prev_fp: Optional[bytes] = None
    last_img: Optional[Image.Image] = None
    last_screen_size: Optional[tuple[int, int]] = None
    last_frame_id: Optional[str] = None
    last_frame_obj: Optional[FrameData] = None
    last_seq = 0
    frames_checked = 0
    last_mad: Optional[float] = None
    stable = False

    while True:
        frame_obj: Optional[FrameData] = None
        if use_stream and slot is not None:
            if frames_checked == 0:
                frame_obj = slot.get_latest(max_age_ms=1500.0, allow_stale_if_alive=True)
            else:
                rem = max(0.01, deadline - clock_fn())
                frame_obj = slot.wait_next(last_seq, min(rem, 0.35))
            if frame_obj is None:
                if frames_checked >= 1 and slot.stream_alive:
                    # Live stream produced zero new frames during the settle window -> screen is static (MAD=0.0)
                    last_mad = 0.0
                    stable = True
                    source = "stream_slot"
                    break
                if clock_fn() >= deadline:
                    break
                # Stream actually stopped/died; fall back to screencap polling
                use_stream = False
                source = "u2" if d is not None else "adb_screencap"
                continue
            last_seq = frame_obj.seq
            img = frame_obj.to_pil()
            raw_screen = frame_obj.screen_size or get_cached_window_size(serial, d) or img.size
            screen_size = _sync_screen_size_orientation(img.size, raw_screen)
            if frame_obj.screen_size != screen_size:
                frame_obj.screen_size = screen_size
            frame_id = frame_obj.frame_id
        else:
            img, backend = _capture_pil_image(serial, d)
            source = backend
            screen_size = img.size
            frame_id = None

        if roi is not None:
            fp = frame_fingerprint(crop_roi(img, roi, screen_size=screen_size))
        elif frame_obj is not None:
            fp = frame_obj.get_fingerprint()
        else:
            fp = frame_fingerprint(img)

        frames_checked += 1
        last_img = img
        last_screen_size = screen_size
        last_frame_id = frame_id
        last_frame_obj = frame_obj

        if prev_fp is not None:
            mad = compute_mad(prev_fp, fp)
            last_mad = mad
            if mad < mad_threshold:
                stable = True
                break
        prev_fp = fp

        now = clock_fn()
        if now >= deadline:
            break
        if not use_stream and poll_interval_ms > 0:
            sleep_fn(min(poll_interval_ms / 1000.0, max(0.0, deadline - now)))

    saved_path: Optional[str] = None
    output_size: Optional[list[int]] = None
    if out_path and last_img is not None:
        resolved_fg = _resolve_fresh_fg_app(serial, frame_data=last_frame_obj)
        if last_frame_obj is not None and resolved_fg:
            last_frame_obj.fg_pkg = resolved_fg
        saved_path, out_sz = save_pil_image(
            last_img,
            out_path,
            max_width=max_width,
            quality=quality,
            screen_size=last_screen_size,
            fg_app=resolved_fg,
            frame_id=last_frame_id,
            serial=serial,
        )
        output_size = [out_sz[0], out_sz[1]]
    elif last_frame_obj is not None:
        resolved_fg = _resolve_fresh_fg_app(serial, frame_data=last_frame_obj)
        if resolved_fg:
            last_frame_obj.fg_pkg = resolved_fg

    payload: dict[str, Any] = {
        "ok": stable,
        "stable": stable,
        "timed_out": not stable,
        "source": source,
        "frames_checked": frames_checked,
        "final_mad": round(last_mad, 3) if last_mad is not None else None,
        "mad_threshold": float(mad_threshold),
        "max_ms": int(max_ms),
        "roi": list(roi) if roi is not None else None,
        "elapsed_ms": round((clock_fn() - t0) * 1000, 1),
    }
    if last_frame_id is not None:
        payload["frame_id"] = last_frame_id
    if saved_path is not None:
        payload["path"] = saved_path
        payload["output_size"] = output_size
    return payload


def observe_screen(
    serial: str,
    d: "u2.Device",
    interactive_only: bool = True,
    max_elements: int = 150,
    output_path: Optional[str] = None,
    max_width: int = 1080,
    quality: int = 75,
    som: bool = True,
    force_snap: bool = False,
    include_occluded: bool = False,
    timeout_scale: float = 1.0,
    recheck_delay_ms: int = 400,
    sleep_fn: Callable[[float], None] = time.sleep,
    dump_timeout: Optional[float] = None,
) -> dict[str, Any]:
    """Adaptive observation: returns lightweight semantic tree only when UI semantics are
    clean, and automatically attaches a downscaled JPEG/SoM screenshot when a semantic
    blind spot (`opaque_ui_surface`, `partial_opaque_ui`, or empty tree) is detected.

    When an empty tree, empty hybrid/WebView container, or mid-transition screen is seen
    on the first dump, waits briefly (`recheck_delay_ms`) and re-dumps once before taking
    a fallback screenshot so newly entered WebViews don't waste a screenshot on a blank load.
    If UI hierarchy dump times out (`HierarchyTimeoutError`), skips recheck and immediately
    degrades to a lightweight raw screenshot via ADB screencap.
    """
    t0 = time.perf_counter()

    def _degraded_timeout_response(exc: HierarchyTimeoutError, rechecked_flag: bool) -> dict[str, Any]:
        try:
            snap = capture_snapshot(
                serial=serial,
                d=None,
                output_path=output_path,
                max_width=max_width,
                quality=quality,
                som=False,
                include_occluded=include_occluded,
            )
        except Exception:
            if d is None:
                raise
            snap = capture_snapshot(
                serial=serial,
                d=d,
                output_path=output_path,
                max_width=max_width,
                quality=quality,
                som=False,
                include_occluded=include_occluded,
            )
        degraded_warnings: list[dict[str, str]] = [_hierarchy_timeout_warning(exc.timeout)]
        seen_codes = {w["code"] for w in degraded_warnings}
        for w in snap.get("warnings", []):
            if w.get("code") not in seen_codes:
                degraded_warnings.append(w)
                seen_codes.add(w.get("code"))
        snap_info = {
            "path": snap["path"],
            "output_size": snap["output_size"],
            "original_size": snap["original_size"],
            "som": False,
            "capture_backend": snap.get("capture_backend", "adb_screencap"),
        }
        if snap.get("frame_id"):
            snap_info["frame_id"] = snap["frame_id"]
        return {
            "ok": True,
            "serial": serial,
            "mode": "tree+snap",
            "degraded": True,
            "error_code": exc.code,
            "rechecked": rechecked_flag,
            "count": 0,
            "elements": [],
            "warnings": degraded_warnings,
            "meta": {"offscreen_filtered": 0, "occluded_filtered": 0, "hierarchy_timeout": True},
            "quality": {},
            "snapshot": snap_info,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    try:
        tree_res = _call_dump_ui_tree_detailed(
            serial,
            d,
            interactive_only=interactive_only,
            max_elements=max_elements,
            timeout_scale=timeout_scale,
            include_occluded=include_occluded,
            dump_timeout=dump_timeout,
        )
    except HierarchyTimeoutError as exc:
        return _degraded_timeout_response(exc, rechecked_flag=False)

    elements: list[UiElement] = tree_res["elements"]
    warnings: list[dict[str, str]] = list(tree_res["warnings"])
    warning_codes = {w.get("code") for w in warnings}

    rechecked = False
    if (
        not force_snap
        and recheck_delay_ms > 0
        and (
            len(elements) == 0
            or bool(tree_res["quality"].get("empty_hybrid_container"))
            or "transition_in_progress" in warning_codes
        )
    ):
        sleep_fn((recheck_delay_ms / 1000.0) * max(0.5, float(timeout_scale)))
        try:
            tree_res = _call_dump_ui_tree_detailed(
                serial,
                d,
                interactive_only=interactive_only,
                max_elements=max_elements,
                timeout_scale=timeout_scale,
                include_occluded=include_occluded,
                dump_timeout=dump_timeout,
            )
        except HierarchyTimeoutError as exc:
            return _degraded_timeout_response(exc, rechecked_flag=True)
        elements = tree_res["elements"]
        warnings = list(tree_res["warnings"])
        warning_codes = {w.get("code") for w in warnings}
        rechecked = True

    needs_visual = force_snap or len(elements) == 0 or bool(warning_codes & {"opaque_ui_surface", "partial_opaque_ui"})

    snapshot_info: Optional[dict[str, Any]] = None
    if needs_visual:
        snap = capture_snapshot(
            serial,
            d,
            output_path=output_path,
            max_width=max_width,
            quality=quality,
            som=som and len(elements) > 0,
            include_occluded=include_occluded,
            precomputed_elements=elements,
            precomputed_warnings=[],
            dump_timeout=dump_timeout,
        )
        for w in snap.get("warnings", []):
            if w.get("code") not in warning_codes:
                warnings.append(w)
        snapshot_info = {
            "path": snap["path"],
            "output_size": snap["output_size"],
            "som": snap["som"],
        }
        if snap.get("frame_id"):
            snapshot_info["frame_id"] = snap["frame_id"]

    return {
        "ok": True,
        "serial": serial,
        "mode": "tree+snap" if needs_visual else "tree",
        "degraded": False,
        "rechecked": rechecked,
        "count": len(elements),
        "elements": elements,
        "warnings": warnings,
        "meta": tree_res["meta"],
        "quality": tree_res["quality"],
        "snapshot": snapshot_info,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
