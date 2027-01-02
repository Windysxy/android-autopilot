from __future__ import annotations

import collections
import hashlib
import inspect
import itertools
import json
import math
import os
import re
import socket
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from .entrypoint import normalize_session_name

DEFAULT_DUMP_TIMEOUT: float = 6.0


class HierarchyTimeoutError(TimeoutError):
    """Raised when UI hierarchy dump exceeds the bounded timeout."""

    def __init__(self, timeout: float, message: Optional[str] = None) -> None:
        self.timeout: float = float(timeout)
        self.code: str = "hierarchy_timeout"
        msg = message or (
            f"UI hierarchy dump timed out after {self.timeout:.1f}s "
            "(likely video, live stream, or high-FPS surface)."
        )
        super().__init__(msg)


def get_default_dump_timeout() -> float:
    """Read default dump timeout from AAP_DUMP_TIMEOUT (positive finite float), else DEFAULT_DUMP_TIMEOUT."""
    raw = (os.environ.get("AAP_DUMP_TIMEOUT") or "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_DUMP_TIMEOUT


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (HierarchyTimeoutError, TimeoutError, socket.timeout)):
        return True
    try:
        from uiautomator2.exceptions import HTTPTimeoutError

        if isinstance(exc, HTTPTimeoutError):
            return True
    except Exception:
        pass
    msg = str(exc).lower()
    return "timed out" in msg or "timeout" in msg


def _is_u2_recoverable_disconnect(exc: BaseException) -> bool:
    """Return True for non-timeout uiautomator2 server crash/disconnect errors eligible for one restart."""
    if _is_timeout_exception(exc):
        return False
    try:
        from uiautomator2.exceptions import HTTPError, UiAutomationNotConnectedError

        return isinstance(exc, (UiAutomationNotConnectedError, HTTPError))
    except Exception:
        return False


def dump_hierarchy_bounded(
    d: Any,
    compressed: bool = False,
    max_depth: Optional[int] = None,
    timeout: Optional[float] = None,
) -> str:
    """Dump Android UI hierarchy XML with a strict upper bound on wait time.

    For real uiautomator2 Device instances, invokes `uiautomator2.core._jsonrpc_call`
    directly to bypass uiautomator2's 300s default HTTP timeout and its automatic
    timeout-triggered restart loop. On genuine non-timeout disconnect/crash errors
    (`UiAutomationNotConnectedError` or non-timeout `HTTPError`), performs at most
    one `stop_uiautomator()` + `start_uiautomator()` recovery and single retry.
    For mock or custom device objects, runs `d.dump_hierarchy(...)` in a daemon thread
    and raises `HierarchyTimeoutError` immediately if it does not finish within `timeout`.
    """
    eff_timeout = get_default_dump_timeout() if timeout is None else float(timeout)
    if not math.isfinite(eff_timeout) or eff_timeout <= 0:
        eff_timeout = get_default_dump_timeout()

    dev = getattr(d, "_dev", None)
    port = getattr(d, "_device_server_port", None)
    if dev is not None and isinstance(port, int) and not isinstance(port, bool):
        import uiautomator2.core as u2_core

        eff_max_depth = max_depth
        if eff_max_depth is None:
            settings = getattr(d, "settings", None)
            if settings is not None:
                try:
                    eff_max_depth = settings["max_depth"]
                except Exception:
                    eff_max_depth = 50
            else:
                eff_max_depth = 50

        def _rpc_once() -> str:
            res = u2_core._jsonrpc_call(
                dev,
                port,
                "dumpWindowHierarchy",
                [compressed, eff_max_depth],
                timeout=eff_timeout,
                print_request=False,
            )
            return "" if res is None else str(res)

        try:
            return _rpc_once()
        except HierarchyTimeoutError:
            raise
        except Exception as exc:
            if _is_timeout_exception(exc):
                raise HierarchyTimeoutError(eff_timeout) from exc
            stop_fn = getattr(d, "stop_uiautomator", None)
            start_fn = getattr(d, "start_uiautomator", None)
            if _is_u2_recoverable_disconnect(exc) and callable(stop_fn) and callable(start_fn):
                try:
                    stop_fn()
                except Exception:
                    pass
                start_fn()
                try:
                    return _rpc_once()
                except HierarchyTimeoutError:
                    raise
                except Exception as retry_exc:
                    if _is_timeout_exception(retry_exc):
                        raise HierarchyTimeoutError(eff_timeout) from retry_exc
                    raise
            raise

    result_box: list[str] = []
    error_box: list[BaseException] = []
    done = threading.Event()

    def _invoke_dump() -> Any:
        fn = d.dump_hierarchy
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kwargs: dict[str, Any] = {}
            if "compressed" in params or has_varkw:
                kwargs["compressed"] = compressed
            if max_depth is not None and ("max_depth" in params or has_varkw):
                kwargs["max_depth"] = max_depth
            return fn(**kwargs)
        except (TypeError, ValueError):
            try:
                return fn(compressed=compressed)
            except TypeError:
                return fn()

    def _worker() -> None:
        try:
            val = _invoke_dump()
            result_box.append("" if val is None else str(val))
        except BaseException as exc:
            error_box.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    if not done.wait(timeout=eff_timeout):
        raise HierarchyTimeoutError(eff_timeout)
    if error_box:
        exc = error_box[0]
        if isinstance(exc, HierarchyTimeoutError):
            raise exc
        if _is_timeout_exception(exc):
            raise HierarchyTimeoutError(eff_timeout) from exc
        raise exc
    return result_box[0] if result_box else ""

BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# Standard Android SDK / cross-platform rendering-surface & hybrid engine classes.
# Purely framework-class based (no app-specific resource-ids or localized strings).
HYBRID_VIEW_MARKERS = (
    "webview",
    "flutterview",
    "reactrootview",
    "xwalkview",
    "geckoview",
    "ucwebview",
    "tbswebview",
    "surfaceview",
    "textureview",
    "glsurfaceview",
)


@dataclass
class UiElement:
    index: int
    role: str
    resource_id: str
    text: str
    content_desc: str
    package: str
    class_name: str
    bounds: list[int]  # [x1, y1, x2, y2]
    center: list[int]  # [cx, cy]
    clickable: bool
    long_clickable: bool
    scrollable: bool
    checkable: bool
    checked: bool
    editable: bool
    enabled: bool
    focused: bool
    label: str = ""
    label_source: str = ""  # "text" | "desc" | "child_text" | "child_desc" | "mixed" | ""

    def short_id(self) -> str:
        if ":id/" in self.resource_id:
            return self.resource_id.split(":id/", 1)[1]
        return self.resource_id

    def display_label(self) -> str:
        return self.label or self.text or self.content_desc or self.short_id()

    def format_line(self) -> str:
        parts = [f"[{self.index}]", self.role]
        sid = self.short_id()
        if sid:
            parts.append(f"id={sid}")
        if self.text:
            clean_text = self.text.replace("\n", " ").strip()
            if len(clean_text) > 60:
                clean_text = clean_text[:57] + "..."
            parts.append(f'text="{clean_text}"')
        if self.content_desc and self.content_desc != self.text:
            clean_desc = self.content_desc.replace("\n", " ").strip()
            if len(clean_desc) > 50:
                clean_desc = clean_desc[:47] + "..."
            parts.append(f'desc="{clean_desc}"')

        flags: list[str] = []
        if self.clickable:
            flags.append("click")
        if self.editable:
            flags.append("edit")
        if self.scrollable:
            flags.append("scroll")
        if self.checkable:
            flags.append("checked" if self.checked else "unchecked")
        if not self.enabled:
            flags.append("disabled")
        if flags:
            parts.append(f"({','.join(flags)})")

        parts.append(f"@{self.center[0]},{self.center[1]}")
        return " ".join(parts)


def parse_bounds(bounds_str: str) -> Optional[list[int]]:
    match = BOUNDS_RE.match(bounds_str or "")
    if not match:
        return None
    x1, y1, x2, y2 = (int(g) for g in match.groups())
    if x2 <= x1 or y2 <= y1:
        return None
    return [x1, y1, x2, y2]


def infer_role(class_name: str, clickable: bool, checkable: bool, editable: bool, scrollable: bool) -> str:
    short = class_name.rsplit(".", 1)[-1] if class_name else ""
    lower = short.lower()
    if editable or "edittext" in lower:
        return "input"
    if checkable or "switch" in lower or "checkbox" in lower or "toggle" in lower or "radiobutton" in lower:
        return "toggle"
    if "button" in lower:
        return "button"
    if "imageview" in lower or "imagebutton" in lower:
        return "icon" if clickable else "image"
    if scrollable or "recyclerview" in lower or "scrollview" in lower or "listview" in lower:
        return "list"
    if "textview" in lower:
        return "button" if clickable else "text"
    if clickable:
        return "item"
    return short.lower() or "view"


def _collect_descendant_labels(node: ET.Element, max_items: int = 3) -> tuple[str, str, str]:
    """Collect descendant text and content-desc separately so desc-only items never masquerade as text."""
    texts: list[str] = []
    descs: list[str] = []
    combined: list[str] = []

    for child in node.iter():
        if child is node:
            continue
        t = (child.attrib.get("text") or "").strip()
        d = (child.attrib.get("content-desc") or "").strip()
        if t and t not in texts:
            texts.append(t)
        if d and d not in descs and d not in texts:
            descs.append(d)
        label = t or d
        if label and label not in combined:
            combined.append(label)
            if len(combined) >= max_items:
                break

    return (
        " · ".join(texts[:max_items]),
        " · ".join(descs[:max_items]),
        " · ".join(combined[:max_items]),
    )


def _rect_contains(outer: list[int], inner: list[int], margin: int = 8) -> bool:
    return (
        inner[0] >= outer[0] - margin
        and inner[1] >= outer[1] - margin
        and inner[2] <= outer[2] + margin
        and inner[3] <= outer[3] + margin
    )


def _is_offscreen(bounds: list[int], screen_size: tuple[int, int]) -> bool:
    sw, sh = screen_size
    if sw <= 0 or sh <= 0:
        return False
    x1, y1, x2, y2 = bounds
    # Completely outside viewport OR center outside visible viewport
    if x2 <= 0 or y2 <= 0 or x1 >= sw or y1 >= sh:
        return True
    cx = (x1 + x2) // 2
    cy = (y1 + y2) // 2
    return not (0 <= cx < sw and 0 <= cy < sh)


def _grid_cells(bounds: list[int], sw: int, sh: int, grid_n: int = 16) -> set[tuple[int, int]]:
    """Map a pixel rectangle onto a coarse grid_n x grid_n viewport occupancy grid."""
    if sw <= 0 or sh <= 0:
        return set()
    x1 = max(0, min(sw, bounds[0]))
    y1 = max(0, min(sh, bounds[1]))
    x2 = max(0, min(sw, bounds[2]))
    y2 = max(0, min(sh, bounds[3]))
    if x2 <= x1 or y2 <= y1:
        return set()
    gx1 = max(0, min(grid_n - 1, int(x1 * grid_n / sw)))
    gy1 = max(0, min(grid_n - 1, int(y1 * grid_n / sh)))
    gx2 = max(0, min(grid_n - 1, int((x2 - 1) * grid_n / sw)))
    gy2 = max(0, min(grid_n - 1, int((y2 - 1) * grid_n / sh)))
    return {(gx, gy) for gx in range(gx1, gx2 + 1) for gy in range(gy1, gy2 + 1)}


def _effective_opaque_rect(
    top_child: ET.Element,
    earlier: ET.Element,
    top_bounds: list[int],
    ref_w: int,
    ref_h: int,
) -> Optional[list[int]]:
    """Compute the actual geometric rectangle occluded by `top_child` over `earlier`.

    Purely geometric/structural (no app-specific heuristics):
    - An explicit touch-blocking full-screen root (`clickable=true`) occludes its full bounds.
    - A non-clickable `match_parent` wrapper (e.g. CoordinatorLayout FAB overlay, empty
      overlay slot container, or split-pane left wrapper whose real UI only occupies half
      the screen) can ONLY occlude the bounding region actually occupied by its real
      content/scrollable/rendering-surface descendants — never empty transparent regions!
    """
    screen_area = max(1, ref_w * ref_h)

    # 1. Explicit touch-blocking root (standard Android pattern on opaque stacked Fragments & modal scrims)
    if top_child.attrib.get("clickable") == "true":
        return top_bounds

    # 2. Compute effective content bounds from real content / scrollable / rendering descendants
    #    (deliberately ignoring empty non-interactive layout slots like empty FrameLayouts).
    eff_x1, eff_y1, eff_x2, eff_y2 = ref_w, ref_h, 0, 0
    has_large_opaque_child = False
    real_content_nodes = 0
    content_cells: set[tuple[int, int]] = set()

    for desc_node in top_child.iter("node"):
        if desc_node is top_child:
            continue
        b = parse_bounds(desc_node.attrib.get("bounds", ""))
        if not b:
            continue
        area_ratio = ((b[2] - b[0]) * (b[3] - b[1])) / screen_area
        cls = (desc_node.attrib.get("class") or "").lower()
        is_large_pane = area_ratio >= 0.40 and (
            desc_node.attrib.get("scrollable") == "true"
            or any(m in cls for m in HYBRID_VIEW_MARKERS)
        )
        has_label = bool((desc_node.attrib.get("text") or "").strip() or (desc_node.attrib.get("content-desc") or "").strip())
        is_interactive = (
            desc_node.attrib.get("clickable") == "true"
            or desc_node.attrib.get("checkable") == "true"
            or "edittext" in cls
        )
        is_visual_leaf = len(list(desc_node)) == 0 and any(
            w in cls for w in ("textview", "imageview", "imagebutton", "button", "switch", "checkbox", "radiobutton")
        )
        if is_large_pane or has_label or is_interactive or is_visual_leaf:
            real_content_nodes += 1
            eff_x1 = min(eff_x1, b[0])
            eff_y1 = min(eff_y1, b[1])
            eff_x2 = max(eff_x2, b[2])
            eff_y2 = max(eff_y2, b[3])
            if is_large_pane:
                has_large_opaque_child = True
            if area_ratio < 0.80:
                content_cells.update(_grid_cells(b, ref_w, ref_h))

    if real_content_nodes == 0 or eff_x2 <= eff_x1 or eff_y2 <= eff_y1:
        return None

    eff_rect = [eff_x1, eff_y1, eff_x2, eff_y2]
    eff_area = max(1, (eff_x2 - eff_x1) * (eff_y2 - eff_y1))
    # Only a genuinely substantial pane (>=40% of screen area, e.g. full-screen Fragment or
    # large split-screen pane) can act as an opaque occluder — a small corner FAB never does.
    if has_large_opaque_child:
        return eff_rect

    # Distributed real content covering >= 30% of viewport indicates a full opaque page
    if len(content_cells) / 256.0 >= 0.30 and eff_area / screen_area >= 0.40:
        return eff_rect

    # If `earlier` has no active enabled interactive nodes outside `top_child`'s occupied cells
    # (e.g. disabled/hidden Fragment behind an active replacement page), occlude the full wrapper.
    uncovered_active = 0
    for e_node in earlier.iter("node"):
        if e_node.attrib.get("enabled", "true") != "true":
            continue
        if e_node.attrib.get("clickable") != "true" and e_node.attrib.get("checkable") != "true":
            continue
        eb = parse_bounds(e_node.attrib.get("bounds", ""))
        if not eb:
            continue
        e_cells = _grid_cells(eb, ref_w, ref_h)
        if e_cells and not e_cells.issubset(content_cells):
            uncovered_active += 1
            break
    if uncovered_active == 0:
        return top_bounds
    return None


def _mark_occluded_within(node: ET.Element, opaque_rect: list[int], occluded: set[int]) -> None:
    """Recursively mark nodes in `node` whose bounds lie inside `opaque_rect` as occluded.

    Using per-node containment (instead of blanket-marking the entire `earlier` wrapper)
    ensures that a split-pane sibling whose real UI occupies [0,0][2322,2100] NEVER
    occludes disjoint side-pane UI sitting at [2322,0][3200,2100]!
    """
    b = parse_bounds(node.attrib.get("bounds", ""))
    if b and _rect_contains(opaque_rect, b):
        for desc_node in node.iter():
            occluded.add(id(desc_node))
        return
    for child in list(node):
        if child.tag == "node":
            _mark_occluded_within(child, opaque_rect, occluded)


def _collect_occluded_nodes(root: ET.Element, screen_size: Optional[tuple[int, int]]) -> set[int]:
    """Identify nodes inside earlier sibling Fragment/overlay branches completely covered
    by a later opaque sibling's actual content region in XML draw order.
    """
    occluded: set[int] = set()

    # Infer reference viewport if screen_size wasn't provided
    ref_w, ref_h = screen_size if (screen_size and screen_size[0] > 0 and screen_size[1] > 0) else (0, 0)
    if ref_w == 0 or ref_h == 0:
        for n in root.iter("node"):
            b = parse_bounds(n.attrib.get("bounds", ""))
            if b:
                ref_w = max(ref_w, b[2])
                ref_h = max(ref_h, b[3])
    if ref_w <= 0 or ref_h <= 0:
        return occluded

    min_cover_w = ref_w * 0.85
    min_cover_h = ref_h * 0.80

    def _sort_by_draw_order(children: list[ET.Element]) -> list[ET.Element]:
        """Order siblings bottom-to-top using Android's official `drawing-order` attribute
        when present and non-uniform (higher drawing-order is drawn ON TOP). Falls back to
        XML sibling order when `drawing-order` is absent or all equal (e.g. all 0).
        """
        orders: list[Optional[int]] = []
        for c in children:
            raw = c.attrib.get("drawing-order")
            try:
                orders.append(int(raw) if raw is not None and raw != "" else None)
            except ValueError:
                orders.append(None)
        present = [o for o in orders if o is not None]
        if len(present) == len(children) and len(set(present)) > 1:
            return [c for _, _, c in sorted(zip(orders, range(len(children)), children), key=lambda t: (t[0], t[1]))]
        return children

    def _walk(parent: ET.Element) -> None:
        raw_children = [c for c in list(parent) if c.tag == "node"]
        children = _sort_by_draw_order(raw_children) if len(raw_children) >= 2 else raw_children
        if len(children) >= 2:
            # Inside a single Android Window/ViewGroup, later siblings (higher drawing-order)
            # are drawn ON TOP of earlier siblings.
            for idx in range(len(children) - 1, 0, -1):
                top_child = children[idx]
                top_bounds = parse_bounds(top_child.attrib.get("bounds", ""))
                if not top_bounds:
                    continue
                if top_child.attrib.get("enabled", "true") != "true":
                    continue
                if len(list(top_child)) == 0:
                    continue
                tw = top_bounds[2] - top_bounds[0]
                th = top_bounds[3] - top_bounds[1]
                if tw < min_cover_w or th < min_cover_h:
                    continue
                for earlier in children[:idx]:
                    eb = parse_bounds(earlier.attrib.get("bounds", ""))
                    if eb and _rect_contains(top_bounds, eb):
                        opaque_rect = _effective_opaque_rect(top_child, earlier, top_bounds, ref_w, ref_h)
                        if opaque_rect is not None:
                            _mark_occluded_within(earlier, opaque_rect, occluded)
        for child in children:
            if id(child) not in occluded:
                _walk(child)

    # IMPORTANT: Direct children of <hierarchy> are separate Android Windows listed in
    # TOP-TO-BOTTOM z-order (e.g. a PopupWindow/Dialog precedes the full-screen Activity
    # window underneath). Never let a later Window occlude an earlier PopupWindow!
    top_windows = [c for c in list(root) if c.tag == "node"]
    for idx, win in enumerate(top_windows):
        if id(win) in occluded:
            continue
        win_bounds = parse_bounds(win.attrib.get("bounds", ""))
        if win_bounds and len(list(win)) > 0:
            ww = win_bounds[2] - win_bounds[0]
            wh = win_bounds[3] - win_bounds[1]
            # If an upper window is itself full-screen (e.g. full-screen modal dialog),
            # it occludes lower windows of the same package behind it.
            if ww >= min_cover_w and wh >= min_cover_h:
                win_pkg = win.attrib.get("package", "")
                for lower in top_windows[idx + 1 :]:
                    if win_pkg and lower.attrib.get("package", "") == win_pkg:
                        lb = parse_bounds(lower.attrib.get("bounds", ""))
                        if lb and _rect_contains(win_bounds, lb):
                            opaque_rect = _effective_opaque_rect(win, lower, win_bounds, ref_w, ref_h)
                            if opaque_rect is not None:
                                _mark_occluded_within(lower, opaque_rect, occluded)
        _walk(win)

    return occluded


def _subtree_has_display_id(node: ET.Element, target_str: str) -> bool:
    for desc in node.iter("node"):
        if desc is node:
            continue
        if (desc.attrib.get("display-id") or "").strip() == target_str:
            return True
    return False


def _filter_xml_root_by_display(root: ET.Element, display_id: Optional[int]) -> int:
    """Prune `<node>` subtrees belonging to other displays in-place before occlusion calculation.

    On Android 11+ (API 30+), `u2.apk` emits `display-id="N"` on `<node>` elements.
    - Nodes with `display-id` present and `!= str(display_id)` are removed (along with their subtree).
    - Nodes without `display-id` (older Android / unit test fixtures) are kept when `display_id == 0`
      or when inherited from an ancestor already matching `display_id`.
    Returns the total number of `<node>` elements pruned.
    """
    if display_id is None:
        return 0
    target_str = str(int(display_id))
    filtered = 0

    def _prune(parent: ET.Element, inherited_match: bool) -> None:
        nonlocal filtered
        for child in list(parent):
            if child.tag != "node":
                continue
            raw_did = (child.attrib.get("display-id") or "").strip()
            if raw_did:
                if raw_did != target_str:
                    filtered += sum(1 for _ in child.iter("node"))
                    parent.remove(child)
                else:
                    _prune(child, True)
            else:
                if inherited_match or target_str == "0":
                    _prune(child, inherited_match)
                elif _subtree_has_display_id(child, target_str):
                    _prune(child, False)
                else:
                    filtered += sum(1 for _ in child.iter("node"))
                    parent.remove(child)

    _prune(root, False)
    return filtered


def compute_tree_quality(
    xml_content: str,
    elements: list[UiElement],
    screen_size: Optional[tuple[int, int]] = None,
    display_id: Optional[int] = None,
) -> dict[str, Any]:
    interactive = [e for e in elements if e.clickable or e.editable or e.checkable or e.long_clickable]
    clickable = [e for e in elements if e.clickable]
    anonymous_clickable = [
        e for e in clickable if not e.text and not e.content_desc and not e.label and not e.short_id()
    ]
    ratio = round(len(anonymous_clickable) / len(clickable), 3) if clickable else 0.0

    empty_hybrid = False
    uncovered_surface_ratio = 0.0
    sw, sh = screen_size if (screen_size and screen_size[0] > 0 and screen_size[1] > 0) else (0, 0)
    unique_labels: set[str] = set()
    parsed_xml = False

    if xml_content and xml_content.strip():
        try:
            root = ET.fromstring(xml_content)
            _filter_xml_root_by_display(root, display_id)
            parsed_xml = True
            if sw == 0 or sh == 0:
                for n in root.iter("node"):
                    b = parse_bounds(n.attrib.get("bounds", ""))
                    if b:
                        sw = max(sw, b[2])
                        sh = max(sh, b[3])
            screen_area = max(1, sw * sh)
            occluded_ids = _collect_occluded_nodes(root, (sw, sh))

            # Build a 16x16 viewport grid of genuine semantic coverage (visible, non-occluded
            # labeled nodes, excluding giant >=45%-screen leaf placeholder containers whose single
            # generic label cannot semantically describe a full viewport — language-agnostic!).
            semantic_cells: set[tuple[int, int]] = set()
            surface_nodes: list[tuple[ET.Element, list[int]]] = []
            for n in root.iter("node"):
                if id(n) in occluded_ids:
                    continue
                b = parse_bounds(n.attrib.get("bounds", ""))
                if not b:
                    continue
                if sw > 0 and sh > 0 and _is_offscreen(b, (sw, sh)):
                    continue
                area_ratio = ((b[2] - b[0]) * (b[3] - b[1])) / screen_area
                cls = (n.attrib.get("class") or "").lower()
                if area_ratio >= 0.45 and any(m in cls for m in HYBRID_VIEW_MARKERS):
                    surface_nodes.append((n, b))
                    continue

                raw_t = (n.attrib.get("text") or "").strip()
                raw_d = (n.attrib.get("content-desc") or "").strip()
                has_label = bool(raw_t or raw_d)
                is_leaf = len(list(n)) == 0
                if has_label and not (is_leaf and area_ratio >= 0.45):
                    semantic_cells.update(_grid_cells(b, sw, sh))
                    pkg = n.attrib.get("package") or ""
                    if pkg != "com.android.systemui":
                        if raw_t:
                            unique_labels.add(raw_t)
                        elif raw_d:
                            unique_labels.add(raw_d)

            for surf_node, sb in surface_nodes:
                # If the hybrid container itself exposes real labeled children (e.g. accessible WebView DOM),
                # skip — it is not opaque.
                labeled_children = 0
                for child in surf_node.iter("node"):
                    if child is surf_node:
                        continue
                    cb = parse_bounds(child.attrib.get("bounds", ""))
                    c_ratio = (((cb[2] - cb[0]) * (cb[3] - cb[1])) / screen_area) if cb else 0.0
                    c_leaf = len(list(child)) == 0
                    if ((child.attrib.get("text") or "").strip() or (child.attrib.get("content-desc") or "").strip()) and not (
                        c_leaf and c_ratio >= 0.45
                    ):
                        labeled_children += 1
                        if labeled_children > 1:
                            break
                if labeled_children > 1:
                    continue

                # Measure how much of this rendering surface is actually uncovered by real semantic UI.
                surf_cells = _grid_cells(sb, sw, sh)
                uncovered = surf_cells - semantic_cells
                cur_ratio = round(len(uncovered) / 256.0, 3)
                if cur_ratio > uncovered_surface_ratio:
                    uncovered_surface_ratio = cur_ratio
                if cur_ratio >= 0.45:
                    empty_hybrid = True
                    break
        except ET.ParseError:
            pass

    if not parsed_xml:
        for e in elements:
            if e.package != "com.android.systemui":
                lbl = (e.text or e.content_desc or "").strip()
                if lbl:
                    unique_labels.add(lbl)

    small_anon_count = 0
    if sw > 0 and sh > 0:
        screen_area = float(sw * sh)
        short_side = float(min(sw, sh))
        for e in anonymous_clickable:
            ew = max(0, e.bounds[2] - e.bounds[0])
            eh = max(0, e.bounds[3] - e.bounds[1])
            if ((ew * eh) / screen_area) <= 0.025 and ew <= short_side * 0.22 and eh <= short_side * 0.22:
                small_anon_count += 1

    return {
        "interactive_count": len(interactive),
        "clickable_count": len(clickable),
        "anonymous_clickable_count": len(anonymous_clickable),
        "anonymous_clickable_ratio": ratio,
        "small_anonymous_clickable_count": small_anon_count,
        "large_anonymous_clickable_count": len(anonymous_clickable) - small_anon_count,
        "labeled_text_count": len(unique_labels),
        "empty_hybrid_container": empty_hybrid,
        "uncovered_surface_ratio": uncovered_surface_ratio,
    }


def parse_hierarchy_with_meta(
    xml_content: str,
    interactive_only: bool = False,
    include_text: bool = True,
    max_elements: int = 200,
    screen_size: Optional[tuple[int, int]] = None,
    include_offscreen: bool = False,
    include_occluded: bool = False,
    display_id: Optional[int] = None,
) -> tuple[list[UiElement], dict[str, Any]]:
    if not xml_content or not xml_content.strip():
        return [], {"offscreen_filtered": 0, "occluded_filtered": 0, "display_filtered": 0}
    root = ET.fromstring(xml_content)
    display_filtered = _filter_xml_root_by_display(root, display_id)
    occluded_ids = set() if include_occluded else _collect_occluded_nodes(root, screen_size)

    elements: list[UiElement] = []
    seen_clickable_bounds: set[tuple[int, int, int, int]] = set()
    offscreen_filtered = 0
    occluded_filtered = 0

    for node in root.iter("node"):
        if id(node) in occluded_ids:
            occluded_filtered += 1
            continue

        attrib = node.attrib
        bounds = parse_bounds(attrib.get("bounds", ""))
        if not bounds:
            continue

        if screen_size and not include_offscreen and _is_offscreen(bounds, screen_size):
            offscreen_filtered += 1
            continue

        clickable = attrib.get("clickable") == "true"
        long_clickable = attrib.get("long-clickable") == "true"
        scrollable = attrib.get("scrollable") == "true"
        checkable = attrib.get("checkable") == "true"
        checked = attrib.get("checked") == "true"
        enabled = attrib.get("enabled", "true") == "true"
        focused = attrib.get("focused") == "true"
        class_name = attrib.get("class", "")
        editable = "EditText" in class_name or attrib.get("editable") == "true"
        resource_id = attrib.get("resource-id", "")
        raw_text = (attrib.get("text") or "").strip()
        raw_desc = (attrib.get("content-desc") or "").strip()
        package = attrib.get("package", "")

        is_interactive = clickable or long_clickable or checkable or editable or scrollable
        has_own_label = bool(raw_text or raw_desc)

        if interactive_only and not is_interactive:
            continue
        if not is_interactive and not (include_text and has_own_label):
            continue

        effective_text = raw_text
        effective_desc = raw_desc
        effective_label = raw_text or raw_desc
        label_source = "text" if raw_text else ("desc" if raw_desc else "")

        # Roll up child labels for clickable containers while preserving text vs content-desc fidelity!
        if clickable and not raw_text and not raw_desc:
            child_text, child_desc, combined = _collect_descendant_labels(node)
            effective_label = combined
            if child_text and child_desc:
                effective_text = child_text
                effective_desc = child_desc
                label_source = "mixed"
            elif child_text:
                effective_text = child_text
                label_source = "child_text"
            elif child_desc:
                # Never fabricate `text="..."` when the label only exists as content-desc!
                effective_desc = child_desc
                label_source = "child_desc"

        if (
            scrollable
            and not clickable
            and not checkable
            and not editable
            and not effective_text
            and not effective_desc
            and not resource_id
        ):
            continue

        bkey = (bounds[0], bounds[1], bounds[2], bounds[3])
        if clickable:
            if bkey in seen_clickable_bounds and not resource_id and not raw_text and not raw_desc:
                continue
            seen_clickable_bounds.add(bkey)

        cx = (bounds[0] + bounds[2]) // 2
        cy = (bounds[1] + bounds[3]) // 2
        role = infer_role(class_name, clickable, checkable, editable, scrollable)

        elements.append(
            UiElement(
                index=len(elements) + 1,
                role=role,
                resource_id=resource_id,
                text=effective_text,
                content_desc=effective_desc,
                package=package,
                class_name=class_name,
                bounds=bounds,
                center=[cx, cy],
                clickable=clickable,
                long_clickable=long_clickable,
                scrollable=scrollable,
                checkable=checkable,
                checked=checked,
                editable=editable,
                enabled=enabled,
                focused=focused,
                label=effective_label,
                label_source=label_source,
            )
        )
        if len(elements) >= max_elements:
            break

    meta = {
        "offscreen_filtered": offscreen_filtered,
        "occluded_filtered": occluded_filtered,
        "display_filtered": display_filtered,
    }
    return elements, meta


def parse_hierarchy_xml(
    xml_content: str,
    interactive_only: bool = False,
    include_text: bool = True,
    max_elements: int = 200,
    screen_size: Optional[tuple[int, int]] = None,
    include_offscreen: bool = False,
    include_occluded: bool = False,
    display_id: Optional[int] = None,
) -> list[UiElement]:
    elements, _ = parse_hierarchy_with_meta(
        xml_content,
        interactive_only=interactive_only,
        include_text=include_text,
        max_elements=max_elements,
        screen_size=screen_size,
        include_offscreen=include_offscreen,
        include_occluded=include_occluded,
        display_id=display_id,
    )
    return elements


def extract_visible_node_signatures(
    xml_content: str,
    exclude_system_ui: bool = True,
    screen_size: Optional[tuple[int, int]] = None,
    display_id: Optional[int] = None,
) -> tuple[str, ...]:
    """Extract ordered, deduplicated signatures of visible semantic nodes in XML.

    Useful for detecting whether a lazy-loaded list (e.g. Jetpack Compose LazyColumn /
    RecyclerView) actually changed visible content after a scroll gesture.
    """
    if not xml_content or not xml_content.strip():
        return ()
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        return ()
    _filter_xml_root_by_display(root, display_id)

    eff_screen: Optional[tuple[int, int]] = (
        screen_size if (screen_size and screen_size[0] > 0 and screen_size[1] > 0) else None
    )
    if eff_screen is None:
        ref_w, ref_h = 0, 0
        for top in list(root):
            if top.tag == "node" and len(list(top)) > 0:
                tb = parse_bounds(top.attrib.get("bounds", ""))
                if tb:
                    ref_w = max(ref_w, tb[2])
                    ref_h = max(ref_h, tb[3])
        if ref_w > 0 and ref_h > 0:
            eff_screen = (ref_w, ref_h)

    seen: set[str] = set()
    signatures: list[str] = []
    for node in root.iter("node"):
        attrib = node.attrib
        if exclude_system_ui and attrib.get("package") == "com.android.systemui":
            continue
        b = parse_bounds(attrib.get("bounds", ""))
        if not b:
            continue
        if b[2] <= 0 or b[3] <= 0:
            continue
        if eff_screen is not None and _is_offscreen(b, eff_screen):
            continue

        res_id = (attrib.get("resource-id") or "").strip()
        text = (attrib.get("text") or "").strip()
        desc = (attrib.get("content-desc") or "").strip()
        if not (res_id or text or desc):
            continue

        cls = (attrib.get("class") or "").strip()
        cls_short = cls.rsplit(".", 1)[-1] if cls else ""
        sig = f"{res_id}|{text}|{desc}|{cls_short}"
        if sig not in seen:
            seen.add(sig)
            signatures.append(sig)

    return tuple(signatures)


def _usable_clickable_bounds(
    bounds: Optional[list[int]],
    screen_w: Optional[int],
    screen_h: Optional[int],
) -> Optional[list[int]]:
    """Validate and optionally clip clickable bounds to the visible viewport."""
    if not bounds:
        return None
    x1, y1, x2, y2 = bounds
    if (x2 - x1) < 4 or (y2 - y1) < 4:
        return None
    if x2 <= 0 or y2 <= 0:
        return None

    if screen_w is not None and screen_h is not None and screen_w > 0 and screen_h > 0:
        if x1 >= screen_w or y1 >= screen_h:
            return None
        cx1 = max(0, min(screen_w, x1))
        cy1 = max(0, min(screen_h, y1))
        cx2 = max(0, min(screen_w, x2))
        cy2 = max(0, min(screen_h, y2))
        if (cx2 - cx1) < 4 or (cy2 - cy1) < 4:
            return None
        return [cx1, cy1, cx2, cy2]
    return [x1, y1, x2, y2]


def find_clickable_ancestor_bounds(
    xml_content: str,
    text: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    resource_id: Optional[str] = None,
    contains: bool = False,
    screen_w: Optional[int] = None,
    screen_h: Optional[int] = None,
    display_id: Optional[int] = None,
) -> Optional[list[int]]:
    """Find the first matching node in XML that is itself clickable or sits inside a usable clickable ancestor."""
    if not xml_content or not xml_content.strip():
        return None
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        return None
    _filter_xml_root_by_display(root, display_id)

    def _matches(val: str, target: str) -> bool:
        return (target in val) if contains else (val == target)

    def _node_matches(attrib: dict[str, str]) -> bool:
        t = (attrib.get("text") or "").strip()
        d = (attrib.get("content-desc") or "").strip()
        rid = attrib.get("resource-id") or ""
        if resource_id is not None:
            if ":id/" in resource_id:
                if rid != resource_id:
                    return False
            elif not rid.endswith(f":id/{resource_id}"):
                return False
        if label is not None:
            if not (_matches(t, label) or _matches(d, label)):
                return False
        if text is not None and not _matches(t, text):
            return False
        if desc is not None and not _matches(d, desc):
            return False
        return True

    def _dfs(node: ET.Element, clickable_ancestor: Optional[list[int]]) -> Optional[list[int]]:
        if node.tag == "node":
            b = parse_bounds(node.attrib.get("bounds", ""))
            is_click = node.attrib.get("clickable") == "true"
            usable_b = _usable_clickable_bounds(b, screen_w, screen_h) if is_click else None
            own_clickable = usable_b if usable_b is not None else clickable_ancestor
            if _node_matches(node.attrib) and own_clickable is not None:
                return own_clickable
            next_anc = own_clickable
        else:
            next_anc = clickable_ancestor

        for child in list(node):
            found = _dfs(child, next_anc)
            if found is not None:
                return found
        return None

    return _dfs(root, None)


_IGNORED_FG_PACKAGES: frozenset[str] = frozenset({
    "com.android.systemui",
    "miui.systemui.plugin",
})
_IME_PKG_SUBSTRINGS: tuple[str, ...] = (
    "inputmethod",
    "gboard",
    "sogou",
    "baidu.input",
    "adbkeyboard",
)
_PKG_SEG_SPLIT_RE = re.compile(r"[._-]+")


def _is_ignored_fg_pkg(pkg: str) -> bool:
    low = (pkg or "").strip().lower()
    if not low:
        return True
    if low in _IGNORED_FG_PACKAGES:
        return True
    if any(tok in low for tok in _IME_PKG_SUBSTRINGS):
        return True
    if "ime" in _PKG_SEG_SPLIT_RE.split(low):
        return True
    return False


def infer_fg_pkg_from_elements(elements: list[UiElement]) -> Optional[str]:
    """Infer dominant foreground package from parsed UI elements with zero ADB calls."""
    counts: collections.Counter[str] = collections.Counter()
    for elem in elements:
        pkg = (elem.package or "").strip()
        if not _is_ignored_fg_pkg(pkg):
            counts[pkg] += 1
    if not counts:
        return None
    return counts.most_common(1)[0][0]


@dataclass
class StateSnapshot:
    state_id: str
    timestamp: float
    serial: str
    session: str
    display_id: int
    fg_pkg: Optional[str]
    screen_size: Optional[tuple[int, int]]
    stream_frame_id: Optional[str]
    pinned_frame: Optional[Any]
    elements: list[UiElement]


_STATE_RING_LOCK = threading.Lock()
_STATE_RING_MAX = 16
_STATE_ID_COUNTER = itertools.count(1)
_STATE_RING: dict[tuple[str, str, int], collections.OrderedDict[str, StateSnapshot]] = {}


def _state_scope(
    serial: str,
    session: Optional[str] = None,
    display_id: int = 0,
) -> tuple[str, str, int]:
    raw_session = session if session is not None else os.environ.get("AAP_SESSION", "")
    norm_session = normalize_session_name(raw_session)
    return (serial, norm_session, int(display_id or 0))


def generate_state_id(
    xml_text: Optional[str] = None,
    elements: Optional[list[UiElement]] = None,
) -> str:
    """Generate a compact monotonic observation state token (`st_<8hex>`)."""
    with _STATE_RING_LOCK:
        seq = next(_STATE_ID_COUNTER)
    h = hashlib.sha1()
    if xml_text is not None:
        h.update(xml_text.encode("utf-8", errors="replace"))
    elif elements:
        sig = "\n".join(
            f"{e.index}|{e.resource_id}|{e.text}|{e.content_desc}|{e.bounds}"
            for e in elements
        )
        h.update(sig.encode("utf-8", errors="replace"))
    h.update(f"|{seq}".encode("ascii"))
    return f"st_{h.hexdigest()[:8]}"


def cache_path_for(
    serial: str,
    session: Optional[str] = None,
    display_id: int = 0,
) -> Path:
    safe_serial = re.sub(r"[^A-Za-z0-9_.-]", "_", serial)
    cache_dir = Path(tempfile.gettempdir()) / "android-autopilot"
    cache_dir.mkdir(parents=True, exist_ok=True)
    raw_session = session if session is not None else os.environ.get("AAP_SESSION", "")
    eff_session = normalize_session_name(raw_session)
    eff_display = int(display_id or 0)
    parts = [safe_serial]
    if eff_session:
        parts.append(eff_session)
    if eff_display != 0:
        parts.append(f"d{eff_display}")
    return cache_dir / f"{'-'.join(parts)}-last-tree.json"


def save_tree_cache(
    serial: str,
    elements: list[UiElement],
    session: Optional[str] = None,
    display_id: int = 0,
    *,
    xml_text: Optional[str] = None,
    fg_pkg: Optional[str] = None,
    screen_size: Optional[tuple[int, int]] = None,
    pinned_frame: Optional[Any] = None,
    state_id: Optional[str] = None,
) -> Path:
    path = cache_path_for(serial, session=session, display_id=display_id)
    scope = _state_scope(serial, session=session, display_id=display_id)
    _, norm_session, eff_display = scope

    eff_fg_pkg = fg_pkg or infer_fg_pkg_from_elements(elements)
    eff_state_id = state_id or generate_state_id(xml_text=xml_text, elements=elements)
    now = time.time()
    stream_frame_id: Optional[str] = getattr(pinned_frame, "frame_id", None) if pinned_frame is not None else None

    eff_screen_size: Optional[tuple[int, int]] = None
    if screen_size is not None and len(screen_size) == 2:
        eff_screen_size = (int(screen_size[0]), int(screen_size[1]))
    elif pinned_frame is not None:
        p_sz = getattr(pinned_frame, "screen_size", None)
        if p_sz is not None and len(p_sz) == 2:
            eff_screen_size = (int(p_sz[0]), int(p_sz[1]))

    payload = {
        "serial": serial,
        "display_id": eff_display,
        "state_id": eff_state_id,
        "timestamp": now,
        "fg_pkg": eff_fg_pkg,
        "screen_size": [eff_screen_size[0], eff_screen_size[1]] if eff_screen_size else None,
        "stream_frame_id": stream_frame_id,
        "count": len(elements),
        "elements": [asdict(e) for e in elements],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    snap = StateSnapshot(
        state_id=eff_state_id,
        timestamp=now,
        serial=serial,
        session=norm_session,
        display_id=eff_display,
        fg_pkg=eff_fg_pkg,
        screen_size=eff_screen_size,
        stream_frame_id=stream_frame_id,
        pinned_frame=pinned_frame,
        elements=list(elements),
    )
    with _STATE_RING_LOCK:
        ring = _STATE_RING.setdefault(scope, collections.OrderedDict())
        ring[eff_state_id] = snap
        ring.move_to_end(eff_state_id)
        while len(ring) > _STATE_RING_MAX:
            ring.popitem(last=False)

    return path


def _parse_elements_from_raw(raw_elements: Any) -> list[UiElement]:
    valid_fields = UiElement.__dataclass_fields__.keys()
    return [
        UiElement(**{k: v for k, v in item.items() if k in valid_fields})
        for item in (raw_elements or [])
        if isinstance(item, dict)
    ]


def _load_disk_state_snapshot(
    serial: str,
    session: Optional[str] = None,
    display_id: int = 0,
) -> Optional[StateSnapshot]:
    path = cache_path_for(serial, session=session, display_id=display_id)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None

    _, norm_session, eff_display = _state_scope(serial, session=session, display_id=display_id)
    elements = _parse_elements_from_raw(raw.get("elements", []))
    raw_sz = raw.get("screen_size")
    screen_size = (
        (int(raw_sz[0]), int(raw_sz[1]))
        if isinstance(raw_sz, (list, tuple)) and len(raw_sz) == 2
        else None
    )
    try:
        ts = float(raw["timestamp"]) if raw.get("timestamp") is not None else path.stat().st_mtime
    except Exception:
        ts = time.time()
    return StateSnapshot(
        state_id=str(raw.get("state_id") or ""),
        timestamp=ts,
        serial=str(raw.get("serial") or serial),
        session=norm_session,
        display_id=int(raw.get("display_id") if raw.get("display_id") is not None else eff_display),
        fg_pkg=raw.get("fg_pkg") or infer_fg_pkg_from_elements(elements),
        screen_size=screen_size,
        stream_frame_id=raw.get("stream_frame_id") or None,
        pinned_frame=None,
        elements=elements,
    )


def get_state_snapshot(
    serial: str,
    state_id: str,
    session: Optional[str] = None,
    display_id: int = 0,
) -> Optional[StateSnapshot]:
    """Look up a specific `StateSnapshot` by `state_id` from `_STATE_RING`, falling back to disk JSON cache."""
    if not state_id:
        return None
    scope = _state_scope(serial, session=session, display_id=display_id)
    with _STATE_RING_LOCK:
        ring = _STATE_RING.get(scope)
        if ring is not None:
            hit = ring.get(state_id)
            if hit is not None:
                return hit
    disk_snap = _load_disk_state_snapshot(serial, session=session, display_id=display_id)
    if disk_snap is not None and disk_snap.state_id == state_id:
        return disk_snap
    return None


def get_latest_state_snapshot(
    serial: str,
    session: Optional[str] = None,
    display_id: int = 0,
) -> Optional[StateSnapshot]:
    """Return the most recent `StateSnapshot` from `_STATE_RING` or disk JSON cache."""
    scope = _state_scope(serial, session=session, display_id=display_id)
    with _STATE_RING_LOCK:
        ring = _STATE_RING.get(scope)
        if ring:
            return next(reversed(ring.values()))
    return _load_disk_state_snapshot(serial, session=session, display_id=display_id)


def clear_state_ring(serial: Optional[str] = None) -> None:
    """Clear in-memory `_STATE_RING` entries (all devices or a specific `serial`)."""
    with _STATE_RING_LOCK:
        if serial is None:
            _STATE_RING.clear()
        else:
            for key in [k for k in _STATE_RING if k[0] == serial]:
                _STATE_RING.pop(key, None)


def load_tree_cache(
    serial: str,
    session: Optional[str] = None,
    display_id: int = 0,
) -> list[UiElement]:
    path = cache_path_for(serial, session=session, display_id=display_id)
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    return _parse_elements_from_raw(raw.get("elements", []))


def find_cached_element(
    serial: str,
    index: int,
    session: Optional[str] = None,
    display_id: int = 0,
) -> Optional[UiElement]:
    for elem in load_tree_cache(serial, session=session, display_id=display_id):
        if elem.index == index:
            return elem
    return None


def find_cached_element_with_state(
    serial: str,
    index: int,
    *,
    state_id: Optional[str] = None,
    session: Optional[str] = None,
    display_id: int = 0,
) -> tuple[Optional[UiElement], Optional[StateSnapshot]]:
    """Find cached element by index, optionally bound to an explicit `state_id` snapshot."""
    if state_id:
        snap = get_state_snapshot(serial, state_id, session=session, display_id=display_id)
        if snap is None:
            return (None, None)
        for elem in snap.elements:
            if elem.index == index:
                return (elem, snap)
        return (None, snap)

    elem = find_cached_element(serial, index, session=session, display_id=display_id)
    snap = get_latest_state_snapshot(serial, session=session, display_id=display_id)
    return (elem, snap)
