from __future__ import annotations

import inspect
import io
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    import uiautomator2 as u2

from .actions import dump_ui_tree_detailed
from .device import capture_screencap_adb
from .diagnostics import is_solid_black_image
from .ui_tree import HierarchyTimeoutError, UiElement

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
) -> dict[str, Any]:
    t0 = time.perf_counter()
    img, capture_backend = _capture_pil_image(serial, d)
    orig_w, orig_h = img.size

    if max_width > 0 and orig_w > max_width:
        ratio = max_width / float(orig_w)
        new_w = max_width
        new_h = max(1, int(round(orig_h * ratio)))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    else:
        new_w, new_h = orig_w, orig_h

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
    if error_code is not None:
        result["error_code"] = error_code
    return result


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
