from __future__ import annotations

import inspect
import json
import os
import re
import shlex
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

from .device import invalidate_anim_scale, restore_original_ime, run_adb
from .diagnostics import parse_keyguard_state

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


_KEYGUARD_QUERY_CMD = (
    "dumpsys power | grep -m1 'mWakefulness='; "
    "dumpsys window policy | grep -m1 -E 'showing=|isStatusBarKeyguard|mDreamingLockscreen'; "
    "dumpsys lock_settings 2>/dev/null | grep -m1 'CredentialType:'; "
    "dumpsys trust 2>/dev/null | grep -m1 'deviceLocked='"
)


def _query_keyguard_state(serial: str) -> dict[str, Any]:
    res = run_adb(["shell", _KEYGUARD_QUERY_CMD], serial=serial, check=False)
    return parse_keyguard_state(res.stdout or "")


def _parse_wm_size(output: str) -> Optional[tuple[int, int]]:
    override_match = re.search(r"Override size:\s*(\d+)x(\d+)", output or "", re.IGNORECASE)
    if override_match:
        return int(override_match.group(1)), int(override_match.group(2))
    physical_match = re.search(r"Physical size:\s*(\d+)x(\d+)", output or "", re.IGNORECASE)
    if physical_match:
        return int(physical_match.group(1)), int(physical_match.group(2))
    return None


def dismiss_non_secure_keyguard(
    serial: str,
    send_wakeup: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wake screen and automatically dismiss non-secure swipe lockscreens/curtains.

    Never sends dismiss/swipe gestures if the device has a real secured lockscreen
    (non-NONE credential with deviceLocked!=0, or unverifiable credential state).
    """
    if send_wakeup:
        run_adb(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=serial, check=False)

    state = _query_keyguard_state(serial)
    if not state["keyguard_showing"]:
        return {
            "ok": True,
            "dismissed": False,
            "already_unlocked": True,
            "credential_type": state["credential_type"],
            "device_locked": state["device_locked"],
        }

    if state["keyguard_secure"]:
        return {
            "ok": False,
            "dismissed": False,
            "reason": "secure_lockscreen",
            "credential_type": state["credential_type"],
            "device_locked": state["device_locked"],
            "hint": "Ask the user to unlock the device with their PIN/password/biometric.",
        }

    # Non-secure swipe lockscreen: try wm dismiss-keyguard + KEYCODE_MENU (82) first.
    run_adb(["shell", "wm", "dismiss-keyguard"], serial=serial, check=False)
    run_adb(["shell", "input", "keyevent", "82"], serial=serial, check=False)

    state_after = _query_keyguard_state(serial)
    if not state_after["keyguard_showing"]:
        return {
            "ok": True,
            "dismissed": True,
            "method": "wm_dismiss_keyguard+menu",
            "credential_type": state["credential_type"],
            "device_locked": state["device_locked"],
        }

    # Still showing (e.g. HyperOS wallpaper curtain): swipe up along centerline (82% -> 22%).
    size_res = run_adb(["shell", "wm", "size"], serial=serial, check=False)
    size = _parse_wm_size(size_res.stdout or "")
    if size is None:
        return {
            "ok": False,
            "dismissed": False,
            "reason": "wm_size_unavailable",
            "credential_type": state["credential_type"],
            "device_locked": state["device_locked"],
        }

    width, height = size
    x = width // 2
    y1 = int(round(height * 0.82))
    y2 = int(round(height * 0.22))
    run_adb(["shell", "input", "swipe", str(x), str(y1), str(x), str(y2), "280"], serial=serial, check=False)
    sleep_fn(0.25)

    state_final = _query_keyguard_state(serial)
    if not state_final["keyguard_showing"]:
        return {
            "ok": True,
            "dismissed": True,
            "method": "swipe_up",
            "swipe": [x, y1, x, y2],
            "credential_type": state["credential_type"],
            "device_locked": state["device_locked"],
        }

    return {
        "ok": False,
        "dismissed": False,
        "reason": "keyguard_still_showing",
        "method": "swipe_up",
        "swipe": [x, y1, x, y2],
        "credential_type": state["credential_type"],
        "device_locked": state["device_locked"],
    }


_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _call_restore_ime_with_fallback(serial: str) -> Optional[str]:
    try:
        sig = inspect.signature(restore_original_ime)
        params = sig.parameters
        if "fallback_to_system_ime" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return restore_original_ime(serial, fallback_to_system_ime=True)
    except (TypeError, ValueError):
        pass
    return restore_original_ime(serial)


def _send_unlock_credential(serial: str, pin: str, step_timeout: float) -> bool:
    """Send PIN/password characters safely without shell injection or secret leakage.

    Returns True if all ADB input commands executed without error, False otherwise.
    Never logs, returns, or raises any message containing `pin`.
    """
    try:
        if all("0" <= ch <= "9" for ch in pin):
            for digit in pin:
                r = run_adb(
                    ["shell", "input", "keyevent", f"KEYCODE_{digit}"],
                    serial=serial,
                    timeout=step_timeout,
                    check=False,
                )
                if r.returncode != 0:
                    return False
            return True

        # Non-digit password: allow printable ASCII only and quote for POSIX /system/bin/sh.
        if any(ord(ch) < 32 or ord(ch) > 126 for ch in pin):
            return False
        escaped = shlex.quote(pin.replace(" ", "%s"))
        r = run_adb(
            ["shell", "input", "text", escaped],
            serial=serial,
            timeout=step_timeout,
            check=False,
        )
        return r.returncode == 0
    except Exception:
        return False


def unlock_device(
    serial: str,
    pin_env: Optional[str] = None,
    timeout: float = 8.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wake and safely unlock a device.

    - Idempotent when already awake and unlocked.
    - Non-secure lockscreens reuse `dismiss_non_secure_keyguard`.
    - Secure lockscreens refuse pattern locks (`unsupported_credential_type`) immediately,
      require `pin_env` naming an environment variable holding the PIN/password, perform at
      most ONE unlock attempt (never retry on failure to avoid lockout), and never leak the
      PIN in return values or errors.
    """
    t0 = time.monotonic()

    def _finalize(payload: dict[str, Any]) -> dict[str, Any]:
        payload["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return payload

    step_timeout = max(1.0, min(float(timeout), 5.0))
    state = _query_keyguard_state(serial)
    is_awake = (state.get("wakefulness") or "").lower() == "awake"

    # 1. Already awake and unlocked -> idempotent no-op.
    if is_awake and not state["keyguard_showing"]:
        return _finalize(
            {
                "ok": True,
                "unlocked": True,
                "already_unlocked": True,
                "method": "already_unlocked",
                "keyguard_secure": state["keyguard_secure"],
                "credential_type": state["credential_type"],
                "message": "Device is already awake and unlocked.",
            }
        )

    # If asleep with no keyguard reported yet, wake and re-check state.
    if not is_awake and not state["keyguard_showing"]:
        run_adb(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=serial, timeout=step_timeout, check=False)
        sleep_fn(0.25)
        state = _query_keyguard_state(serial)
        if not state["keyguard_showing"]:
            return _finalize(
                {
                    "ok": True,
                    "unlocked": True,
                    "already_unlocked": False,
                    "method": "wakeup",
                    "keyguard_secure": state["keyguard_secure"],
                    "credential_type": state["credential_type"],
                    "message": "Woke device screen; no lockscreen was active.",
                }
            )

    # 2. Non-secure lockscreen -> delegate to `dismiss_non_secure_keyguard`.
    if not state["keyguard_secure"]:
        dismiss_res = dismiss_non_secure_keyguard(serial, send_wakeup=True, sleep_fn=sleep_fn)
        if dismiss_res.get("ok"):
            return _finalize(
                {
                    "ok": True,
                    "unlocked": True,
                    "already_unlocked": bool(dismiss_res.get("already_unlocked", False)),
                    "method": dismiss_res.get("method", "non_secure_dismiss"),
                    "keyguard_secure": False,
                    "credential_type": state["credential_type"],
                    "message": "Dismissed non-secure lockscreen.",
                }
            )
        return _finalize(
            {
                "ok": False,
                "unlocked": False,
                "already_unlocked": False,
                "method": dismiss_res.get("method", "non_secure_dismiss"),
                "reason": dismiss_res.get("reason", "unlock_failed"),
                "keyguard_secure": False,
                "credential_type": state["credential_type"],
                "message": f"Failed to dismiss non-secure lockscreen ({dismiss_res.get('reason', 'unknown')}).",
            }
        )

    # 3. Secure lockscreen handling: detect unsupported PATTERN lock first (even without pin_env).
    cred_type = (state.get("credential_type") or "").upper()
    if "PATTERN" in cred_type:
        return _finalize(
            {
                "ok": False,
                "unlocked": False,
                "already_unlocked": False,
                "method": "none",
                "reason": "unsupported_credential_type",
                "keyguard_secure": True,
                "credential_type": state["credential_type"],
                "message": "Pattern lockscreen is not supported for automated PIN/password unlock. Unlock manually.",
            }
        )

    if pin_env is None:
        return _finalize(
            {
                "ok": False,
                "unlocked": False,
                "already_unlocked": False,
                "method": "none",
                "reason": "secure_lockscreen",
                "keyguard_secure": True,
                "credential_type": state["credential_type"],
                "message": "Secure lockscreen detected. Set a PIN in an environment variable and pass --pin-env <ENV_VAR>.",
            }
        )

    pin_env_name = pin_env.strip() if isinstance(pin_env, str) else ""
    if not pin_env_name or not _ENV_VAR_NAME_RE.fullmatch(pin_env_name):
        return _finalize(
            {
                "ok": False,
                "unlocked": False,
                "already_unlocked": False,
                "method": "pin_env",
                "reason": "pin_env_missing",
                "keyguard_secure": True,
                "credential_type": state["credential_type"],
                "message": "Invalid PIN environment variable name. Pass an environment variable name via --pin-env <ENV_VAR>.",
            }
        )

    pin = (os.environ.get(pin_env_name) or "").strip()
    if not pin:
        return _finalize(
            {
                "ok": False,
                "unlocked": False,
                "already_unlocked": False,
                "method": "pin_env",
                "reason": "pin_env_missing",
                "keyguard_secure": True,
                "credential_type": state["credential_type"],
                "message": f"Environment variable '{pin_env_name}' is not set or empty.",
            }
        )

    # Single-attempt unlock sequence (NEVER retry on failure to avoid device lockout).
    run_adb(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=serial, timeout=step_timeout, check=False)
    sleep_fn(0.35)

    size_res = run_adb(["shell", "wm", "size"], serial=serial, timeout=step_timeout, check=False)
    width, height = _parse_wm_size(size_res.stdout or "") or (1080, 2400)
    x = width // 2
    y1 = int(round(height * 0.82))
    y2 = int(round(height * 0.25))
    run_adb(
        ["shell", "input", "swipe", str(x), str(y1), str(x), str(y2), "280"],
        serial=serial,
        timeout=step_timeout,
        check=False,
    )
    sleep_fn(0.4)

    if not _send_unlock_credential(serial, pin, step_timeout=step_timeout):
        return _finalize(
            {
                "ok": False,
                "unlocked": False,
                "already_unlocked": False,
                "method": "pin_env",
                "reason": "unlock_failed",
                "keyguard_secure": True,
                "credential_type": state["credential_type"],
                "message": "Failed to inject unlock credential via ADB (credential redacted). Not retrying.",
            }
        )

    run_adb(["shell", "input", "keyevent", "KEYCODE_ENTER"], serial=serial, timeout=step_timeout, check=False)
    sleep_fn(0.6)

    state_final = _query_keyguard_state(serial)
    if state_final["keyguard_showing"] and timeout >= 2.0:
        # Read-only re-check only (no retry of credential input) in case unlock animation is still settling.
        sleep_fn(0.4)
        state_final = _query_keyguard_state(serial)

    if not state_final["keyguard_showing"]:
        return _finalize(
            {
                "ok": True,
                "unlocked": True,
                "already_unlocked": False,
                "method": "pin_env",
                "keyguard_secure": True,
                "credential_type": state["credential_type"],
                "message": "Device unlocked successfully.",
            }
        )

    return _finalize(
        {
            "ok": False,
            "unlocked": False,
            "already_unlocked": False,
            "method": "pin_env",
            "reason": "unlock_failed",
            "keyguard_secure": True,
            "credential_type": state["credential_type"],
            "message": "Unlock attempt did not dismiss lockscreen. Not retrying to prevent lockout.",
        }
    )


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
                results["checks"][setting] = (
                    f"restored({target_val})" if from_snap else f"restored_from_fallback({target_val})"
                )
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
            ok_label = "restored_from_fallback(false)"
        results["checks"]["stayon"] = ok_label if r_stay.returncode == 0 else f"failed: {r_stay.stderr.strip()}"

        restored_ime = _call_restore_ime_with_fallback(serial)
        results["checks"]["ime"] = f"restored({restored_ime})" if restored_ime else "unchanged"
        results["restored_from_snapshot"] = has_snapshot
        results["restored_from_fallback"] = not has_snapshot
        if not has_snapshot:
            results["fallback_label"] = "restored_from_fallback(1.0)"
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
        r = run_adb(["shell", "svc", "power", "stayon", "true"], serial=serial, check=False)
        results["checks"]["stayon"] = "enabled (true)" if r.returncode == 0 else f"failed: {r.stderr.strip()}"

    results["checks"]["keyguard"] = dismiss_non_secure_keyguard(serial)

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
