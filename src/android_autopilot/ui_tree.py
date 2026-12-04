from __future__ import annotations

import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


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

    def short_id(self) -> str:
        if ":id/" in self.resource_id:
            return self.resource_id.split(":id/", 1)[1]
        return self.resource_id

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


def _collect_descendant_text(node: ET.Element, max_items: int = 3) -> str:
    texts: list[str] = []
    for child in node.iter():
        if child is node:
            continue
        t = (child.attrib.get("text") or "").strip()
        d = (child.attrib.get("content-desc") or "").strip()
        label = t or d
        if label and label not in texts:
            texts.append(label)
            if len(texts) >= max_items:
                break
    return " · ".join(texts)


def parse_hierarchy_xml(
    xml_content: str,
    interactive_only: bool = False,
    include_text: bool = True,
    max_elements: int = 200,
) -> list[UiElement]:
    if not xml_content or not xml_content.strip():
        return []
    root = ET.fromstring(xml_content)
    elements: list[UiElement] = []
    seen_clickable_bounds: set[tuple[int, int, int, int]] = set()

    for node in root.iter("node"):
        attrib = node.attrib
        bounds = parse_bounds(attrib.get("bounds", ""))
        if not bounds:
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
        text = (attrib.get("text") or "").strip()
        content_desc = (attrib.get("content-desc") or "").strip()
        package = attrib.get("package", "")

        is_interactive = clickable or long_clickable or checkable or editable or scrollable
        has_label = bool(text or content_desc)

        if interactive_only and not is_interactive:
            continue
        if not is_interactive and not (include_text and has_label):
            continue

        # For clickable container groups without own text, roll up child labels for readability.
        effective_text = text
        if clickable and not effective_text and not content_desc:
            effective_text = _collect_descendant_text(node)

        # Skip bare non-labeled scrollable containers unless they have an id or no better label.
        if scrollable and not clickable and not checkable and not editable and not effective_text and not content_desc and not resource_id:
            continue

        # Deduplicate exact-overlapping clickable wrappers.
        bkey = (bounds[0], bounds[1], bounds[2], bounds[3])
        if clickable:
            if bkey in seen_clickable_bounds and not resource_id and not text and not content_desc:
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
                content_desc=content_desc,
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
            )
        )
        if len(elements) >= max_elements:
            break

    return elements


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
    return [UiElement(**item) for item in raw.get("elements", [])]


def find_cached_element(serial: str, index: int) -> Optional[UiElement]:
    for elem in load_tree_cache(serial):
        if elem.index == index:
            return elem
    return None
