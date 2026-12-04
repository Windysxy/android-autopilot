from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import uiautomator2 as u2
from PIL import Image, ImageDraw, ImageFont

from .actions import dump_ui_tree
from .diagnostics import is_solid_black_image
from .ui_tree import UiElement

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


def _annotate_som(img: Image.Image, elements: list[UiElement], scale_x: float, scale_y: float) -> Image.Image:
    annotated = img.convert("RGB")
    draw = ImageDraw.Draw(annotated)
    font_size = max(14, min(22, int(annotated.width / 55)))
    font = _load_font(font_size)

    for elem in elements:
        if not (elem.clickable or elem.editable or elem.checkable or elem.long_clickable):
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


def capture_snapshot(
    serial: str,
    d: u2.Device,
    output_path: Optional[str] = None,
    max_width: int = 1080,
    quality: int = 80,
    som: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    img = d.screenshot()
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
    if is_solid_black_image(img):
        warnings.append(
            {
                "code": "secure_flag_or_screen_off",
                "message": "Captured screenshot is completely black.",
                "hint": "Either the screen is asleep (`aap key wakeup`) or the current screen sets FLAG_SECURE (payment/DRM). Try `aap tree` instead.",
            }
        )
    if som:
        elements, tree_warnings = dump_ui_tree(serial, d, interactive_only=False, max_elements=150)
        warnings.extend(tree_warnings)
        img = _annotate_som(img, elements, scale_x=scale_x, scale_y=scale_y)

    if output_path:
        dest = Path(output_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_dir = Path(tempfile.gettempdir()) / "android-autopilot"
        out_dir.mkdir(parents=True, exist_ok=True)
        suffix = "som.jpg" if som else "snap.jpg"
        dest = out_dir / f"{serial}-{int(time.time() * 1000)}-{suffix}"

    if dest.suffix.lower() == ".png":
        img.save(dest, format="PNG", optimize=True)
    else:
        img.convert("RGB").save(dest, format="JPEG", quality=quality, optimize=True)

    return {
        "ok": True,
        "path": str(dest),
        "original_size": [orig_w, orig_h],
        "output_size": [new_w, new_h],
        "som": som,
        "elements_count": len(elements),
        "elements": elements,
        "warnings": warnings,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
