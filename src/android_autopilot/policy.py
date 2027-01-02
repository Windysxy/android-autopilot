"""Immutable host-side deterministic safety policy for `aap daemon` (Rev 3 NOCA gate).

Pure Python stdlib only — safe to import from any context with zero third-party
dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from typing import Any, Mapping

POLICY_ENV_KEYS = frozenset({"AAP_ALLOW_PKGS", "AAP_READONLY_PKGS", "AAP_BLOCK_LABELS"})

_SUBMIT_KEYS = frozenset(
    {
        "enter",
        "66",
        "160",
        "dpad_center",
        "23",
        "keycode_enter",
        "keycode_numpad_enter",
        "keycode_dpad_center",
    }
)
_ESCAPE_KEYS = frozenset({"back", "4", "keycode_back"})


def is_policy_env_key(key: str) -> bool:
    """Return True if `key` is a host-only daemon policy environment variable."""
    return bool(key) and (key.startswith("AAP_POLICY") or key in POLICY_ENV_KEYS)


def _normalize_str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    elif isinstance(raw, (set, frozenset)):
        items = sorted(str(x) for x in raw)
    else:
        raise ValueError(f"Policy list field must be a list or comma-separated string, got {type(raw).__name__}.")

    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item is None:
            continue
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _merge_str_tuples(base: tuple[str, ...], extra: tuple[str, ...]) -> tuple[str, ...]:
    if not extra:
        return base
    if not base:
        return extra
    out = list(base)
    seen = set(base)
    for item in extra:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off", ""):
            return False
    return default


@dataclass(frozen=True)
class DaemonPolicy:
    """Frozen, immutable safety policy evaluated inside `aap daemon`."""

    allow_pkgs: tuple[str, ...] = ()
    readonly_pkgs: tuple[str, ...] = ()
    block_labels: tuple[str, ...] = ()
    allow_search_input: bool = False
    allow_escape_keys: bool = False
    source: str = ""

    def is_active(self) -> bool:
        return bool(self.allow_pkgs or self.readonly_pkgs or self.block_labels)

    def policy_hash(self) -> str:
        if not self.is_active():
            return ""
        canonical = json.dumps(
            [
                list(self.allow_pkgs),
                list(self.readonly_pkgs),
                list(self.block_labels),
                bool(self.allow_search_input),
                bool(self.allow_escape_keys),
            ],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.is_active(),
            "policy_hash": self.policy_hash(),
            "allow_pkgs": list(self.allow_pkgs),
            "readonly_pkgs": list(self.readonly_pkgs),
            "block_labels": list(self.block_labels),
            "allow_search_input": bool(self.allow_search_input),
            "allow_escape_keys": bool(self.allow_escape_keys),
            "source": self.source,
        }

    def check_pkg_allowed(
        self,
        pkg: str | None,
        *,
        action: str = "click",
        key: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.allow_pkgs:
            return None
        norm_key = (key or "").strip().lower()
        if action == "key" and self.allow_escape_keys and norm_key in _ESCAPE_KEYS:
            return None
        if not pkg or pkg not in self.allow_pkgs:
            return {
                "ok": False,
                "blocked": True,
                "error_code": "blocked_by_pkg_policy",
                "message": f"Package '{pkg}' is not in allow_pkgs policy.",
                "current_app": pkg,
                "allow_pkgs": list(self.allow_pkgs),
            }
        return None

    def check_label_blocked(
        self,
        texts: list[str | None],
        *,
        target_desc: str = "",
    ) -> dict[str, Any] | None:
        if not self.block_labels or not texts:
            return None
        for raw in texts:
            if not raw:
                continue
            text_str = str(raw)
            text_low = text_str.lower()
            for rule in self.block_labels:
                if not rule:
                    continue
                if rule.lower() in text_low:
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "blocked_by_label_policy",
                        "matched_rule": rule,
                        "matched_text": text_str,
                        "message": f"Blocked by label policy rule '{rule}' ({target_desc or text_str}).",
                    }
        return None

    def check_readonly_action(
        self,
        pkg: str | None,
        *,
        action: str,
        enter: bool = False,
        key: str | None = None,
        resource_id: str | None = None,
        texts: list[str | None] | None = None,
    ) -> dict[str, Any] | None:
        if not self.readonly_pkgs or not pkg or pkg not in self.readonly_pkgs:
            return None
        norm_key = (key or "").strip().lower()
        if action == "key" and norm_key in _SUBMIT_KEYS:
            return {
                "ok": False,
                "blocked": True,
                "error_code": "blocked_by_pkg_policy",
                "message": f"Submit key '{key}' blocked in readonly package '{pkg}'.",
                "current_app": pkg,
                "readonly_pkgs": list(self.readonly_pkgs),
            }
        if action == "type":
            if enter:
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "blocked_by_pkg_policy",
                    "message": f"Submitting text with --enter blocked in readonly package '{pkg}'.",
                    "current_app": pkg,
                    "readonly_pkgs": list(self.readonly_pkgs),
                }
            if not self.allow_search_input:
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "blocked_by_pkg_policy",
                    "message": f"Text input blocked in readonly package '{pkg}'.",
                    "current_app": pkg,
                    "readonly_pkgs": list(self.readonly_pkgs),
                }
            if "search" not in (resource_id or "").lower():
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "blocked_by_pkg_policy",
                    "message": (
                        f"Only search inputs allowed in readonly package '{pkg}' "
                        f"(resource_id='{resource_id or ''}')."
                    ),
                    "current_app": pkg,
                    "readonly_pkgs": list(self.readonly_pkgs),
                }
        if action in ("click", "scroll_click") and texts:
            label_block = self.check_label_blocked(texts)
            if label_block is not None:
                return label_block
        return None

    def check_xy_elements_blocked(
        self,
        x: int,
        y: int,
        elements: list[Any],
    ) -> dict[str, Any] | None:
        if not self.block_labels or not elements:
            return None
        hits: list[tuple[int, Any]] = []
        for el in elements:
            bounds = el.get("bounds") if isinstance(el, dict) else getattr(el, "bounds", None)
            if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
                continue
            try:
                x1, y1, x2, y2 = int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])
            except (TypeError, ValueError):
                continue
            if x1 <= x <= x2 and y1 <= y <= y2:
                area = max(0, x2 - x1) * max(0, y2 - y1)
                hits.append((area, el))

        if not hits:
            return None

        # Check smallest containing boxes first, then parent containers.
        hits.sort(key=lambda pair: pair[0])
        collected: list[str | None] = []
        for _, el in hits:
            if isinstance(el, dict):
                collected.extend(
                    [
                        el.get("text"),
                        el.get("content_desc"),
                        el.get("label"),
                        el.get("resource_id"),
                    ]
                )
            else:
                collected.extend(
                    [
                        getattr(el, "text", None),
                        getattr(el, "content_desc", None),
                        getattr(el, "label", None),
                        getattr(el, "resource_id", None),
                    ]
                )
        return self.check_label_blocked(collected, target_desc=f"xy=({x},{y})")


def _load_policy_json_file(path: str) -> tuple[dict[str, Any], str]:
    resolved = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(resolved):
        raise FileNotFoundError(f"Policy file not found: {resolved}")
    try:
        with open(resolved, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in policy file '{resolved}': {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Policy file '{resolved}' must contain a JSON object.")
    return data, resolved


def load_policy(
    policy_path: str | None = None,
    env: Mapping[str, str] | None = None,
) -> DaemonPolicy:
    """Load an immutable `DaemonPolicy` from a JSON file or environment variables."""
    env_map: Mapping[str, str] = os.environ if env is None else env

    if policy_path:
        data, resolved = _load_policy_json_file(policy_path)
        return DaemonPolicy(
            allow_pkgs=_normalize_str_tuple(data.get("allow_pkgs")),
            readonly_pkgs=_normalize_str_tuple(data.get("readonly_pkgs")),
            block_labels=_normalize_str_tuple(data.get("block_labels")),
            allow_search_input=_parse_bool(data.get("allow_search_input"), default=False),
            allow_escape_keys=_parse_bool(data.get("allow_escape_keys"), default=False),
            source=resolved,
        )

    env_file = (env_map.get("AAP_POLICY_FILE") or "").strip()
    base_allow: tuple[str, ...] = ()
    base_readonly: tuple[str, ...] = ()
    base_block: tuple[str, ...] = ()
    allow_search = False
    allow_escape = False
    source = ""

    if env_file:
        data, resolved = _load_policy_json_file(env_file)
        base_allow = _normalize_str_tuple(data.get("allow_pkgs"))
        base_readonly = _normalize_str_tuple(data.get("readonly_pkgs"))
        base_block = _normalize_str_tuple(data.get("block_labels"))
        allow_search = _parse_bool(data.get("allow_search_input"), default=False)
        allow_escape = _parse_bool(data.get("allow_escape_keys"), default=False)
        source = resolved

    env_allow = _normalize_str_tuple(env_map.get("AAP_ALLOW_PKGS"))
    env_readonly = _normalize_str_tuple(env_map.get("AAP_READONLY_PKGS"))
    env_block = _normalize_str_tuple(env_map.get("AAP_BLOCK_LABELS"))

    allow_pkgs = _merge_str_tuples(base_allow, env_allow)
    readonly_pkgs = _merge_str_tuples(base_readonly, env_readonly)
    block_labels = _merge_str_tuples(base_block, env_block)

    if "AAP_POLICY_ALLOW_SEARCH_INPUT" in env_map:
        allow_search = _parse_bool(env_map.get("AAP_POLICY_ALLOW_SEARCH_INPUT"), default=allow_search)
    if "AAP_POLICY_ALLOW_ESCAPE_KEYS" in env_map:
        allow_escape = _parse_bool(env_map.get("AAP_POLICY_ALLOW_ESCAPE_KEYS"), default=allow_escape)

    if not source and (allow_pkgs or readonly_pkgs or block_labels):
        source = "env"

    return DaemonPolicy(
        allow_pkgs=allow_pkgs,
        readonly_pkgs=readonly_pkgs,
        block_labels=block_labels,
        allow_search_input=allow_search,
        allow_escape_keys=allow_escape,
        source=source,
    )


_POLICY_LOCK = threading.Lock()
_ACTIVE_POLICY: DaemonPolicy = DaemonPolicy()


def get_active_policy() -> DaemonPolicy:
    """Return the active frozen `DaemonPolicy` for the current process."""
    with _POLICY_LOCK:
        return _ACTIVE_POLICY


def set_active_policy(policy: DaemonPolicy) -> None:
    """Set the active frozen `DaemonPolicy` for the current process."""
    if not isinstance(policy, DaemonPolicy):
        raise TypeError(f"Expected DaemonPolicy, got {type(policy).__name__}")
    global _ACTIVE_POLICY
    with _POLICY_LOCK:
        _ACTIVE_POLICY = policy


def reset_active_policy() -> None:
    """Reset the active process policy to an empty inactive `DaemonPolicy`."""
    global _ACTIVE_POLICY
    with _POLICY_LOCK:
        _ACTIVE_POLICY = DaemonPolicy()
