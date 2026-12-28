from __future__ import annotations

import json
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

from .device import invalidate_anim_scale, restore_original_ime, run_adb

_ANIM_SETTINGS = (
    "window_animation_scale",
    "transition_animation_scale",
    "animator_duration_scale",
)
_STAY_ON_SETTING = "stay_on_while_plugged_in"


def _prep_state_file(serial: str) -> Path:
    safe_serial = re.sub(r"[^A-Za-z0-9_.-]", "_", serial)
    cache_dir = Path(tempfile.gettempdir()) / "android-autopilot"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{safe_serial}-prep-state.json"


def _load_prep_snapshot(serial: str) -> dict[str, str]:
    path = _prep_state_file(serial)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
    except Exception:
        pass
    return {}


def _save_prep_snapshot(serial: str, snapshot: dict[str, str]) -> None:
    path = _prep_state_file(serial)
    try:
        path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _clear_prep_snapshot(serial: str) -> None:
    path = _prep_state_file(serial)
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _read_global_setting(serial: str, key: str) -> Optional[str]:
    res = run_adb(["shell", "settings", "get", "global", key], serial=serial, check=False)
    if res.returncode != 0:
        return None
    return (res.stdout or "").strip()


def _record_prep_snapshot(
    serial: str,
    record_animations: bool,
    record_stay_on: bool,
) -> dict[str, str]:
    """Persist original per-serial device settings before `prep` modifies them.

    Never overwrites keys already recorded in an existing snapshot so repeated
    `aap prep` calls preserve the user's true pre-test baseline.
    """
    snapshot = _load_prep_snapshot(serial)
    changed = False

    if record_animations:
        for setting in _ANIM_SETTINGS:
            if setting not in snapshot:
                val = _read_global_setting(serial, setting)
                if val is not None:
                    snapshot[setting] = val
                    changed = True

    if record_stay_on and _STAY_ON_SETTING not in snapshot:
        val = _read_global_setting(serial, _STAY_ON_SETTING)
        if val is not None:
            snapshot[_STAY_ON_SETTING] = val
            changed = True

    if changed:
        _save_prep_snapshot(serial, snapshot)
    return snapshot


def prepare_device(
    serial: str,
    d: Optional["u2.Device"] = None,
    disable_animations: bool = True,
    stay_awake: bool = True,
    restore: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    results: dict[str, Any] = {"serial": serial, "mode": "restore" if restore else "prep", "checks": {}}

    if restore:
        snapshot = _load_prep_snapshot(serial)
        has_snapshot = bool(snapshot)
        for setting in _ANIM_SETTINGS:
            raw_orig = snapshot.get(setting)
            from_snap = raw_orig is not None
            target_val = raw_orig if (raw_orig is not None and raw_orig not in ("", "null")) else "1.0"
            r = run_adb(["shell", "settings", "put", "global", setting, target_val], serial=serial, check=False)
            if r.returncode == 0:
                results["checks"][setting] = f"restored({target_val})" if from_snap else target_val
            else:
                results["checks"][setting] = f"failed: {r.stderr.strip()}"
        invalidate_anim_scale(serial)

        raw_stay = snapshot.get(_STAY_ON_SETTING)
        if raw_stay is not None:
            if raw_stay in ("", "null", "0"):
                r_stay = run_adb(["shell", "svc", "power", "stayon", "false"], serial=serial, check=False)
                ok_label = "restored(0)"
            else:
                r_stay = run_adb(
                    ["shell", "settings", "put", "global", _STAY_ON_SETTING, raw_stay],
                    serial=serial,
                    check=False,
                )
                ok_label = f"restored({raw_stay})"
        else:
            r_stay = run_adb(["shell", "svc", "power", "stayon", "false"], serial=serial, check=False)
            ok_label = "restored(false)"
        results["checks"]["stayon"] = ok_label if r_stay.returncode == 0 else f"failed: {r_stay.stderr.strip()}"

        restored_ime = restore_original_ime(serial)
        results["checks"]["ime"] = f"restored({restored_ime})" if restored_ime else "unchanged"
        results["restored_from_snapshot"] = has_snapshot
        results["ok"] = all(not str(v).startswith("failed") for v in results["checks"].values())
        if results["ok"] and has_snapshot:
            _clear_prep_snapshot(serial)
        results["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return results

    snapshot = _record_prep_snapshot(
        serial,
        record_animations=disable_animations,
        record_stay_on=stay_awake,
    )
    if snapshot:
        results["snapshot"] = snapshot

    if disable_animations:
        for setting in _ANIM_SETTINGS:
            r = run_adb(["shell", "settings", "put", "global", setting, "0"], serial=serial, check=False)
            results["checks"][setting] = "0" if r.returncode == 0 else f"failed: {r.stderr.strip()}"
        invalidate_anim_scale(serial)

    if stay_awake:
        r = run_adb(["shell", "svc", "power", "stayon", "usb"], serial=serial, check=False)
        results["checks"]["stayon_usb"] = "enabled" if r.returncode == 0 else f"failed: {r.stderr.strip()}"

    if d is not None:
        try:
            t_dump = time.perf_counter()
            xml = d.dump_hierarchy(compressed=False)
            results["checks"]["u2_hierarchy"] = {
                "ok": len(xml) > 0,
                "bytes": len(xml),
                "elapsed_ms": round((time.perf_counter() - t_dump) * 1000, 1),
            }
        except Exception as exc:
            results["checks"]["u2_hierarchy"] = {"ok": False, "error": str(exc)}

    key_test = run_adb(["shell", "input", "keyevent", "KEYCODE_UNKNOWN"], serial=serial, check=False)
    stderr = (key_test.stderr or "").strip()
    if key_test.returncode == 0 and "INJECT_EVENTS" not in stderr:
        results["checks"]["input_injection"] = {"ok": True}
    else:
        results["checks"]["input_injection"] = {
            "ok": False,
            "error": stderr or f"exit {key_test.returncode}",
            "hint": "On Xiaomi/HyperOS, enable 'USB debugging (Security settings)' in Developer Options.",
        }

    results["ok"] = all(
        (v.get("ok", True) if isinstance(v, dict) else not str(v).startswith("failed"))
        for v in results["checks"].values()
    )
    results["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return results
