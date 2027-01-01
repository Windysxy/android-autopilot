from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

_COLOR_OK = (16, 185, 129)       # emerald
_COLOR_ACTION = (14, 165, 233)   # sky/cyan
_COLOR_BLOCKED = (239, 68, 68)   # red
_COLOR_WARN = (245, 158, 11)     # amber
_COLOR_TEXT = (255, 255, 255)
_COLOR_BANNER_BG = (17, 24, 39)  # slate-900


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


def _probe_video_info(video_path: str, ffmpeg: str) -> tuple[int, int, float]:
    """Return `(width, height, fps)` for `video_path` using ffprobe or ffmpeg stderr fallback."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            res = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height,avg_frame_rate,r_frame_rate",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    video_path,
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if res.returncode == 0 and res.stdout:
                lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
                if len(lines) >= 2:
                    w = int(lines[0])
                    h = int(lines[1])
                    fps = 0.0
                    for raw in lines[2:]:
                        if raw in ("0/0", "N/A"):
                            continue
                        try:
                            if "/" in raw:
                                num_s, den_s = raw.split("/", 1)
                                num, den = float(num_s), float(den_s)
                                if den > 0 and num > 0:
                                    fps = num / den
                                    break
                            else:
                                val = float(raw)
                                if val > 0:
                                    fps = val
                                    break
                        except ValueError:
                            continue
                    if w > 0 and h > 0:
                        return (w, h, fps)
        except Exception:
            pass

    # Fallback: parse `ffmpeg -i` stderr
    try:
        res = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", video_path],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        stderr = res.stderr or ""
        m_dim = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})(?:\b|,|\s)", stderr)
        m_fps = re.search(r"(\d+(?:\.\d+)?)\s*fps", stderr)
        if m_dim:
            w, h = int(m_dim.group(1)), int(m_dim.group(2))
            fps = float(m_fps.group(1)) if m_fps else 0.0
            return (w, h, fps)
    except Exception:
        pass
    return (0, 0, 0.0)


def _normalize_temporal_anomalies(
    temporal_anomalies: Optional[list[dict[str, Any]] | dict[str, Any]],
) -> list[dict[str, Any]]:
    """Accept either a flat list of anomaly dicts or a `TemporalAnalyzer.summary()` dict."""
    if not temporal_anomalies:
        return []
    if isinstance(temporal_anomalies, dict):
        items: list[dict[str, Any]] = []
        for kind, key in (
            ("flash", "flash_events"),
            ("black", "black_events"),
            ("white", "white_events"),
        ):
            for ev in temporal_anomalies.get(key) or []:
                if isinstance(ev, dict):
                    merged = dict(ev)
                    merged.setdefault("type", kind)
                    items.append(merged)
        return items

    out: list[dict[str, Any]] = []
    for ev in temporal_anomalies:
        if isinstance(ev, dict):
            out.append(dict(ev))
    return out


def _resolve_scale(
    vid_w: int,
    vid_h: int,
    screen_size: Optional[tuple[int, int]],
) -> tuple[float, float]:
    if not screen_size or screen_size[0] <= 0 or screen_size[1] <= 0:
        return (1.0, 1.0)
    sw, sh = int(screen_size[0]), int(screen_size[1])
    if vid_w != vid_h and sw != sh and (vid_w > vid_h) != (sw > sh):
        sw, sh = sh, sw
    return (vid_w / float(sw), vid_h / float(sh))


def _scale_box(
    box: Any,
    vid_w: int,
    vid_h: int,
    sx: float,
    sy: float,
) -> Optional[tuple[int, int, int, int]]:
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return None
    try:
        a, b, c, d = (float(v) for v in box)
    except (TypeError, ValueError):
        return None

    # Handle normalized [x, y, w, h] or [x1, y1, x2, y2] in [0, 1]
    if 0.0 <= a <= 1.0 and 0.0 <= b <= 1.0 and 0.0 < c <= 1.0 and 0.0 < d <= 1.0:
        if c > a and d > b and (a + c > 1.0 or b + d > 1.0):
            x1, y1, x2, y2 = a * vid_w, b * vid_h, c * vid_w, d * vid_h
        else:
            x1, y1, x2, y2 = a * vid_w, b * vid_h, (a + c) * vid_w, (b + d) * vid_h
    else:
        x1, y1, x2, y2 = a * sx, b * sy, c * sx, d * sy

    ix1 = max(0, min(vid_w - 1, int(round(min(x1, x2)))))
    iy1 = max(0, min(vid_h - 1, int(round(min(y1, y2)))))
    ix2 = max(ix1 + 1, min(vid_w - 1, int(round(max(x1, x2)))))
    iy2 = max(iy1 + 1, min(vid_h - 1, int(round(max(y1, y2)))))
    return (ix1, iy1, ix2, iy2)


def _scale_point(
    pt: Any,
    vid_w: int,
    vid_h: int,
    sx: float,
    sy: float,
) -> Optional[tuple[int, int]]:
    if not isinstance(pt, (list, tuple)) or len(pt) != 2:
        return None
    try:
        px, py = float(pt[0]), float(pt[1])
    except (TypeError, ValueError):
        return None
    ix = max(0, min(vid_w - 1, int(round(px * sx))))
    iy = max(0, min(vid_h - 1, int(round(py * sy))))
    return (ix, iy)


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    bg_color: tuple[int, int, int],
    font: ImageFont.ImageFont,
    vid_w: int,
    vid_h: int,
    *,
    align_right: bool = False,
) -> tuple[int, int, int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x, pad_y = 6, 3
    pw = tw + pad_x * 2
    ph = th + pad_y * 2
    if align_right:
        bx1 = max(2, min(vid_w - pw - 2, x - pw))
    else:
        bx1 = max(2, min(vid_w - pw - 2, x))
    by1 = max(2, min(vid_h - ph - 2, y))
    bx2 = bx1 + pw
    by2 = by1 + ph
    draw.rectangle([bx1, by1, bx2, by2], fill=bg_color)
    draw.text((bx1 + pad_x, by1 + pad_y - bbox[1]), text, fill=_COLOR_TEXT, font=font)
    return (bx1, by1, bx2, by2)


def _is_blocked_event(ev: dict[str, Any]) -> bool:
    status = str(ev.get("status") or "").lower()
    err = str(ev.get("error_code") or "").lower()
    return (
        status in ("blocked", "error", "failed", "guard_roi_changed", "guard_fg_app_changed")
        or "guard_" in err
        or bool(ev.get("blocked"))
    )


def _draw_frame_overlays(
    img: Image.Image,
    active_events: list[tuple[dict[str, Any], float]],
    active_anomalies: list[tuple[dict[str, Any], bool]],
    sx: float,
    sy: float,
    font_small: ImageFont.ImageFont,
    font_banner: ImageFont.ImageFont,
) -> Image.Image:
    draw = ImageDraw.Draw(img)
    vid_w, vid_h = img.size
    min_dim = min(vid_w, vid_h)

    banner_parts: list[str] = []
    banner_color = _COLOR_BANNER_BG

    for ev, progress in active_events:
        blocked = _is_blocked_event(ev)
        cmd = str(ev.get("cmd") or "action").upper()
        status = str(ev.get("status") or ("blocked" if blocked else "ok"))
        err_code = str(ev.get("error_code") or "")
        label = str(ev.get("label") or "").strip()
        index = ev.get("index")
        accent = _COLOR_BLOCKED if blocked else _COLOR_ACTION

        # 1. Target bounding box + #N pill badge
        bounds_box = _scale_box(ev.get("bounds"), vid_w, vid_h, sx, sy)
        if bounds_box is not None:
            bx1, by1, bx2, by2 = bounds_box
            draw.rectangle([bx1, by1, bx2, by2], outline=accent, width=2)
            tag_parts: list[str] = []
            if index is not None:
                tag_parts.append(f"#{index}")
            if label:
                tag_parts.append(label[:18])
            elif not tag_parts:
                tag_parts.append(cmd)
            tag = " ".join(tag_parts)
            badge_y = by1 - 20 if by1 >= 22 else by1 + 2
            _draw_pill(draw, bx1, badge_y, tag, accent, font_small, vid_w, vid_h)

        # 2. Guard ROI red box (highlighted on guard_roi_changed)
        guard_box = _scale_box(ev.get("guard_roi"), vid_w, vid_h, sx, sy)
        if guard_box is not None:
            gx1, gy1, gx2, gy2 = guard_box
            roi_changed = (
                err_code == "guard_roi_changed"
                or str(ev.get("status") or "").lower() == "guard_roi_changed"
                or blocked
            )
            g_color = _COLOR_BLOCKED if roi_changed else _COLOR_WARN
            g_width = 3 if roi_changed else 2
            draw.rectangle([gx1, gy1, gx2, gy2], outline=g_color, width=g_width)
            g_label = "GUARD ROI CHANGED" if roi_changed else "GUARD ROI"
            _draw_pill(draw, gx1, max(2, gy1 - 20), g_label, g_color, font_small, vid_w, vid_h)

        # 3. Swipe trajectory or expanding click ripple
        from_pt = _scale_point(ev.get("from_xy"), vid_w, vid_h, sx, sy)
        to_pt = _scale_point(ev.get("to_xy"), vid_w, vid_h, sx, sy)
        if from_pt is not None and to_pt is not None:
            draw.line([from_pt, to_pt], fill=accent, width=3)
            cur_x = int(round(from_pt[0] + (to_pt[0] - from_pt[0]) * progress))
            cur_y = int(round(from_pt[1] + (to_pt[1] - from_pt[1]) * progress))
            r_dot = max(5, int(min_dim * 0.018))
            draw.ellipse(
                [cur_x - r_dot, cur_y - r_dot, cur_x + r_dot, cur_y + r_dot],
                fill=accent,
                outline=_COLOR_TEXT,
                width=2,
            )
        else:
            center = _scale_point(ev.get("xy"), vid_w, vid_h, sx, sy)
            if center is None and bounds_box is not None:
                center = ((bounds_box[0] + bounds_box[2]) // 2, (bounds_box[1] + bounds_box[3]) // 2)
            if center is not None:
                cx, cy = center
                r_inner = max(4, int(min_dim * 0.014))
                r_min = max(8, int(min_dim * 0.025))
                r_max = max(24, int(min_dim * 0.085))
                r_outer = int(round(r_min + progress * (r_max - r_min)))
                r_mid = max(r_inner + 2, int(round(r_outer * 0.62)))
                draw.ellipse(
                    [cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer],
                    outline=accent,
                    width=3,
                )
                draw.ellipse(
                    [cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid],
                    outline=_COLOR_TEXT,
                    width=1,
                )
                draw.ellipse(
                    [cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner],
                    fill=accent,
                )

        # Build concise banner entry
        summary = cmd
        if index is not None:
            summary += f" #{index}"
        if label:
            summary += f" {label[:20]}"
        if err_code:
            summary += f" [{err_code}]"
        elif status:
            summary += f" [{status}]"
        banner_parts.append(summary)
        if blocked:
            banner_color = _COLOR_BLOCKED

    if banner_parts:
        banner_text = " | ".join(banner_parts[:2])
        _draw_pill(draw, 6, 6, banner_text, banner_color, font_banner, vid_w, vid_h)

    # 4. Temporal anomaly badges (top-right)
    if active_anomalies:
        y_cursor = 6
        any_exact = False
        for anom, is_exact in active_anomalies:
            any_exact = any_exact or is_exact
            kind = str(anom.get("type") or "anomaly").upper()
            f_no = anom.get("frame")
            badge_txt = f"{kind} @f{f_no}" if f_no is not None else kind
            color = _COLOR_BLOCKED if kind in ("FLASH", "BLACK") else _COLOR_WARN
            rect = _draw_pill(
                draw,
                vid_w - 6,
                y_cursor,
                badge_txt,
                color,
                font_banner,
                vid_w,
                vid_h,
                align_right=True,
            )
            y_cursor = rect[3] + 4
        if any_exact:
            draw.rectangle([1, 1, vid_w - 2, vid_h - 2], outline=_COLOR_BLOCKED, width=3)

    return img


def annotate_recording(
    raw_mp4: str,
    out_mp4: Optional[str],
    written_frames: list[dict[str, Any]],
    action_events: list[dict[str, Any]],
    temporal_anomalies: Optional[list[dict[str, Any]] | dict[str, Any]] = None,
    fps: int = 15,
    screen_size: Optional[tuple[int, int]] = None,
) -> dict[str, Any]:
    """Offline Pillow + ffmpeg annotator burning action telemetry & temporal anomalies onto MP4.

    Never fails `record stop` destructively: on missing ffmpeg or empty/unreadable input,
    keeps `raw_mp4` intact and returns `{"ok": False, "error": ...}`.
    """
    t0 = time.perf_counter()
    raw_path = Path(raw_mp4).expanduser().resolve()
    if not raw_path.is_file() or raw_path.stat().st_size == 0:
        return {
            "ok": False,
            "error": f"Raw video file is missing or empty: {raw_mp4}",
            "raw_path": str(raw_path),
            "path": str(raw_path),
        }

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return {
            "ok": False,
            "error": "ffmpeg not found in PATH; raw MP4 kept unannotated.",
            "raw_path": str(raw_path),
            "path": str(raw_path),
        }

    vid_w, vid_h, probed_fps = _probe_video_info(str(raw_path), ffmpeg)
    if vid_w <= 0 or vid_h <= 0:
        return {
            "ok": False,
            "error": f"Failed to probe video dimensions for {raw_path}",
            "raw_path": str(raw_path),
            "path": str(raw_path),
        }

    eff_fps = int(fps) if (fps and int(fps) > 0) else (max(1, int(round(probed_fps))) if probed_fps > 0 else 15)
    target_path = Path(out_mp4).expanduser().resolve() if out_mp4 else raw_path
    target_path.parent.mkdir(parents=True, exist_ok=True)

    # Map action events -> written frame indices (~0.45s / ~7 frames at 15fps)
    fid_to_idx: dict[str, int] = {}
    ts_pairs: list[tuple[float, int]] = []
    for wf in written_frames or []:
        if not isinstance(wf, dict):
            continue
        idx = int(wf.get("idx", 0))
        fid = wf.get("frame_id")
        if fid:
            fid_to_idx[str(fid)] = idx
        ts_val = wf.get("ts")
        if ts_val is not None:
            try:
                ts_pairs.append((float(ts_val), idx))
            except (TypeError, ValueError):
                pass
    ts_pairs.sort(key=lambda item: item[0])

    span_frames = max(3, int(round(0.45 * eff_fps)))
    frame_events: dict[int, list[tuple[dict[str, Any], float]]] = {}
    events_mapped = 0

    for ev in action_events or []:
        if not isinstance(ev, dict):
            continue
        matched_idx: Optional[int] = None
        fid = ev.get("frame_id")
        if fid and str(fid) in fid_to_idx:
            matched_idx = fid_to_idx[str(fid)]
        elif ev.get("ts") is not None and ts_pairs:
            try:
                ev_ts = float(ev["ts"])
                matched_idx = min(ts_pairs, key=lambda pair: abs(pair[0] - ev_ts))[1]
            except (TypeError, ValueError):
                matched_idx = None
        elif ev.get("frame") is not None:
            try:
                matched_idx = max(0, int(ev["frame"]))
            except (TypeError, ValueError):
                matched_idx = None
        elif not written_frames:
            matched_idx = 0

        if matched_idx is None:
            continue
        events_mapped += 1
        denom = max(1, span_frames - 1)
        for offset in range(span_frames):
            f_idx = matched_idx + offset
            progress = offset / float(denom)
            frame_events.setdefault(f_idx, []).append((ev, progress))

    # Map temporal anomalies -> frame indices
    anomalies_list = _normalize_temporal_anomalies(temporal_anomalies)
    anom_span = max(2, int(round(0.25 * eff_fps)))
    frame_anomalies: dict[int, list[tuple[dict[str, Any], bool]]] = {}
    anomalies_mapped = 0
    for anom in anomalies_list:
        if anom.get("frame") is None:
            continue
        try:
            a_idx = max(0, int(anom["frame"]))
        except (TypeError, ValueError):
            continue
        anomalies_mapped += 1
        for offset in range(anom_span):
            frame_anomalies.setdefault(a_idx + offset, []).append((anom, offset == 0))

    sx, sy = _resolve_scale(vid_w, vid_h, screen_size)
    font_small = _load_font(max(12, min(18, int(vid_w / 36))))
    font_banner = _load_font(max(13, min(20, int(vid_w / 32))))

    tmp_path = target_path.parent / f".{target_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp.mp4"
    frame_bytes_len = vid_w * vid_h * 3

    dec_cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(raw_path),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    enc_cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{vid_w}x{vid_h}",
        "-r",
        str(eff_fps),
        "-i",
        "pipe:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-y",
        str(tmp_path),
    ]

    dec_proc: Optional[subprocess.Popen[Any]] = None
    enc_proc: Optional[subprocess.Popen[Any]] = None
    total_frames = 0
    annotated_frames = 0

    try:
        dec_proc = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        enc_proc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        assert dec_proc.stdout is not None
        assert enc_proc.stdin is not None

        buf = bytearray()
        while True:
            chunk = dec_proc.stdout.read(max(65536, frame_bytes_len))
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= frame_bytes_len:
                raw_frame = bytes(buf[:frame_bytes_len])
                del buf[:frame_bytes_len]

                evs = frame_events.get(total_frames)
                anoms = frame_anomalies.get(total_frames)
                if evs or anoms:
                    im = Image.frombytes("RGB", (vid_w, vid_h), raw_frame)
                    _draw_frame_overlays(
                        im,
                        evs or [],
                        anoms or [],
                        sx,
                        sy,
                        font_small,
                        font_banner,
                    )
                    enc_proc.stdin.write(im.tobytes())
                    annotated_frames += 1
                else:
                    enc_proc.stdin.write(raw_frame)
                total_frames += 1

        try:
            enc_proc.stdin.close()
        except Exception:
            pass

        dec_err = dec_proc.stderr.read().decode("utf-8", errors="replace").strip() if dec_proc.stderr else ""
        enc_err = enc_proc.stderr.read().decode("utf-8", errors="replace").strip() if enc_proc.stderr else ""
        dec_rc = dec_proc.wait(timeout=30.0)
        enc_rc = enc_proc.wait(timeout=60.0)

        if total_frames == 0:
            return {
                "ok": False,
                "error": f"Decoded 0 frames from {raw_path}",
                "raw_path": str(raw_path),
                "path": str(raw_path),
            }
        if dec_rc != 0 or enc_rc != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            return {
                "ok": False,
                "error": f"ffmpeg annotation failed (dec={dec_rc}, enc={enc_rc}): {enc_err or dec_err or 'unknown error'}",
                "raw_path": str(raw_path),
                "path": str(raw_path),
            }

        os.replace(tmp_path, target_path)
        return {
            "ok": True,
            "raw_path": str(raw_path),
            "path": str(target_path),
            "frames_total": total_frames,
            "frames_annotated": annotated_frames,
            "events_mapped": events_mapped,
            "anomalies_mapped": anomalies_mapped,
            "bytes": target_path.stat().st_size,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "raw_path": str(raw_path),
            "path": str(raw_path),
        }
    finally:
        for p in (dec_proc, enc_proc):
            if p is not None and p.poll() is None:
                try:
                    p.kill()
                    p.wait(timeout=2.0)
                except Exception:
                    pass
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
