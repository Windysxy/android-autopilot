from __future__ import annotations

import json
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

HYBRID_VIEW_MARKERS = (
    "webview",
    "flutterview",
    "reactrootview",
    "xwalkview",
    "geckoview",
    "ucwebview",
    "tbswebview",
)

HYBRID_ID_MARKERS = (
    "compositor_view_holder",
)

HYBRID_DESC_MARKERS = (
    "web view",
    "web 视图",
    "网页视图",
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


def _collect_occluded_nodes(root: ET.Element, screen_size: Optional[tuple[int, int]]) -> set[int]:
    """Identify nodes inside earlier sibling Fragment/overlay branches completely covered
    by a later full-screen sibling in XML draw order.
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

    def _walk(parent: ET.Element) -> None:
        children = [c for c in list(parent) if c.tag == "node"]
        if len(children) >= 2:
            # Inside a single Android Window/ViewGroup, later siblings are drawn ON TOP of earlier siblings.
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
                        for desc_node in earlier.iter():
                            occluded.add(id(desc_node))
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
                            for desc_node in lower.iter():
                                occluded.add(id(desc_node))
        _walk(win)

    return occluded


def compute_tree_quality(
    xml_content: str,
    elements: list[UiElement],
    screen_size: Optional[tuple[int, int]] = None,
) -> dict[str, Any]:
    interactive = [e for e in elements if e.clickable or e.editable or e.checkable or e.long_clickable]
    clickable = [e for e in elements if e.clickable]
    anonymous_clickable = [
        e for e in clickable if not e.text and not e.content_desc and not e.label and not e.short_id()
    ]
    ratio = round(len(anonymous_clickable) / len(clickable), 3) if clickable else 0.0

    empty_hybrid = False
    if xml_content and xml_content.strip():
        try:
            root = ET.fromstring(xml_content)
            sw, sh = screen_size if (screen_size and screen_size[0] > 0 and screen_size[1] > 0) else (0, 0)
            if sw == 0 or sh == 0:
                for n in root.iter("node"):
                    b = parse_bounds(n.attrib.get("bounds", ""))
                    if b:
                        sw = max(sw, b[2])
                        sh = max(sh, b[3])
            screen_area = max(1, sw * sh)
            for n in root.iter("node"):
                cls = (n.attrib.get("class") or "").lower()
                rid = (n.attrib.get("resource-id") or "").lower()
                desc = (n.attrib.get("content-desc") or "").strip().lower()
                is_hybrid = (
                    any(m in cls for m in HYBRID_VIEW_MARKERS)
                    or any(m in rid for m in HYBRID_ID_MARKERS)
                    or desc in HYBRID_DESC_MARKERS
                )
                if not is_hybrid:
                    continue
                b = parse_bounds(n.attrib.get("bounds", ""))
                if not b:
                    continue
                area = (b[2] - b[0]) * (b[3] - b[1])
                if area / screen_area < 0.40:
                    continue
                labeled_children = 0
                for child in n.iter():
                    if child is n:
                        continue
                    ct = (child.attrib.get("text") or "").strip()
                    cd = (child.attrib.get("content-desc") or "").strip()
                    if ct or (cd and cd.lower() not in HYBRID_DESC_MARKERS):
                        labeled_children += 1
                        if labeled_children > 1:
                            break
                if labeled_children <= 1:
                    empty_hybrid = True
                    break
        except ET.ParseError:
            pass

    return {
        "interactive_count": len(interactive),
        "clickable_count": len(clickable),
        "anonymous_clickable_count": len(anonymous_clickable),
        "anonymous_clickable_ratio": ratio,
        "empty_hybrid_container": empty_hybrid,
    }


def parse_hierarchy_with_meta(
    xml_content: str,
    interactive_only: bool = False,
    include_text: bool = True,
    max_elements: int = 200,
    screen_size: Optional[tuple[int, int]] = None,
    include_offscreen: bool = False,
    include_occluded: bool = False,
) -> tuple[list[UiElement], dict[str, Any]]:
    if not xml_content or not xml_content.strip():
        return [], {"offscreen_filtered": 0, "occluded_filtered": 0}
    root = ET.fromstring(xml_content)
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
) -> list[UiElement]:
    elements, _ = parse_hierarchy_with_meta(
        xml_content,
        interactive_only=interactive_only,
        include_text=include_text,
        max_elements=max_elements,
        screen_size=screen_size,
        include_offscreen=include_offscreen,
        include_occluded=include_occluded,
    )
    return elements


def find_clickable_ancestor_bounds(
    xml_content: str,
    text: Optional[str] = None,
    desc: Optional[str] = None,
    label: Optional[str] = None,
    resource_id: Optional[str] = None,
    contains: bool = False,
) -> Optional[list[int]]:
    """Find the first matching node in XML that is itself clickable or sits inside a clickable ancestor."""
    if not xml_content or not xml_content.strip():
        return None
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        return None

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
            own_clickable = b if (is_click and b) else clickable_ancestor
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


def cache_path_for(serial: str) -> Path:
    safe_serial = re.sub(r"[^A-Za-z0-9_.-]", "_", serial)
    cache_dir = Path(tempfile.gettempdir()) / "android-autopilot"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{safe_serial}-last-tree.json"


def save_tree_cache(serial: str, elements: list[UiElement]) -> Path:
    path = cache_path_for(serial)
    payload = {
        "serial": serial,
        "count": len(elements),
        "elements": [asdict(e) for e in elements],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_tree_cache(serial: str) -> list[UiElement]:
    path = cache_path_for(serial)
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    valid_fields = UiElement.__dataclass_fields__.keys()
    return [UiElement(**{k: v for k, v in item.items() if k in valid_fields}) for item in raw.get("elements", [])]


def find_cached_element(serial: str, index: int) -> Optional[UiElement]:
    for elem in load_tree_cache(serial):
        if elem.index == index:
            return elem
    return None
