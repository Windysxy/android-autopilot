from __future__ import annotations

from unittest.mock import MagicMock

from PIL import Image

from android_autopilot.actions import (
    _candidate_selectors,
    perform_click,
    perform_swipe,
    perform_type,
)
from android_autopilot.device import (
    _ORIGINAL_IME_MEM,
    invalidate_u2,
    record_original_ime,
    restore_original_ime,
    set_cached_window_size,
)
from android_autopilot.diagnostics import detect_partial_opaque_ui
from android_autopilot.inspect import parse_wm_size_output
from android_autopilot.ui_tree import (
    UiElement,
    compute_tree_quality,
    find_clickable_ancestor_bounds,
    parse_hierarchy_with_meta,
)
from android_autopilot.vision import _annotate_som, observe_screen


# ---------------------------------------------------------------------------
# P0-1: Aggregated label fidelity & universal --label selector
# ---------------------------------------------------------------------------
def test_p0_1_desc_only_child_does_not_masquerade_as_text():
    xml = """<?xml version='1.0' encoding='UTF-8'?>
    <hierarchy rotation="0">
      <node text="" content-desc="" resource-id="pkg:id/row_a" class="android.widget.LinearLayout"
            package="pkg" clickable="true" enabled="true" bounds="[0,200][1080,340]">
        <node text="" content-desc="设置项A" resource-id="" class="android.view.View"
              package="pkg" clickable="false" enabled="true" bounds="[40,220][500,320]" />
      </node>
    </hierarchy>
    """
    elements, _ = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(1080, 2340))
    assert len(elements) == 1
    row = elements[0]
    assert row.text == ""
    assert row.content_desc == "设置项A"
    assert row.label == "设置项A"
    assert row.label_source == "child_desc"
    line = row.format_line()
    assert 'desc="设置项A"' in line
    assert 'text="设置项A"' not in line


def test_p0_1_label_selector_builds_both_text_and_desc():
    calls = []

    class _FakeDev:
        def __call__(self, **kwargs):
            calls.append(kwargs)
            return kwargs

    sels = _candidate_selectors(_FakeDev(), label="设置项A", contains=True)
    assert len(sels) == 2
    assert {"textContains": "设置项A"} in calls
    assert {"descriptionContains": "设置项A"} in calls


# ---------------------------------------------------------------------------
# P0-2: Clickable-first matching & clickable ancestor resolution
# ---------------------------------------------------------------------------
def test_p0_2_find_clickable_ancestor_skips_section_header():
    xml = """<?xml version='1.0' encoding='UTF-8'?>
    <hierarchy rotation="0">
      <node text="" content-desc="" class="android.widget.LinearLayout" clickable="false" enabled="true" bounds="[0,0][1080,2340]">
        <node text="通知" content-desc="" class="android.widget.TextView" clickable="false" enabled="true" bounds="[40,100][300,160]" />
        <node text="" content-desc="" class="android.widget.LinearLayout" clickable="true" enabled="true" bounds="[0,200][1080,360]">
          <node text="通知" content-desc="" class="android.widget.TextView" clickable="false" enabled="true" bounds="[40,240][300,320]" />
        </node>
      </node>
    </hierarchy>
    """
    bounds = find_clickable_ancestor_bounds(xml, text="通知")
    assert bounds == [0, 200, 1080, 360]


# ---------------------------------------------------------------------------
# P0-3: Targeted swipe inside control bounds & custom coordinates
# ---------------------------------------------------------------------------
def test_p0_3_swipe_inside_narrow_date_wheel_column():
    swiped = []

    class _Dev:
        def swipe(self, x1, y1, x2, y2, steps=12, duration=None):
            swiped.append((x1, y1, x2, y2, steps, duration))

        def __call__(self, **kwargs):
            class _Sel:
                info = {"bounds": {"left": 0, "top": 800, "right": 360, "bottom": 1400}}

            return _Sel()

    res = perform_swipe(_Dev(), direction="up", resource_id="wheel_year", scale=0.6)
    assert res["ok"] is True
    x1, y1 = res["from"]
    x2, y2 = res["to"]
    # Strictly inside left column [0..360] (never at screen center 540!)
    assert 30 <= x1 <= 330 and x1 == x2
    assert 860 <= y2 < y1 <= 1340


def test_p0_3_swipe_custom_from_to_coords_and_duration():
    captured = []

    class _Dev:
        def swipe(self, x1, y1, x2, y2, duration=None, steps=None):
            captured.append((x1, y1, x2, y2, duration))

    res = perform_swipe(_Dev(), from_xy=(180, 1200), to_xy=(180, 900), duration_ms=300)
    assert res["direction"] == "custom"
    assert res["from"] == [180, 1200]
    assert res["to"] == [180, 900]
    assert captured == [(180, 1200, 180, 900, 0.3)]


# ---------------------------------------------------------------------------
# P0-4: Off-screen filtering, multi-Fragment occlusion, and SoM disabled skip
# ---------------------------------------------------------------------------
def test_p0_4_filters_offscreen_and_occluded_fragment_ghosts():
    xml = """<?xml version='1.0' encoding='UTF-8'?>
    <hierarchy rotation="0">
      <node text="" content-desc="" class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[0,0][1080,2340]">
        <!-- Older Fragment 1 occluded by Fragment 2 -->
        <node text="" content-desc="" class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[0,0][1080,2340]">
          <node text="旧页面幽灵按钮" content-desc="" class="android.widget.Button" clickable="true" enabled="false" bounds="[100,400][500,520]" />
        </node>
        <!-- Active Fragment 2 covering full screen -->
        <node text="" content-desc="" class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[0,0][1080,2340]">
          <node text="当前页面按钮" content-desc="" class="android.widget.Button" clickable="true" enabled="true" bounds="[100,400][500,520]" />
          <node text="屏外转场节点" content-desc="" class="android.widget.Button" clickable="true" enabled="true" bounds="[1200,400][1800,520]" />
        </node>
      </node>
    </hierarchy>
    """
    elements, meta = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(1080, 2340))
    texts = [e.text for e in elements]
    assert texts == ["当前页面按钮"]
    assert meta["occluded_filtered"] >= 1
    assert meta["offscreen_filtered"] == 1

    # Opt-in flags bring them back when explicitly requested
    all_elems, _ = parse_hierarchy_with_meta(
        xml, interactive_only=True, screen_size=(1080, 2340), include_offscreen=True, include_occluded=True
    )
    assert len(all_elems) == 3


def test_p0_4_som_skips_disabled_elements_by_default():
    base = Image.new("RGB", (200, 200), (255, 255, 255))
    disabled_elem = UiElement(
        index=1, role="button", resource_id="", text="Ghost", content_desc="", package="pkg",
        class_name="Button", bounds=[20, 20, 120, 80], center=[70, 50],
        clickable=True, long_clickable=False, scrollable=False, checkable=False,
        checked=False, editable=False, enabled=False, focused=False,
    )
    out = _annotate_som(base, [disabled_elem], scale_x=1.0, scale_y=1.0, include_disabled=False)
    # Image stays pure white because disabled node was skipped
    assert out.getextrema() == ((255, 255), (255, 255), (255, 255))


# ---------------------------------------------------------------------------
# P1-5: Physical pixel screen_size parsing (One UI Android 17 fix)
# ---------------------------------------------------------------------------
def test_p1_5_parse_wm_size_physical_override_and_rotation():
    assert parse_wm_size_output("Physical size: 1080x2340\n", rotation=0) == (1080, 2340)
    assert parse_wm_size_output("Physical size: 2136x3200\n", rotation=1) == (3200, 2136)
    assert parse_wm_size_output("Physical size: 1080x2400\nOverride size: 1440x3200\n", rotation=0) == (1440, 3200)


# ---------------------------------------------------------------------------
# P1-6: IME record/restore & pure ASCII fast path
# ---------------------------------------------------------------------------
def test_p1_6_ime_record_ignores_adb_keyboard_and_restores(monkeypatch, tmp_path):
    _ORIGINAL_IME_MEM.clear()
    monkeypatch.setattr("android_autopilot.device._ime_state_file", lambda s: tmp_path / f"{s}.ime")
    adb_calls = []

    def _fake_adb(args, serial=None, check=True, timeout=30.0):
        adb_calls.append(args)
        if args[:3] == ["shell", "settings", "get"]:
            return type("R", (), {"returncode": 0, "stdout": "com.samsung.android.honeyboard/.HoneyBoard\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("android_autopilot.device.run_adb", _fake_adb)
    orig = record_original_ime("DEV1")
    assert orig == "com.samsung.android.honeyboard/.HoneyBoard"
    restored = restore_original_ime("DEV1")
    assert restored == "com.samsung.android.honeyboard/.HoneyBoard"
    assert ["shell", "ime", "set", "com.samsung.android.honeyboard/.HoneyBoard"] in adb_calls


def test_p1_6_type_ascii_fast_path_skips_u2_ime(monkeypatch):
    adb_calls = []

    def _fake_adb(args, serial=None, check=True, timeout=30.0):
        adb_calls.append(args)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("android_autopilot.actions.run_adb", _fake_adb)
    dev = MagicMock()
    res = perform_type("DEV1", dev, content="hello world")
    assert res["ascii_fast_path"] is True
    assert ["shell", "input", "text", "hello%sworld"] in adb_calls
    dev.send_keys.assert_not_called()


# ---------------------------------------------------------------------------
# P1-7: Cached window_size + 0.0x fast semantic click skips redundant RPC
# ---------------------------------------------------------------------------
def test_p1_7_click_fast_path_at_zero_anim_skips_second_rpc(monkeypatch):
    invalidate_u2("FAST1")
    set_cached_window_size("FAST1", (1080, 2340))
    monkeypatch.setattr("android_autopilot.actions.get_cached_anim_scale", lambda s: 0.0)
    tapped = []
    monkeypatch.setattr("android_autopilot.actions._adb_tap", lambda s, x, y, long_press=False: tapped.append((x, y)))

    info_calls = []

    class _Sel:
        @property
        def info(self):
            info_calls.append(1)
            return {"clickable": True, "bounds": {"left": 100, "top": 200, "right": 500, "bottom": 300}}

    class _Dev:
        def window_size(self):
            raise AssertionError("Should use cached window_size, not call RPC!")

        def __call__(self, **kwargs):
            return _Sel()

    res = perform_click("FAST1", _Dev(), text="Settings")
    assert res["ok"] is True
    assert tapped == [(300, 250)]
    assert len(info_calls) == 1  # Only 1 RPC total!


# ---------------------------------------------------------------------------
# P2-8: Partial opaque UI detection & adaptive `observe_screen`
# ---------------------------------------------------------------------------
def test_p2_8_detects_anonymous_cards_and_empty_webview():
    anon_elems = [
        UiElement(
            index=i, role="item", resource_id="", text="", content_desc="", package="pkg",
            class_name="View", bounds=[0, i * 100, 1080, (i + 1) * 100], center=[540, i * 100 + 50],
            clickable=True, long_clickable=False, scrollable=False, checkable=False,
            checked=False, editable=False, enabled=True, focused=False,
        )
        for i in range(1, 6)
    ]
    q = compute_tree_quality("<hierarchy/>", anon_elems, screen_size=(1080, 2340))
    assert q["anonymous_clickable_ratio"] == 1.0
    warn = detect_partial_opaque_ui(q)
    assert warn is not None and warn["code"] == "partial_opaque_ui"

    wv_xml = """<hierarchy>
      <node class="android.webkit.WebView" bounds="[0,100][1080,2200]" clickable="true" enabled="true" text="" content-desc="" />
    </hierarchy>"""
    q_wv = compute_tree_quality(wv_xml, [], screen_size=(1080, 2340))
    assert q_wv["empty_hybrid_container"] is True
    assert detect_partial_opaque_ui(q_wv)["code"] == "partial_opaque_ui"


def test_p2_8_observe_screen_adaptive_fallback(monkeypatch, tmp_path):
    clean_xml = """<hierarchy>
      <node class="android.widget.Button" text="保存" resource-id="pkg:id/save"
            clickable="true" enabled="true" bounds="[100,200][400,300]" content-desc="" />
    </hierarchy>"""
    opaque_xml = """<hierarchy>
      <node class="android.webkit.WebView" text="" content-desc=""
            clickable="true" enabled="true" bounds="[0,0][1080,2200]" />
    </hierarchy>"""

    monkeypatch.setattr("android_autopilot.actions.save_tree_cache", lambda *_: None)
    set_cached_window_size("OBS1", (1080, 2340))

    class _Dev:
        def __init__(self, xml: str) -> None:
            self.xml = xml
            self.shot_calls = 0

        def dump_hierarchy(self, compressed: bool = False) -> str:
            return self.xml

        def screenshot(self):
            self.shot_calls += 1
            return Image.new("RGB", (1080, 2340), (240, 240, 240))

    # Clean native UI -> tree only, 0 screenshots!
    d_clean = _Dev(clean_xml)
    r_clean = observe_screen("OBS1", d_clean, output_path=str(tmp_path / "clean.jpg"))
    assert r_clean["mode"] == "tree"
    assert r_clean["snapshot"] is None
    assert d_clean.shot_calls == 0

    # Empty WebView blind spot -> auto-attaches screenshot!
    d_opaque = _Dev(opaque_xml)
    r_opaque = observe_screen("OBS1", d_opaque, output_path=str(tmp_path / "opaque.jpg"))
    assert r_opaque["mode"] == "tree+snap"
    assert r_opaque["snapshot"] is not None
    assert d_opaque.shot_calls == 1


def test_v031_a11y_set_text_inputs_chinese_without_adb_keyboard(monkeypatch):
    class _EditableSel:
        exists = True

        def __init__(self):
            self._text = ""

        def set_text(self, val: str):
            self._text = val

        @property
        def info(self):
            return {"text": self._text, "focused": True, "clickable": True, "bounds": {"left": 0, "top": 0, "right": 500, "bottom": 100}}

    sel = _EditableSel()

    class _Dev:
        def __call__(self, **kwargs):
            return sel

        def send_keys(self, *args, **kwargs):
            raise AssertionError("Should use native Accessibility set_text without AdbKeyboard!")

    res = perform_type("DEV1", _Dev(), content="测试闹钟")
    assert res["ok"] is True
    assert res["a11y_set_text"] is True
    assert sel._text == "测试闹钟"


def test_v031_single_anonymous_splash_triggers_partial_opaque():
    q = {
        "interactive_count": 1,
        "clickable_count": 1,
        "anonymous_clickable_count": 1,
        "anonymous_clickable_ratio": 1.0,
        "empty_hybrid_container": False,
    }
    warn = detect_partial_opaque_ui(q)
    assert warn is not None and warn["code"] == "partial_opaque_ui"


def test_v032_popup_window_not_occluded_by_underlying_activity_window():
    """Top-level <hierarchy> children are Android Windows in TOP-TO-BOTTOM z-order;
    a PopupWindow preceding the full-screen Activity window MUST NOT be occluded.
    """
    xml = """<hierarchy>
      <node class="android.widget.FrameLayout" package="tv.danmaku.bili" bounds="[0,274][2525,2100]" enabled="true">
        <node class="android.widget.LinearLayout" package="tv.danmaku.bili" clickable="true" enabled="true" bounds="[100,400][500,500]">
          <node class="android.widget.TextView" package="tv.danmaku.bili" text="播放多" enabled="true" bounds="[120,420][480,480]" />
        </node>
      </node>
      <node class="android.widget.FrameLayout" package="tv.danmaku.bili" bounds="[0,0][3200,2136]" enabled="true">
        <node class="android.widget.TextView" package="tv.danmaku.bili" text="搜索结果" clickable="true" enabled="true" bounds="[100,600][800,700]" />
      </node>
    </hierarchy>"""
    elems, meta = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(3200, 2136))
    labels = [e.label for e in elems]
    assert "播放多" in labels
    assert meta["occluded_filtered"] == 0


def test_v032_chromium_compositor_view_holder_triggers_partial_opaque():
    """Chromium browsers (Edge/Chrome) render web pages in compositor_view_holder + Web 视图."""
    xml = """<hierarchy>
      <node class="android.widget.FrameLayout" package="com.microsoft.emmx" bounds="[0,0][3200,2136]" enabled="true">
        <node class="android.widget.FrameLayout" resource-id="com.microsoft.emmx:id/compositor_view_holder" bounds="[0,70][3200,2136]" enabled="true">
          <node class="android.widget.FrameLayout" bounds="[0,70][3200,2136]" enabled="true">
            <node class="android.view.SurfaceView" bounds="[0,70][3200,2136]" enabled="true" />
          </node>
          <node class="android.widget.FrameLayout" content-desc="Web 视图" bounds="[0,70][3200,2136]" enabled="true" />
        </node>
        <node class="android.widget.EditText" resource-id="com.microsoft.emmx:id/url_bar" text="github.com" clickable="true" enabled="true" bounds="[400,150][2600,260]" />
      </node>
    </hierarchy>"""
    elems, _ = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(3200, 2136))
    q = compute_tree_quality(xml, elems, screen_size=(3200, 2136))
    assert q["empty_hybrid_container"] is True
    warn = detect_partial_opaque_ui(q)
    assert warn is not None and warn["code"] == "partial_opaque_ui"


def test_v032_a11y_set_text_falls_back_to_unfocused_edittext():
    class _MissingSel:
        exists = False

    class _EditSel:
        exists = True

        def __init__(self):
            self._text = ""

        def set_text(self, val: str):
            self._text = val

        @property
        def info(self):
            return {"text": self._text, "focused": False, "clickable": True}

    edit_sel = _EditSel()

    class _Dev:
        def __call__(self, **kwargs):
            if kwargs == {"classNameMatches": ".*EditText.*"}:
                return edit_sel
            return _MissingSel()

        def send_keys(self, *args, **kwargs):
            raise AssertionError("Should use EditText set_text fallback without AdbKeyboard!")

    res = perform_type("DEV1", _Dev(), content="深色模式")
    assert res["ok"] is True
    assert res["a11y_set_text"] is True
    assert edit_sel._text == "深色模式"


def test_v032_adb_keyboard_install_restricted_returns_actionable_hint(monkeypatch):
    import pytest

    class _MissingSel:
        exists = False

    class _Dev:
        def __call__(self, **kwargs):
            return _MissingSel()

        def send_keys(self, *args, **kwargs):
            raise RuntimeError("INSTALL_FAILED_USER_RESTRICTED: Install canceled by user")

    monkeypatch.setattr("android_autopilot.actions.record_original_ime", lambda *_: "com.xiaomi.type/.MiIME")
    monkeypatch.setattr("android_autopilot.actions.restore_original_ime", lambda *_: True)

    with pytest.raises(RuntimeError, match="adb_keyboard_install_blocked"):
        perform_type("DEV1", _Dev(), content="中文测试")


def test_generalization_surface_detection_is_language_and_id_agnostic():
    """Large uncovered SurfaceView/TextureView triggers partial_opaque_ui regardless of
    app resource-id or system locale (e.g. Japanese placeholder desc, zero Chromium IDs).
    """
    xml_ja = """<hierarchy>
      <node class="android.widget.FrameLayout" package="org.example.browser" bounds="[0,0][1080,2400]" enabled="true">
        <node class="android.view.TextureView" bounds="[0,180][1080,2400]" enabled="true" />
        <node class="android.widget.FrameLayout" content-desc="ウェブビュー" bounds="[0,180][1080,2400]" enabled="true" />
        <node class="android.widget.EditText" text="example.com" clickable="true" enabled="true" bounds="[120,60][960,160]" />
      </node>
    </hierarchy>"""
    elems, _ = parse_hierarchy_with_meta(xml_ja, interactive_only=True, screen_size=(1080, 2400))
    q = compute_tree_quality(xml_ja, elems, screen_size=(1080, 2400))
    assert q["empty_hybrid_container"] is True
    assert q["uncovered_surface_ratio"] >= 0.45


def test_generalization_small_video_surface_or_accessible_webview_not_flagged():
    """A portrait 16:9 video SurfaceView (~25% screen) or an accessible WebView with
    labeled DOM children MUST NOT trigger false partial_opaque_ui warnings.
    """
    xml_portrait_video = """<hierarchy>
      <node class="android.widget.FrameLayout" package="com.example.video" bounds="[0,0][1080,2400]" enabled="true">
        <node class="android.view.SurfaceView" bounds="[0,80][1080,688]" enabled="true" />
        <node class="android.widget.TextView" text="Video Title" clickable="true" enabled="true" bounds="[40,720][1040,860]" />
        <node class="android.widget.TextView" text="Comment 1" clickable="true" enabled="true" bounds="[40,900][1040,1400]" />
      </node>
    </hierarchy>"""
    elems_v, _ = parse_hierarchy_with_meta(xml_portrait_video, interactive_only=True, screen_size=(1080, 2400))
    assert compute_tree_quality(xml_portrait_video, elems_v, screen_size=(1080, 2400))["empty_hybrid_container"] is False

    xml_a11y_wv = """<hierarchy>
      <node class="android.webkit.WebView" bounds="[0,100][1080,2300]" enabled="true">
        <node class="android.view.View" text="Heading" clickable="false" enabled="true" bounds="[40,140][1040,260]" />
        <node class="android.view.View" text="Article Link" clickable="true" enabled="true" bounds="[40,300][1040,420]" />
      </node>
    </hierarchy>"""
    elems_w, _ = parse_hierarchy_with_meta(xml_a11y_wv, interactive_only=True, screen_size=(1080, 2400))
    assert compute_tree_quality(xml_a11y_wv, elems_w, screen_size=(1080, 2400))["empty_hybrid_container"] is False


def test_generalization_transparent_fab_overlay_never_occludes_main_list():
    """A transparent match_parent FrameLayout holding only a FloatingActionButton MUST NOT
    occlude the RecyclerView / main content sibling drawn beneath it.
    """
    xml = """<hierarchy>
      <node class="android.widget.FrameLayout" package="com.example.notes" bounds="[0,0][1080,2400]" enabled="true">
        <node class="androidx.recyclerview.widget.RecyclerView" scrollable="true" enabled="true" bounds="[0,0][1080,2400]">
          <node class="android.widget.TextView" text="Note 1" clickable="true" enabled="true" bounds="[40,200][1040,380]" />
          <node class="android.widget.TextView" text="Note 2" clickable="true" enabled="true" bounds="[40,420][1040,600]" />
          <node class="android.widget.TextView" text="Note 3" clickable="true" enabled="true" bounds="[40,640][1040,820]" />
        </node>
        <node class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[0,0][1080,2400]">
          <node class="android.widget.ImageButton" content-desc="New Note" clickable="true" enabled="true" bounds="[880,2100][1040,2260]" />
        </node>
      </node>
    </hierarchy>"""
    elems, meta = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(1080, 2400))
    labels = [e.label for e in elems]
    assert "Note 1" in labels and "Note 2" in labels and "Note 3" in labels
    assert "New Note" in labels
    assert meta["occluded_filtered"] == 0


def test_generalization_multi_edittext_ambiguity_and_password_masking(monkeypatch):
    """Unfocused multi-EditText forms must not silently guess field #0; password fields
    returning masked bullets must be recognized as successful without double-typing.
    """
    class _MultiEditSel:
        exists = True
        count = 2

        def set_text(self, val: str):
            raise AssertionError("Must not blindly write into EditText #0 when multiple unfocused EditTexts exist!")

    class _MissingSel:
        exists = False
        count = 0

    sent = []

    class _DevMulti:
        def __call__(self, **kwargs):
            if kwargs == {"classNameMatches": ".*EditText.*"}:
                return _MultiEditSel()
            return _MissingSel()

        def send_keys(self, text, clear=False):
            sent.append(text)

    _ORIGINAL_IME_MEM.pop("DEV1", None)
    restored_ime_calls = []
    monkeypatch.setattr("android_autopilot.actions.record_original_ime", lambda *_: "orig/.IME")
    monkeypatch.setattr(
        "android_autopilot.actions.restore_original_ime",
        lambda s: restored_ime_calls.append(s) or "orig/.IME",
    )
    res = perform_type("DEV1", _DevMulti(), content="中文表单")
    assert res["a11y_set_text"] is False
    assert sent == ["中文表单"]
    assert restored_ime_calls == ["DEV1"]
    assert res["ime_restored"] == "orig/.IME"

    # Password field returning masked bullets should succeed via a11y_set_text without calling send_keys
    class _PwdSel:
        exists = True
        count = 1

        def __init__(self):
            self.written = ""

        def set_text(self, val: str):
            self.written = val

        @property
        def info(self):
            return {"text": "•" * len(self.written), "password": True, "focused": True}

    pwd_sel = _PwdSel()

    class _DevPwd:
        def __call__(self, **kwargs):
            if kwargs.get("focused") is True:
                return pwd_sel
            return _MissingSel()

        def send_keys(self, *args, **kwargs):
            raise AssertionError("Password field already accepted set_text; must not double-type!")

    res_pwd = perform_type("DEV1", _DevPwd(), content="密码123")
    assert res_pwd["a11y_set_text"] is True
    assert pwd_sel.written == "密码123"


def test_generalization_empty_layout_slot_siblings_never_occlude_hud():
    """Empty FrameLayout/RelativeLayout overlay slot containers (0 text, clickable=false)
    must NEVER be mistaken for opaque content occluding an active HUD underneath.
    """
    xml = """<hierarchy>
      <node class="android.widget.FrameLayout" package="com.example.player" bounds="[0,0][3200,2100]" enabled="true">
        <node class="android.widget.RelativeLayout" clickable="false" enabled="true" bounds="[0,0][3200,2100]">
          <node class="android.widget.Button" content-desc="Like" clickable="true" enabled="true" bounds="[3050,1100][3180,1220]" />
          <node class="android.widget.Button" content-desc="Comments" clickable="true" enabled="true" bounds="[3050,1300][3180,1420]" />
          <node class="android.widget.TextView" text="@Creator" clickable="true" enabled="true" bounds="[40,1700][400,1800]" />
        </node>
        <node class="android.widget.RelativeLayout" clickable="false" enabled="true" bounds="[0,0][3200,2100]">
          <node class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[0,0][3200,225]" />
          <node class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[0,1072][3200,2100]" />
          <node class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[22,1722][2975,2100]" />
        </node>
      </node>
    </hierarchy>"""
    elems, meta = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(3200, 2136))
    labels = [e.label for e in elems]
    assert "Like" in labels and "Comments" in labels and "@Creator" in labels
    assert meta["occluded_filtered"] == 0


def test_generalization_split_pane_match_parent_wrappers_never_occlude_disjoint_pane():
    """On tablets/foldables, two match_parent sibling wrappers whose real content occupies
    disjoint left vs right panes must NEVER occlude each other's side pane.
    """
    xml = """<hierarchy>
      <node class="android.widget.FrameLayout" package="com.example.split" bounds="[0,0][3200,2100]" enabled="true">
        <!-- Earlier sibling: right-pane comments drawer inside match_parent wrapper -->
        <node class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[0,0][3200,2100]">
          <node class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[2322,0][3200,2100]">
            <node class="androidx.recyclerview.widget.RecyclerView" scrollable="true" enabled="true" bounds="[2322,200][3200,2000]">
              <node class="android.widget.TextView" text="Comment A" clickable="true" enabled="true" bounds="[2360,260][3160,400]" />
              <node class="android.widget.TextView" text="Expand Replies" clickable="true" enabled="true" bounds="[2360,420][2900,500]" />
            </node>
          </node>
        </node>
        <!-- Later sibling: left-pane media feed inside match_parent wrapper -->
        <node class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[0,0][3200,2100]">
          <node class="androidx.viewpager.widget.ViewPager" scrollable="true" enabled="true" bounds="[0,0][2322,2100]">
            <node class="android.widget.Button" text="Play" clickable="true" enabled="true" bounds="[1000,900][1300,1100]" />
          </node>
        </node>
      </node>
    </hierarchy>"""
    elems, _ = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(3200, 2136))
    labels = [e.label for e in elems]
    assert "Comment A" in labels and "Expand Replies" in labels and "Play" in labels


def test_generalization_drawing_order_overrides_xml_sibling_order():
    """When Android exports non-uniform `drawing-order` (e.g. elevation/bringToFront),
    higher drawing-order is ON TOP even if it appears earlier in XML child order.
    """
    xml = """<hierarchy>
      <node class="android.widget.FrameLayout" package="com.example.search" bounds="[0,0][3200,2136]" enabled="true">
        <!-- Listed FIRST in XML, but drawing-order=3 (ON TOP: active filter sheet [0,279][3200,1332]) -->
        <node class="android.widget.FrameLayout" drawing-order="3" clickable="false" enabled="true" bounds="[0,0][3200,2136]">
          <node class="android.widget.ScrollView" scrollable="true" enabled="true" bounds="[0,279][3200,1332]">
            <node class="android.view.View" content-desc="Most Liked" clickable="true" enabled="true" bounds="[1600,360][2380,440]" />
            <node class="android.view.View" content-desc="Apply Filters" clickable="true" enabled="true" bounds="[1600,1200][3160,1300]" />
          </node>
        </node>
        <!-- Listed SECOND in XML, but drawing-order=2 (UNDERNEATH: search header + covered cards) -->
        <node class="android.widget.FrameLayout" drawing-order="2" clickable="false" enabled="true" bounds="[0,0][3200,2136]">
          <node class="android.widget.EditText" text="Search Box" clickable="true" enabled="true" bounds="[100,80][2800,200]" />
          <node class="androidx.recyclerview.widget.RecyclerView" scrollable="true" enabled="true" bounds="[0,280][3200,2136]">
            <node class="android.widget.TextView" text="Covered Card" clickable="true" enabled="true" bounds="[100,400][800,1000]" />
          </node>
        </node>
      </node>
    </hierarchy>"""
    elems, _ = parse_hierarchy_with_meta(xml, interactive_only=True, screen_size=(3200, 2136))
    labels = [e.label for e in elems]
    assert "Most Liked" in labels
    assert "Apply Filters" in labels
    assert "Search Box" in labels
    assert "Covered Card" not in labels
