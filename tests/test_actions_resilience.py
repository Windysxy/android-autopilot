from __future__ import annotations

import pytest
from click.testing import CliRunner

from android_autopilot.actions import (
    _wait_bounds_stable,
    _wait_input_focused,
    dump_ui_tree,
    scroll_to_element,
)
from android_autopilot.cli import cli


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.now += dt


class _SequenceSelector:
    """Returns a sequence of bounds/errors to simulate stuttering UI transitions."""

    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls = 0

    @property
    def info(self) -> dict:
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        val = self._responses[idx]
        if isinstance(val, Exception):
            raise val
        return val  # type: ignore[return-value]


def _bounds(cx: int, cy: int) -> dict:
    return {"bounds": {"left": cx - 50, "right": cx + 50, "top": cy - 20, "bottom": cy + 20}}


def test_wait_bounds_stable_fast_device_exits_on_first_poll():
    clock = _FakeClock()
    sel = _SequenceSelector([_bounds(500, 300), _bounds(500, 300)])
    cx, cy = _wait_bounds_stable(sel, poll_interval=0.08, max_wait=1.5, sleep_fn=clock.sleep, clock_fn=clock)
    assert (cx, cy) == (500, 300)
    assert sel.calls == 2
    assert pytest.approx(clock.now, abs=1e-6) == 0.08


def test_wait_bounds_stable_ignores_collapsed_zoom_sliver():
    """HyperOS app-open zoom animation reports a 4px-tall collapsed sliver for ~300ms before full layout appears."""
    clock = _FakeClock()
    sliver = {"bounds": {"left": 1533, "right": 1676, "top": 770, "bottom": 774}}
    full = {"bounds": {"left": 758, "right": 2555, "top": 1745, "bottom": 1794}}
    sel = _SequenceSelector([sliver, sliver, sliver, full, full])
    cx, cy = _wait_bounds_stable(sel, poll_interval=0.08, max_wait=1.5, sleep_fn=clock.sleep, clock_fn=clock)
    assert (cx, cy) == ((758 + 2555) // 2, (1745 + 1794) // 2)


def test_wait_bounds_stable_ignores_offscreen_slide_in():
    """Activity slide-in transitions report full-size rects shifted off-screen (e.g. left=3878 on 3200px screen)."""
    clock = _FakeClock()
    offscreen = {"bounds": {"left": 3878, "right": 5868, "top": 256, "bottom": 305}}
    onscreen = {"bounds": {"left": 678, "right": 2668, "top": 256, "bottom": 305}}
    sel = _SequenceSelector([offscreen, offscreen, offscreen, onscreen, onscreen])
    cx, cy = _wait_bounds_stable(
        sel, poll_interval=0.08, max_wait=1.5, screen_size=(3200, 2136), sleep_fn=clock.sleep, clock_fn=clock
    )
    assert (cx, cy) == ((678 + 2668) // 2, (256 + 305) // 2)


def test_wait_bounds_stable_laggy_stuttering_animation_waits_past_320ms():
    clock = _FakeClock()
    # Shifts 6 times (480ms+), then settles at (800, 420) — old 4-iter cap would miss this!
    sel = _SequenceSelector(
        [
            _bounds(100, 100),
            _bounds(220, 160),
            _bounds(350, 210),
            _bounds(490, 280),
            _bounds(620, 340),
            _bounds(740, 390),
            _bounds(800, 420),
            _bounds(801, 420),
            _bounds(801, 420),
        ]
    )
    cx, cy = _wait_bounds_stable(sel, poll_interval=0.08, max_wait=1.5, sleep_fn=clock.sleep, clock_fn=clock)
    assert (cx, cy) == (801, 420)
    assert clock.now > 0.5


def test_wait_bounds_stable_recovers_from_transient_info_error():
    clock = _FakeClock()
    sel = _SequenceSelector(
        [
            _bounds(300, 400),
            RuntimeError("view detached during animation"),
            _bounds(320, 410),
            _bounds(320, 410),
            _bounds(320, 410),
        ]
    )
    cx, cy = _wait_bounds_stable(sel, poll_interval=0.08, max_wait=1.5, sleep_fn=clock.sleep, clock_fn=clock)
    assert (cx, cy) == (320, 410)


class _FocusSelector:
    def __init__(self, focused_after: int) -> None:
        self._focused_after = focused_after
        self.calls = 0

    @property
    def info(self) -> dict:
        self.calls += 1
        return {"focused": self.calls >= self._focused_after}


class _FocusDevice:
    def __init__(self, exists_after: int = 999) -> None:
        self._exists_after = exists_after
        self.calls = 0

    def __call__(self, **kwargs):
        self.calls += 1
        exists = self.calls >= self._exists_after
        return type("_Sel", (), {"exists": exists})()


def test_wait_input_focused_fast_device_immediate():
    clock = _FakeClock()
    sel = _FocusSelector(focused_after=1)
    assert _wait_input_focused(_FocusDevice(), sel=sel, timeout=1.5, sleep_fn=clock.sleep, clock_fn=clock) is True
    assert clock.now == 0.0


def test_wait_input_focused_laggy_device_waits_for_ime():
    clock = _FakeClock()
    sel = _FocusSelector(focused_after=6)  # ~300ms delay
    assert _wait_input_focused(_FocusDevice(), sel=sel, timeout=1.5, sleep_fn=clock.sleep, clock_fn=clock) is True
    assert clock.now >= 0.30


def test_wait_input_focused_graceful_fallback_on_custom_view():
    clock = _FakeClock()
    sel = _FocusSelector(focused_after=999)
    assert _wait_input_focused(_FocusDevice(exists_after=999), sel=sel, timeout=0.3, sleep_fn=clock.sleep, clock_fn=clock) is False


def test_wait_input_focused_recovers_when_trigger_selector_disappears():
    """Clicking a search bar trigger opens a new screen where old `sel.info` raises; global focused check must still run."""
    clock = _FakeClock()
    gone_sel = _SequenceSelector([RuntimeError("UiObjectNotFoundError: search_action_bar gone")])
    assert _wait_input_focused(_FocusDevice(exists_after=2), sel=gone_sel, timeout=1.5, sleep_fn=clock.sleep, clock_fn=clock) is True
    assert clock.now < 0.2


class _FlakyDumpDevice:
    def __init__(self, outcomes: list[object]) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    def dump_hierarchy(self, compressed: bool = False) -> str:
        idx = min(self.calls, len(self._outcomes) - 1)
        self.calls += 1
        val = self._outcomes[idx]
        if isinstance(val, Exception):
            raise val
        return val  # type: ignore[return-value]


def test_dump_ui_tree_recovers_from_transient_rpc_error(monkeypatch):
    monkeypatch.setattr("android_autopilot.actions.time.sleep", lambda _: None)
    monkeypatch.setattr("android_autopilot.actions.save_tree_cache", lambda *_: None)
    xml = '<hierarchy><node text="Settings" clickable="true" bounds="[0,0][200,100]"/></hierarchy>'
    dev = _FlakyDumpDevice([RuntimeError("transient rpc drop"), xml])
    elements, warnings = dump_ui_tree("TESTSERIAL", dev, interactive_only=True, retries=1)
    assert dev.calls == 2
    assert len(elements) == 1
    assert elements[0].text == "Settings"
    assert warnings == []


class _ScrollDevice:
    def __init__(self, xml_pages: list[str], found_on_page: int | None) -> None:
        self._xml_pages = xml_pages
        self._found_on_page = found_on_page
        self.page = 0
        self.swipes = 0

    def window_size(self) -> tuple[int, int]:
        return (1080, 2400)

    def swipe(self, x1, y1, x2, y2, steps=12) -> None:
        self.swipes += 1
        if self.page < len(self._xml_pages) - 1:
            self.page += 1

    def dump_hierarchy(self, compressed: bool = False) -> str:
        return self._xml_pages[self.page]

    def __call__(self, **kwargs):
        dev = self

        class _Sel:
            @property
            def exists(self) -> bool:
                return dev._found_on_page is not None and dev.page == dev._found_on_page

            @property
            def info(self) -> dict:
                if not self.exists:
                    raise RuntimeError("UiObjectNotFoundError")
                return _bounds(500, 1200)

            def click(self) -> None:
                pass

        return _Sel()


def test_scroll_to_element_stops_early_at_end_of_list():
    # Page stays stuck on page 1 after 1 swipe; should stop early after 2 unchanged swipes (< max_swipes=8)
    dev = _ScrollDevice(["<hierarchy><node text='A'/></hierarchy>", "<hierarchy><node text='B'/></hierarchy>"], found_on_page=None)
    with pytest.raises(RuntimeError, match="Reached end of scrollable area"):
        scroll_to_element(dev, text="Missing", max_swipes=8, sleep_fn=lambda _: None)
    assert dev.swipes == 3  # 1st swipe changes A->B, 2nd & 3rd stay B->B => early stop!


def test_scroll_to_element_finds_after_swipes():
    dev = _ScrollDevice(
        [
            "<hierarchy><node text='Page0'/></hierarchy>",
            "<hierarchy><node text='Page1'/></hierarchy>",
            "<hierarchy><node text='Target'/></hierarchy>",
        ],
        found_on_page=2,
    )
    res = scroll_to_element(dev, text="Target", max_swipes=6, click_found=True, sleep_fn=lambda _: None)
    assert res["ok"] is True
    assert res["swipes"] == 2
    assert res["clicked"] is True


def test_cli_slow_and_timeout_scale_options():
    runner = CliRunner()
    res = runner.invoke(cli, ["--help"])
    assert res.exit_code == 0
    assert "--timeout-scale" in res.output
    assert "--slow" in res.output
