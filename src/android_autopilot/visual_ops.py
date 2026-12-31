from __future__ import annotations

import math
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from PIL import Image

FINGERPRINT_SIZE: tuple[int, int] = (48, 48)
FINGERPRINT_LEN: int = FINGERPRINT_SIZE[0] * FINGERPRINT_SIZE[1]  # 2304


def frame_fingerprint(img: Image.Image) -> bytes:
    """Convert a PIL image to a 48x48 8-bit grayscale fingerprint (2304 raw bytes)."""
    gray = img.convert("L").resize(FINGERPRINT_SIZE, Image.Resampling.BILINEAR)
    return gray.tobytes()


def compute_mad(fp_a: bytes, fp_b: bytes) -> float:
    """Compute exact Mean Absolute Difference (0.0..255.0) between two equal-length byte buffers."""
    if len(fp_a) != len(fp_b):
        raise ValueError(f"Fingerprint length mismatch: {len(fp_a)} vs {len(fp_b)}")
    n = len(fp_a)
    if n == 0:
        raise ValueError("Fingerprints must be non-empty")
    total = sum(abs(a - b) for a, b in zip(fp_a, fp_b))
    return total / float(n)


def compute_luma_stats(fp: bytes) -> tuple[float, float]:
    """Return `(mean_luma, std_luma)` for a grayscale fingerprint buffer."""
    n = len(fp)
    if n == 0:
        return (0.0, 0.0)
    mean = sum(fp) / float(n)
    variance = sum((v - mean) ** 2 for v in fp) / float(n)
    return (mean, math.sqrt(variance))


def parse_roi(roi_str: str) -> tuple[float, float, float, float]:
    """Parse an `x,y,w,h` ROI string and validate non-negative origin and positive width/height."""
    cleaned = (roi_str or "").strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
    parts = [p.strip() for p in cleaned.split(",")]
    if len(parts) != 4 or any(not p for p in parts):
        raise ValueError(f"ROI expects `x,y,w,h`, got {roi_str!r}")
    try:
        x, y, w, h = (float(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"ROI values must be numeric (`x,y,w,h`), got {roi_str!r}") from exc
    if any(math.isnan(v) or math.isinf(v) for v in (x, y, w, h)):
        raise ValueError(f"ROI values must be finite, got {roi_str!r}")
    if x < 0.0 or y < 0.0:
        raise ValueError(f"ROI origin (x, y) must be >= 0, got ({x}, {y})")
    if w <= 0.0 or h <= 0.0:
        raise ValueError(f"ROI width and height must be positive, got ({w}, {h})")
    return (x, y, w, h)


def crop_roi(
    img: Image.Image,
    roi: tuple[float, float, float, float],
    screen_size: Optional[tuple[int, int]] = None,
) -> Image.Image:
    """Crop `img` to `roi = (x, y, w, h)`.

    - If all 4 values are in `[0.0, 1.0]` with `w <= 1.0` and `h <= 1.0` (normalized ROI),
      scales by `(img.width, img.height)`.
    - Otherwise treats `(x, y, w, h)` as action-space pixel coordinates and scales by
      `(img.width / screen_w, img.height / screen_h)` when `screen_size` is provided,
      or 1:1 otherwise.
    - Always clamps cleanly inside image bounds (`>= 1x1`).
    """
    x, y, w, h = roi
    if w <= 0.0 or h <= 0.0:
        raise ValueError(f"ROI width and height must be positive, got ({w}, {h})")
    iw, ih = img.size
    if iw <= 0 or ih <= 0:
        raise ValueError(f"Invalid image size: {img.size}")

    is_normalized = (
        0.0 <= x <= 1.0
        and 0.0 <= y <= 1.0
        and 0.0 < w <= 1.0
        and 0.0 < h <= 1.0
    )
    if is_normalized:
        x1 = int(round(x * iw))
        y1 = int(round(y * ih))
        x2 = int(round((x + w) * iw))
        y2 = int(round((y + h) * ih))
    else:
        if screen_size is not None and screen_size[0] > 0 and screen_size[1] > 0:
            sx = iw / float(screen_size[0])
            sy = ih / float(screen_size[1])
        else:
            sx = 1.0
            sy = 1.0
        x1 = int(round(x * sx))
        y1 = int(round(y * sy))
        x2 = int(round((x + w) * sx))
        y2 = int(round((y + h) * sy))

    x1 = max(0, min(iw - 1, x1))
    y1 = max(0, min(ih - 1, y1))
    x2 = max(x1 + 1, min(iw, x2))
    y2 = max(y1 + 1, min(ih, y2))
    return img.crop((x1, y1, x2, y2))


def crop_click_roi(
    img: Image.Image,
    x: int,
    y: int,
    screen_size: Optional[tuple[int, int]],
    roi_radius: float = 0.08,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Crop a click-centered local ROI around action-space `(x, y)`.

    - Maps `(x, y)` from `screen_size` into `img` pixel space (1:1 if `screen_size` is None).
    - If `roi_radius <= 1.0`, `half = max(16, int(round(min(img.width, img.height) * roi_radius)))`.
    - Otherwise scales pixel radius from `screen_size` into `img` pixel space.
    - Clamps `[x1, y1, x2, y2]` inside image bounds (`>= 1x1`) and returns `(cropped_img, (x1, y1, x2, y2))`.
    """
    iw, ih = img.size
    if iw <= 0 or ih <= 0:
        raise ValueError(f"Invalid image size: {img.size}")
    if roi_radius <= 0.0:
        raise ValueError(f"roi_radius must be positive, got {roi_radius}")

    if screen_size is not None and screen_size[0] > 0 and screen_size[1] > 0:
        sx = iw / float(screen_size[0])
        sy = ih / float(screen_size[1])
    else:
        sx = 1.0
        sy = 1.0

    cx = int(round(x * sx))
    cy = int(round(y * sy))

    if roi_radius <= 1.0:
        half_x = half_y = max(16, int(round(min(iw, ih) * roi_radius)))
    else:
        half_x = max(16, int(round(roi_radius * sx)))
        half_y = max(16, int(round(roi_radius * sy)))

    x1 = max(0, min(iw - 1, cx - half_x))
    y1 = max(0, min(ih - 1, cy - half_y))
    x2 = max(x1 + 1, min(iw, cx + half_x))
    y2 = max(y1 + 1, min(ih, cy + half_y))
    return img.crop((x1, y1, x2, y2)), (x1, y1, x2, y2)


class TemporalAnalyzer:
    """Streaming & batch 48x48 grayscale 0-Token temporal anomaly detector."""

    def __init__(
        self,
        *,
        transition_threshold: float = 8.0,
        flash_return_threshold: float = 2.0,
        flash_jump_threshold: float = 12.0,
        black_luma_threshold: float = 12.0,
        white_luma_threshold: float = 248.0,
        uniform_std_threshold: float = 4.0,
    ) -> None:
        self.transition_threshold = float(transition_threshold)
        self.flash_return_threshold = float(flash_return_threshold)
        self.flash_jump_threshold = float(flash_jump_threshold)
        self.black_luma_threshold = float(black_luma_threshold)
        self.white_luma_threshold = float(white_luma_threshold)
        self.uniform_std_threshold = float(uniform_std_threshold)

        self._count: int = 0
        self._first_ts_ms: Optional[float] = None
        self._last_ts_ms: Optional[float] = None
        self._prev2_fp: Optional[bytes] = None
        self._prev2_ts_ms: float = 0.0
        self._prev1_fp: Optional[bytes] = None
        self._prev1_ts_ms: float = 0.0
        self._prev_mad: float = 0.0

        self.transition_events: list[dict[str, Any]] = []
        self.flash_events: list[dict[str, Any]] = []
        self.black_events: list[dict[str, Any]] = []
        self.white_events: list[dict[str, Any]] = []

    def add_frame(self, fp: bytes, ts_ms: float) -> None:
        """Ingest one 48x48 grayscale fingerprint with its timestamp in milliseconds."""
        idx = self._count
        ts_val = float(ts_ms)
        if self._first_ts_ms is None:
            self._first_ts_ms = ts_val
        self._last_ts_ms = ts_val

        mean_luma, std_luma = compute_luma_stats(fp)
        if mean_luma < self.black_luma_threshold and std_luma < self.uniform_std_threshold:
            self.black_events.append(
                {
                    "frame": idx,
                    "ts_ms": round(ts_val, 1),
                    "mean_luma": round(mean_luma, 2),
                    "std_luma": round(std_luma, 2),
                }
            )
        if mean_luma > self.white_luma_threshold and std_luma < self.uniform_std_threshold:
            self.white_events.append(
                {
                    "frame": idx,
                    "ts_ms": round(ts_val, 1),
                    "mean_luma": round(mean_luma, 2),
                    "std_luma": round(std_luma, 2),
                }
            )

        if self._prev1_fp is not None:
            cur_mad = compute_mad(self._prev1_fp, fp)
            # Rising edge detection: avoids overcounting multi-frame transitions as multiple events
            if self._prev_mad <= self.transition_threshold and cur_mad > self.transition_threshold:
                self.transition_events.append(
                    {
                        "frame": idx,
                        "ts_ms": round(ts_val, 1),
                        "mad": round(cur_mad, 2),
                    }
                )

            # Single-frame flash: frame i-1 jumped away and frame i returned to frame i-2
            if self._prev2_fp is not None:
                return_mad = compute_mad(self._prev2_fp, fp)
                if return_mad < self.flash_return_threshold and cur_mad > self.flash_jump_threshold:
                    self.flash_events.append(
                        {
                            "frame": idx - 1,
                            "ts_ms": round(self._prev1_ts_ms, 1),
                            "jump_mad": round(cur_mad, 2),
                            "return_mad": round(return_mad, 2),
                        }
                    )

            self._prev_mad = cur_mad

        self._prev2_fp = self._prev1_fp
        self._prev2_ts_ms = self._prev1_ts_ms
        self._prev1_fp = fp
        self._prev1_ts_ms = ts_val
        self._count += 1

    def summary(self, analyze_elapsed_ms: Optional[float] = None) -> dict[str, Any]:
        """Return structured JSON summary of analyzed frames and detected anomalies."""
        if self._count >= 2 and self._first_ts_ms is not None and self._last_ts_ms is not None:
            duration_ms = max(0.0, self._last_ts_ms - self._first_ts_ms)
            effective_fps = round((self._count - 1) / (duration_ms / 1000.0), 2) if duration_ms > 0 else 0.0
        else:
            duration_ms = 0.0
            effective_fps = 0.0

        flash_count = len(self.flash_events)
        black_count = len(self.black_events)
        white_count = len(self.white_events)

        return {
            "frames_analyzed": self._count,
            "duration_ms": round(duration_ms, 1),
            "effective_fps": effective_fps,
            "analyze_elapsed_ms": round(analyze_elapsed_ms, 1) if analyze_elapsed_ms is not None else None,
            "transitions_count": len(self.transition_events),
            "transition_events": list(self.transition_events),
            "flash_count": flash_count,
            "flash_events": list(self.flash_events),
            "black_frame_count": black_count,
            "black_events": list(self.black_events),
            "white_frame_count": white_count,
            "white_events": list(self.white_events),
            "anomalies_detected": bool(flash_count or black_count or white_count),
        }


def _probe_video_fps(video_path: str) -> float:
    """Return video frame rate via ffprobe if available, falling back to 15.0 fps."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 15.0
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=avg_frame_rate,r_frame_rate",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                video_path,
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if res.returncode == 0:
            for line in (res.stdout or "").splitlines():
                raw = line.strip()
                if not raw or raw in ("0/0", "N/A"):
                    continue
                if "/" in raw:
                    num_s, den_s = raw.split("/", 1)
                    num, den = float(num_s), float(den_s)
                    if den > 0 and num > 0:
                        return num / den
                else:
                    val = float(raw)
                    if val > 0:
                        return val
    except Exception:
        pass
    return 15.0


def analyze_video_file(
    video_path: str,
    *,
    transition_threshold: float = 8.0,
    flash_return_threshold: float = 2.0,
    flash_jump_threshold: float = 12.0,
) -> dict[str, Any]:
    """Decode a video file into 48x48 grayscale frames via ffmpeg and run TemporalAnalyzer."""
    path = Path(video_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "ffmpeg is required to analyze video files offline. "
            "Install ffmpeg (e.g. `brew install ffmpeg` on macOS or `apt install ffmpeg` on Linux)."
        )

    t0 = time.perf_counter()
    fps = _probe_video_fps(str(path))
    frame_step_ms = 1000.0 / fps if fps > 0 else (1000.0 / 15.0)

    analyzer = TemporalAnalyzer(
        transition_threshold=transition_threshold,
        flash_return_threshold=flash_return_threshold,
        flash_jump_threshold=flash_jump_threshold,
    )

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(path),
        "-vf",
        f"scale={FINGERPRINT_SIZE[0]}:{FINGERPRINT_SIZE[1]},format=gray",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    frame_idx = 0
    buf = bytearray()
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(FINGERPRINT_LEN * 16)
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= FINGERPRINT_LEN:
                fp = bytes(buf[:FINGERPRINT_LEN])
                del buf[:FINGERPRINT_LEN]
                analyzer.add_frame(fp, frame_idx * frame_step_ms)
                frame_idx += 1
        stderr_data = proc.stderr.read() if proc.stderr is not None else b""
        ret = proc.wait(timeout=30.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    if ret != 0:
        err_text = stderr_data.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg failed while analyzing {path} (exit {ret}): {err_text or 'unknown error'}")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    result = analyzer.summary(analyze_elapsed_ms=elapsed_ms)
    return {
        "ok": True,
        "path": str(path),
        **result,
    }
