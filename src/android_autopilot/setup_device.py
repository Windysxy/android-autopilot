from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

from .device import invalidate_anim_scale, restore_original_ime, run_adb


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
        for setting in (
            "window_animation_scale",
            "transition_animation_scale",
            "animator_duration_scale",
        ):
            r = run_adb(["shell", "settings", "put", "global", setting, "1.0"], serial=serial, check=False)
            results["checks"][setting] = "1.0" if r.returncode == 0 else f"failed: {r.stderr.strip()}"
        invalidate_anim_scale(serial)

        r_stay = run_adb(["shell", "svc", "power", "stayon", "false"], serial=serial, check=False)
        results["checks"]["stayon"] = "restored(false)" if r_stay.returncode == 0 else f"failed: {r_stay.stderr.strip()}"

        restored_ime = restore_original_ime(serial)
        results["checks"]["ime"] = f"restored({restored_ime})" if restored_ime else "unchanged"
        results["ok"] = all(not str(v).startswith("failed") for v in results["checks"].values())
        results["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return results

    if disable_animations:
        for setting in (
            "window_animation_scale",
            "transition_animation_scale",
            "animator_duration_scale",
        ):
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
