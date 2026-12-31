from __future__ import annotations

import shutil
import subprocess

import pytest
from PIL import Image, ImageDraw

from android_autopilot.visual_ops import (
    FINGERPRINT_LEN,
    TemporalAnalyzer,
    analyze_video_file,
    compute_luma_stats,
    compute_mad,
    crop_click_roi,
    crop_roi,
    frame_fingerprint,
    parse_roi,
)


def _solid(w: int, h: int, gray: int) -> Image.Image:
    return Image.new("RGB", (w, h), (gray, gray, gray))


def test_frame_fingerprint_and_mad_accuracy():
    black = frame_fingerprint(_solid(200, 400, 0))
    mid = frame_fingerprint(_solid(200, 400, 100))
    white = frame_fingerprint(_solid(200, 400, 255))

    assert len(black) == FINGERPRINT_LEN == 2304
    assert compute_mad(black, black) == 0.0
    assert compute_mad(black, white) == pytest.approx(255.0, abs=0.01)
    assert compute_mad(black, mid) == pytest.approx(100.0, abs=0.01)
    assert compute_mad(mid, white) == pytest.approx(155.0, abs=0.01)

    with pytest.raises(ValueError):
        compute_mad(b"\x00\x01", b"\x00")


def test_luma_stats_uniform_vs_patterned():
    mean_b, std_b = compute_luma_stats(frame_fingerprint(_solid(96, 96, 0)))
    assert mean_b == pytest.approx(0.0, abs=0.01)
    assert std_b == pytest.approx(0.0, abs=0.01)

    mean_w, std_w = compute_luma_stats(frame_fingerprint(_solid(96, 96, 255)))
    assert mean_w == pytest.approx(255.0, abs=0.01)
    assert std_w == pytest.approx(0.0, abs=0.01)

    # Half black, half white -> mean ~ 127.5, std ~ 127.5
    split = Image.new("L", (48, 48), 0)
    for y in range(48):
        for x in range(24, 48):
            split.putpixel((x, y), 255)
    mean_s, std_s = compute_luma_stats(split.tobytes())
    assert mean_s == pytest.approx(127.5, abs=0.1)
    assert std_s == pytest.approx(127.5, abs=0.1)


def test_parse_roi_and_crop_roi_normalized_and_pixel_space():
    assert parse_roi("0.1, 0.2, 0.5, 0.4") == (0.1, 0.2, 0.5, 0.4)
    assert parse_roi("[100,200,300,400]") == (100.0, 200.0, 300.0, 400.0)

    for bad in ("1,2,3", "-0.1,0,0.5,0.5", "0,0,0,0.5", "0,0,0.5,-1", "a,b,c,d"):
        with pytest.raises(ValueError):
            parse_roi(bad)

    # Normalized ROI on 540x1200 image
    img = Image.new("RGB", (540, 1200), (10, 20, 30))
    norm_crop = crop_roi(img, (0.0, 0.5, 0.5, 0.25))
    assert norm_crop.size == (270, 300)

    # Action-space pixel ROI mapped from 1080x2400 -> 540x1200 (0.5x scale)
    px_crop = crop_roi(img, (200, 400, 400, 600), screen_size=(1080, 2400))
    assert px_crop.size == (200, 300)

    # 1:1 when screen_size is None
    px_1to1 = crop_roi(img, (10, 20, 100, 200), screen_size=None)
    assert px_1to1.size == (100, 200)

    # Out-of-bounds clamps cleanly to >= 1x1
    clamped = crop_roi(img, (5000, 5000, 100, 100), screen_size=(1080, 2400))
    assert clamped.width >= 1 and clamped.height >= 1


def test_click_roi_immune_to_background_video_motion_but_detects_button_change():
    # Simulate 1080x2400 device captured at 540x1200 (agent/stream resolution)
    def _make_scene(video_color: tuple[int, int, int], button_color: tuple[int, int, int]) -> Image.Image:
        im = Image.new("RGB", (540, 1200), (245, 245, 245))
        draw = ImageDraw.Draw(im)
        # Top 70% is a live moving video surface
        draw.rectangle([0, 0, 540, 840], fill=video_color)
        # Bottom static CTA button centered at action-space (540, 2100) -> image (270, 1050)
        draw.rectangle([120, 980, 420, 1120], fill=button_color)
        return im

    ref = _make_scene(video_color=(20, 20, 20), button_color=(37, 99, 235))
    # Video frame changes drastically from dark to bright white, button stays static
    fresh_video_moved = _make_scene(video_color=(240, 240, 240), button_color=(37, 99, 235))
    # Popup / page change covers the button area
    fresh_page_changed = _make_scene(video_color=(20, 20, 20), button_color=(250, 250, 250))

    full_mad_video = compute_mad(frame_fingerprint(ref), frame_fingerprint(fresh_video_moved))
    assert full_mad_video > 100.0  # huge full-screen motion

    ref_roi, box = crop_click_roi(ref, 540, 2100, screen_size=(1080, 2400), roi_radius=0.08)
    fresh_roi_video, _ = crop_click_roi(fresh_video_moved, 540, 2100, screen_size=(1080, 2400), roi_radius=0.08)
    fresh_roi_changed, _ = crop_click_roi(fresh_page_changed, 540, 2100, screen_size=(1080, 2400), roi_radius=0.08)

    # Box is centered around (270, 1050) with half = round(540 * 0.08) = 43
    assert box == (227, 1007, 313, 1093)

    roi_mad_video = compute_mad(frame_fingerprint(ref_roi), frame_fingerprint(fresh_roi_video))
    assert roi_mad_video < 0.1  # immune to background video motion!

    roi_mad_changed = compute_mad(frame_fingerprint(ref_roi), frame_fingerprint(fresh_roi_changed))
    assert roi_mad_changed > 100.0  # catches button disappearance / popup!


def test_temporal_analyzer_white_std_guard_prevents_bright_ui_false_positives():
    # Bright white UI page with thin dark text/divider lines: mean > 248, std > 4.0
    bright_ui = Image.new("L", (48, 48), 255)
    # Set ~32 pixels (1.4% of frame) to dark charcoal (0):
    # mean = 255 * (2304 - 32) / 2304 = 251.46 (> 248), std = 255 * sqrt(0.0139 * 0.9861) = 29.85 (> 4.0)
    for x in range(32):
        bright_ui.putpixel((x, 20), 0)
    fp_ui = bright_ui.tobytes()
    mean_ui, std_ui = compute_luma_stats(fp_ui)
    assert mean_ui > 248.0
    assert std_ui > 4.0

    # Pure solid white screen: mean = 255, std = 0
    fp_solid_white = bytes([255] * FINGERPRINT_LEN)

    analyzer = TemporalAnalyzer()
    analyzer.add_frame(fp_ui, 0.0)
    analyzer.add_frame(fp_ui, 100.0)
    summary_clean = analyzer.summary()
    assert summary_clean["white_frame_count"] == 0
    assert summary_clean["anomalies_detected"] is False

    analyzer.add_frame(fp_solid_white, 200.0)
    summary_white = analyzer.summary()
    assert summary_white["white_frame_count"] == 1
    assert summary_white["white_events"][0]["frame"] == 2
    assert summary_white["anomalies_detected"] is True


def test_temporal_analyzer_black_flash_and_rising_edge_transitions():
    fp_scene_a = bytes([80] * FINGERPRINT_LEN)
    fp_scene_b = bytes([180] * FINGERPRINT_LEN)
    fp_black = bytes([5] * FINGERPRINT_LEN)

    analyzer = TemporalAnalyzer()
    # Frames 0, 1: stable scene A
    analyzer.add_frame(fp_scene_a, 0.0)
    analyzer.add_frame(fp_scene_a, 50.0)
    # Frame 2: single-frame black flash
    analyzer.add_frame(fp_black, 100.0)
    # Frames 3, 4: immediately back to scene A -> triggers flash at frame 2
    analyzer.add_frame(fp_scene_a, 150.0)
    analyzer.add_frame(fp_scene_a, 200.0)
    # Frames 5, 6, 7: multi-frame animation ramp from 80 -> 110 -> 145 -> 180 (3 consecutive frames > 8.0 MAD)
    # Rising-edge detection must count this entire ramp as ONE transition!
    analyzer.add_frame(bytes([110] * FINGERPRINT_LEN), 250.0)
    analyzer.add_frame(bytes([145] * FINGERPRINT_LEN), 300.0)
    analyzer.add_frame(fp_scene_b, 350.0)
    # Frame 8: settled on scene B
    analyzer.add_frame(fp_scene_b, 400.0)

    summary = analyzer.summary(analyze_elapsed_ms=12.3)
    assert summary["frames_analyzed"] == 9
    assert summary["duration_ms"] == 400.0
    assert summary["effective_fps"] == 20.0
    assert summary["analyze_elapsed_ms"] == 12.3
    assert summary["black_frame_count"] == 1
    assert summary["black_events"][0]["frame"] == 2
    assert summary["flash_count"] == 1
    assert summary["flash_events"][0]["frame"] == 2
    # Rising edges: frame 2 (A->black) and frame 5 (A->ramp) = 2 transitions (not 5!)
    assert summary["transitions_count"] == 2
    assert [e["frame"] for e in summary["transition_events"]] == [2, 5]
    assert summary["anomalies_detected"] is True


def test_analyze_video_file_missing_ffmpeg_gives_clean_error(monkeypatch, tmp_path):
    dummy = tmp_path / "sample.mp4"
    dummy.write_bytes(b"fake")
    monkeypatch.setattr("android_autopilot.visual_ops.shutil.which", lambda _: None)
    with pytest.raises(RuntimeError, match="ffmpeg is required"):
        analyze_video_file(str(dummy))


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_analyze_video_file_synthetic_mp4_end_to_end(tmp_path):
    """Generate a real synthetic MP4 with gray -> black -> gray -> white -> dark frames and verify analysis."""
    mp4_path = tmp_path / "synthetic.mp4"
    # Build raw 64x64 RGB24 frames (12 fps): 4x gray(120), 1x black(0), 4x gray(120), 1x white(255), 4x gray(60)
    w, h = 64, 64
    seq = [120] * 4 + [0] + [120] * 4 + [255] + [60] * 4
    raw_frames = b"".join(bytes([v, v, v]) * (w * h) for v in seq)

    proc = subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{w}x{h}",
            "-r",
            "12",
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "10",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(mp4_path),
        ],
        input=raw_frames,
        capture_output=True,
        check=True,
    )
    assert proc.returncode == 0
    assert mp4_path.stat().st_size > 0

    res = analyze_video_file(str(mp4_path))
    assert res["ok"] is True
    assert res["frames_analyzed"] == len(seq)
    assert res["black_frame_count"] >= 1
    assert res["white_frame_count"] >= 1
    assert res["flash_count"] >= 1  # single-frame black flash between identical gray(120) blocks
    assert res["transitions_count"] >= 2
    assert res["anomalies_detected"] is True
    assert res["analyze_elapsed_ms"] >= 0.0
