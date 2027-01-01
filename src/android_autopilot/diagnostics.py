from __future__ import annotations

import importlib.metadata
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from .device import find_adb, list_devices, resolve_serial, run_adb


def oem_input_permission_hint(manufacturer: str, brand: str = "") -> str:
    combined = f"{manufacturer} {brand}".lower()
    if any(k in combined for k in ("xiaomi", "redmi", "poco", "blackshark")):
        return (
            "Xiaomi/HyperOS blocks ADB input injection by default. "
            "Ask the user to enable: Settings -> Developer options -> 'USB debugging (Security settings)'."
        )
    if any(k in combined for k in ("oppo", "realme", "oneplus")):
        return (
            "ColorOS/OxygenOS may block ADB input/install. "
            "Ask the user to enable 'Disable permission monitoring' in Developer options."
        )
    if any(k in combined for k in ("vivo", "iqoo")):
        return (
            "OriginOS/FuntouchOS may block ADB input injection. "
            "Ask the user to enable 'USB debugging (Security settings)' / 'Allow simulated clicks' in Developer options."
        )
    if any(k in combined for k in ("huawei", "honor")):
        return (
            "EMUI/MagicOS may block ADB input injection. "
            "Ask the user to enable 'Allow ADB debugging in charge only mode' and 'Monitoring ADB install' off in Developer options."
        )
    return (
        "Device denied INJECT_EVENTS permission. "
        "Ask the user to verify USB debugging security permissions in Developer options."
    )


def detect_opaque_surface(xml_content: str, interactive_count: int) -> Optional[dict[str, str]]:
    """Detect Unity/Unreal/Canvas game surfaces that expose no actionable accessibility nodes."""
    if interactive_count > 1:
        return None
    lower = (xml_content or "").lower()
    if any(marker in lower for marker in ("surfaceview", "glsurfaceview", "unityplayer", "unrealengine")):
        return {
            "code": "opaque_ui_surface",
            "message": "Current screen appears to be a Canvas/Game/SurfaceView with no exposed Android accessibility nodes.",
            "hint": "Use `aap snap` or `aap observe` for visual inspection and `aap click --xy x,y` for interaction.",
        }
    return None


def detect_partial_opaque_ui(quality: dict[str, Any]) -> Optional[dict[str, str]]:
    """Detect localized semantic blind spots (unlabeled hybrid cards, empty WebView/Flutter, or 100% anonymous splash/canvas).

    When a rendered page already exposes rich readable semantic text (`labeled_text_count >= 6`)
    and only a few small icon buttons lack text/desc/id, downgrades to `unlabeled_icons_only`
    so `aap observe` does not repeatedly force visual screenshot fallbacks.
    """
    clickable_count = int(quality.get("clickable_count") or 0)
    interactive_count = int(quality.get("interactive_count") or 0)
    anon_count = int(quality.get("anonymous_clickable_count") or 0)
    anon_ratio = float(quality.get("anonymous_clickable_ratio") or 0.0)
    empty_hybrid = bool(quality.get("empty_hybrid_container"))
    labeled_text_count = int(quality.get("labeled_text_count") or 0)
    small_anon_count = int(quality.get("small_anonymous_clickable_count") or 0)
    large_anon_count = int(quality.get("large_anonymous_clickable_count", max(0, anon_count - small_anon_count)))

    if empty_hybrid:
        return {
            "code": "partial_opaque_ui",
            "message": "Large WebView/Flutter/hybrid container detected with little or no exposed semantic accessibility text.",
            "hint": "Use `aap observe` or `aap snap --som` to ground visual elements that are missing from the UI tree.",
        }
    if clickable_count >= 1 and anon_count == clickable_count and interactive_count <= 2:
        if labeled_text_count >= 6 and large_anon_count == 0 and small_anon_count == anon_count:
            return {
                "code": "unlabeled_icons_only",
                "message": f"Page exposes {labeled_text_count} readable text labels; {anon_count}/{clickable_count} clickable controls are small unlabeled icons.",
                "hint": "Text is readable via `aap tree` or `aap observe --all-nodes`; use `aap snap --som` only if you need to tap an unlabeled icon.",
            }
        return {
            "code": "partial_opaque_ui",
            "message": f"All {clickable_count} interactive node(s) on screen are completely unlabeled (splash, overlay, or custom view).",
            "hint": "Use `aap observe` or `aap snap` to inspect what is rendered on screen.",
        }
    if clickable_count >= 4 and anon_ratio >= 0.5:
        if labeled_text_count >= 6 and large_anon_count <= 2 and small_anon_count >= anon_count * 0.7:
            return {
                "code": "unlabeled_icons_only",
                "message": f"Page exposes {labeled_text_count} readable text labels; {anon_count}/{clickable_count} clickable controls are small unlabeled icons.",
                "hint": "Text is readable via `aap tree` or `aap observe --all-nodes`; use `aap snap --som` only if you need to tap an unlabeled icon.",
            }
        pct = int(round(anon_ratio * 100))
        return {
            "code": "partial_opaque_ui",
            "message": f"{pct}% of clickable elements ({anon_count}/{clickable_count}) have no text, content-desc, or resource-id.",
            "hint": "This screen likely contains hybrid/custom-drawn cards or overlays. Use `aap observe` or `aap snap --som` for visual grounding.",
        }
    return None


def detect_non_exported_error(stderr: str, stdout: str) -> Optional[dict[str, str]]:
    combined = f"{stdout}\n{stderr}"
    if "Permission Denial" in combined and "not exported" in combined:
        return {
            "code": "activity_not_exported",
            "message": "Target Activity is not exported (android:exported=false) and cannot be started directly via ADB.",
            "hint": "Launch the app launcher package (`aap open <pkg>`) and navigate via UI, or add a debug-only DeepLink route in src/debug/.",
        }
    return None


def detect_inject_events_error(stderr: str, manufacturer: str = "") -> Optional[dict[str, str]]:
    if "INJECT_EVENTS" in (stderr or "") or "SecurityException" in (stderr or ""):
        return {
            "code": "input_injection_denied",
            "message": "ADB input injection was rejected by the device.",
            "hint": oem_input_permission_hint(manufacturer),
        }
    return None


def is_solid_black_image(img: Any) -> bool:
    """Return True if an RGB PIL image is completely solid black (screen off or FLAG_SECURE)."""
    rgb = img.convert("RGB")
    extrema = rgb.getextrema()
    return all(lo == 0 and hi == 0 for lo, hi in extrema)


def parse_keyguard_state(output: str) -> dict[str, Any]:
    """Parse wakefulness, keyguard showing state, credential type, and trust lock flag from dumpsys output."""
    wakefulness = "Unknown"
    keyguard_showing = False
    credential_type: Optional[str] = None
    device_locked: Optional[bool] = None

    for raw_ln in (output or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if "mWakefulness=" in ln:
            wakefulness = ln.split("mWakefulness=", 1)[1].strip()
        if "showing=true" in ln.lower():
            keyguard_showing = True
        elif "showing=false" in ln.lower():
            keyguard_showing = False
        cred_match = re.search(r"CredentialType:\s*([A-Za-z0-9_]+)", ln, re.IGNORECASE)
        if cred_match:
            credential_type = cred_match.group(1).strip().upper()
        locked_match = re.search(r"deviceLocked\s*=\s*(\d+|true|false)", ln, re.IGNORECASE)
        if locked_match:
            val = locked_match.group(1).lower()
            device_locked = val in ("1", "true")

    if credential_type == "NONE" or device_locked is False:
        keyguard_secure = False
    elif credential_type is not None and device_locked is True:
        keyguard_secure = True
    elif credential_type is not None:
        keyguard_secure = True
    elif device_locked is True:
        keyguard_secure = True
    else:
        keyguard_secure = True

    return {
        "wakefulness": wakefulness,
        "keyguard_showing": keyguard_showing,
        "credential_type": credential_type,
        "device_locked": device_locked,
        "keyguard_secure": keyguard_secure,
    }


def _parse_version_tuple(version_str: Optional[str]) -> Optional[tuple[int, ...]]:
    if not version_str:
        return None
    nums = re.findall(r"\d+", version_str)
    if not nums:
        return None
    return tuple(int(n) for n in nums[:3])


def get_installed_u2_version() -> Optional[str]:
    """Return installed `uiautomator2` distribution version string, or None if unavailable."""
    try:
        return importlib.metadata.version("uiautomator2")
    except Exception:
        return None


def detect_u2_android17_push_issue(
    sdk: int,
    u2_version: Optional[str],
    error_text: str,
) -> Optional[dict[str, str]]:
    """Detect Android 16/17 (API 36+) `u2.apk` push incompatibility in `uiautomator2>=3.17.0`."""
    if sdk < 36:
        return None
    err = error_text or ""
    err_low = err.lower()
    ver_tuple = _parse_version_tuple(u2_version)
    is_new_u2 = ver_tuple is not None and ver_tuple >= (3, 17, 0)
    is_u2_push_err = (
        "u2dir/u2.apk" in err_low
        or "failed to push u2.apk" in err_low
        or ("u2.apk" in err_low and "push" in err_low)
    )
    if not (is_u2_push_err or is_new_u2):
        return None
    ver_desc = f"uiautomator2 {u2_version}" if u2_version else "uiautomator2"
    return {
        "code": "u2_android17_incompatible",
        "message": f"Failed to initialize {ver_desc} on Android API {sdk}: {err}",
        "hint": (
            'uiautomator2 >= 3.17.0 can fail pushing u2dir/u2.apk on Android 16/17 (API 36+). '
            'Install a compatible release: `uv pip install "uiautomator2>=3.2.0,<3.17.0"` '
            '(or `pip install "uiautomator2>=3.2.0,<3.17.0"`).'
        ),
    }


def check_scrcpy_readiness() -> dict[str, Any]:
    """Read-only host/bundled `scrcpy-server` availability and control readiness check."""
    jar_path: Optional[str] = None
    version: Optional[str] = None
    caps: dict[str, bool] = {}

    try:
        from .stream import discover_scrcpy_server

        jar_path, version, caps = discover_scrcpy_server()
    except Exception:
        jar_path, version, caps = None, None, {}

    pkg_dir = Path(__file__).resolve().parent
    if not jar_path:
        for rel in (
            pkg_dir / "assets" / "scrcpy-server",
            pkg_dir / "bin" / "scrcpy-server",
            pkg_dir / "scrcpy-server",
        ):
            if rel.is_file():
                jar_path = str(rel)
                break

    if jar_path and os.path.isfile(jar_path):
        env_jar = (os.environ.get("AAP_SCRCPY_SERVER_JAR") or "").strip()
        try:
            resolved_jar = Path(jar_path).resolve()
            is_bundled = pkg_dir in resolved_jar.parents
        except Exception:
            is_bundled = False
        if env_jar and os.path.abspath(env_jar) == os.path.abspath(jar_path):
            source = "env"
        elif is_bundled:
            source = "bundled"
        else:
            source = "host"
        return {
            "ok": True,
            "scrcpy_control_ready": True,
            "jar_path": jar_path,
            "version": version,
            "source": source,
            "capabilities": caps,
        }

    return {
        "ok": False,
        "scrcpy_control_ready": False,
        "jar_path": None,
        "version": None,
        "source": None,
        "capabilities": {},
    }


def run_doctor(serial: Optional[str] = None) -> dict[str, Any]:
    t0 = time.perf_counter()
    checks: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    # 1. Host ADB check
    try:
        adb_path = find_adb()
        ver_res = run_adb(["version"], check=False)
        first_line = ver_res.stdout.splitlines()[0].strip() if ver_res.stdout else ""
        checks["host_adb"] = {"ok": True, "path": adb_path, "version": first_line}
    except Exception as exc:
        checks["host_adb"] = {"ok": False, "error": str(exc)}
        errors.append(
            {
                "code": "adb_missing",
                "message": "adb executable not found on host.",
                "hint": "Install Android Platform Tools (e.g. `brew install android-platform-tools`) and ensure `adb` is in PATH.",
            }
        )
        return {
            "ok": False,
            "checks": checks,
            "errors": errors,
            "warnings": warnings,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    # 2. Device connectivity & authorization check
    all_devs = list_devices(detailed=False)
    online = [d for d in all_devs if d.state == "device"]
    unauthorized = [d for d in all_devs if d.state == "unauthorized"]
    offline = [d for d in all_devs if d.state == "offline"]
    checks["devices"] = {
        "online": len(online),
        "unauthorized": [d.serial for d in unauthorized],
        "offline": [d.serial for d in offline],
    }

    if unauthorized:
        errors.append(
            {
                "code": "device_unauthorized",
                "message": f"Device(s) unauthorized: {', '.join(d.serial for d in unauthorized)}",
                "hint": "Ask the user to unlock the device and tap 'Allow USB debugging' on the prompt.",
            }
        )
    if offline:
        warnings.append(
            {
                "code": "device_offline",
                "message": f"Device(s) offline: {', '.join(d.serial for d in offline)}",
                "hint": "Try `adb reconnect` or replug the USB cable.",
            }
        )

    try:
        resolved = resolve_serial(serial)
    except Exception as exc:
        errors.append({"code": "device_selection_failed", "message": str(exc), "hint": "Connect one online device or pass `-s <serial>`."})
        return {
            "ok": False,
            "checks": checks,
            "errors": errors,
            "warnings": warnings,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    checks["target_serial"] = resolved
    if ":" in resolved:
        warnings.append(
            {
                "code": "wireless_adb",
                "message": f"Connected over wireless ADB ({resolved}).",
                "hint": "Works normally, but USB connection is recommended for lowest screenshot latency.",
            }
        )

    # 3. Device properties, OS version, screen/lock state, animations, stay-on
    prop_cmd = (
        "getprop ro.product.manufacturer; "
        "getprop ro.product.brand; "
        "getprop ro.product.model; "
        "getprop ro.build.version.release; "
        "getprop ro.build.version.sdk; "
        "getprop ro.mi.os.version.name; "
        "settings get global animator_duration_scale; "
        "settings get global stay_on_while_plugged_in; "
        "dumpsys power | grep -m1 'mWakefulness='; "
        "dumpsys window policy | grep -m1 -E 'showing=|isStatusBarKeyguard|mDreamingLockscreen'; "
        "dumpsys lock_settings 2>/dev/null | grep -m1 'CredentialType:'; "
        "dumpsys trust 2>/dev/null | grep -m1 'deviceLocked='"
    )
    meta = run_adb(["shell", prop_cmd], serial=resolved, check=False)
    lines = [ln.strip() for ln in meta.stdout.splitlines()]
    manufacturer = lines[0] if len(lines) > 0 else ""
    brand = lines[1] if len(lines) > 1 else ""
    model = lines[2] if len(lines) > 2 else ""
    android_rel = lines[3] if len(lines) > 3 else ""
    sdk_str = lines[4] if len(lines) > 4 else ""
    mi_os = lines[5] if len(lines) > 5 else ""
    anim_scale = lines[6] if len(lines) > 6 else ""
    stay_on = lines[7] if len(lines) > 7 else ""
    kg = parse_keyguard_state("\n".join(lines[8:]))
    wakefulness = kg["wakefulness"]
    keyguard_showing = kg["keyguard_showing"]
    credential_type = kg["credential_type"]
    keyguard_secure = kg["keyguard_secure"]
    device_locked_flag = kg["device_locked"]
    keyguard_locked = bool(keyguard_showing and keyguard_secure)

    sdk_int = int(sdk_str) if sdk_str.isdigit() else 0
    checks["device_info"] = {
        "manufacturer": manufacturer,
        "brand": brand,
        "model": model,
        "android_release": android_rel,
        "sdk": sdk_int,
        "oem_os": mi_os or None,
        "wakefulness": wakefulness,
        "keyguard_showing": keyguard_showing,
        "keyguard_locked": keyguard_locked,
        "credential_type": credential_type,
        "keyguard_secure": keyguard_secure,
        "animator_duration_scale": anim_scale,
        "stay_on_while_plugged_in": stay_on,
    }

    if sdk_int and sdk_int < 21:
        errors.append(
            {
                "code": "android_version_unsupported",
                "message": f"Android API {sdk_int} is below the minimum supported API 21 (Android 5.0).",
                "hint": "Use an Android 5.0+ device or emulator.",
            }
        )

    if wakefulness in ("Asleep", "Dozing"):
        warnings.append(
            {
                "code": "screen_asleep",
                "message": f"Device screen is currently {wakefulness}.",
                "hint": "Run `aap key wakeup` (auto-dismisses non-secure swipe lockscreens; only ask the user if a PIN/password lock is set).",
            }
        )
    if keyguard_showing:
        if keyguard_secure:
            warnings.append(
                {
                    "code": "device_locked",
                    "message": f"Device lockscreen/keyguard is secured and locked (credential_type={credential_type or 'unknown'}).",
                    "hint": "Ask the user to unlock the device with their PIN/password/biometric before running UI automation.",
                }
            )
        else:
            cred_desc = (
                f"credential_type={credential_type}, deviceLocked=0"
                if device_locked_flag is False and credential_type and credential_type != "NONE"
                else f"credential_type={credential_type or 'NONE'}"
            )
            warnings.append(
                {
                    "code": "swipe_lockscreen_showing",
                    "message": f"Non-secure swipe lockscreen/curtain is active ({cred_desc}).",
                    "hint": "Run `aap key unlock` or `aap prep` to dismiss the swipe lockscreen automatically (do NOT ask the user to unlock).",
                }
            )

    if anim_scale not in ("0", "0.0"):
        warnings.append(
            {
                "code": "animations_enabled",
                "message": f"System animations are enabled (animator_duration_scale={anim_scale or '1.0'}).",
                "hint": "Run `aap prep` to disable animations for ~25-40% faster transitions and zero animation drift.",
            }
        )

    if stay_on in ("", "0", "null"):
        warnings.append(
            {
                "code": "stay_awake_disabled",
                "message": "Stay-awake while plugged in is disabled; device may sleep mid-session.",
                "hint": "Run `aap prep` to enable stay-awake across AC/USB/wireless power (`svc power stayon true`).",
            }
        )

    # 4. Input injection check
    key_test = run_adb(["shell", "input", "keyevent", "KEYCODE_UNKNOWN"], serial=resolved, check=False)
    stderr = (key_test.stderr or "").strip()
    if key_test.returncode == 0 and "INJECT_EVENTS" not in stderr:
        checks["input_injection"] = {"ok": True}
    else:
        checks["input_injection"] = {"ok": False, "error": stderr or f"exit {key_test.returncode}"}
        errors.append(
            {
                "code": "input_injection_denied",
                "message": f"ADB input injection failed ({stderr or f'exit {key_test.returncode}'}).",
                "hint": oem_input_permission_hint(manufacturer, brand),
            }
        )

    # 5. uiautomator2 daemon & hierarchy check
    u2_version = get_installed_u2_version()
    try:
        import uiautomator2 as u2

        t_u2 = time.perf_counter()
        d = u2.connect(resolved)
        xml = d.dump_hierarchy(compressed=False)
        u2_ms = round((time.perf_counter() - t_u2) * 1000, 1)
        checks["uiautomator2"] = {
            "ok": len(xml) > 0,
            "version": u2_version,
            "xml_bytes": len(xml),
            "elapsed_ms": u2_ms,
        }
        if not xml:
            errors.append(
                {
                    "code": "u2_empty_hierarchy",
                    "message": "uiautomator2 returned an empty UI hierarchy.",
                    "hint": "Ensure no other UIAutomator/Appium process is competing on the device.",
                }
            )
    except Exception as exc:
        android17_diag = detect_u2_android17_push_issue(sdk_int, u2_version, str(exc))
        checks["uiautomator2"] = {
            "ok": False,
            "version": u2_version,
            "error": str(exc),
            **({"android17_compat_issue": True} if android17_diag else {}),
        }
        if android17_diag:
            errors.append(android17_diag)
        else:
            errors.append(
                {
                    "code": "u2_connection_failed",
                    "message": f"Failed to initialize uiautomator2 on device: {exc}",
                    "hint": "Check if OEM security settings blocked ATX/uiautomator2 installation, or run `aap prep`.",
                }
            )

    # 6. Read-only scrcpy-server & control readiness check
    checks["scrcpy"] = check_scrcpy_readiness()

    return {
        "ok": len(errors) == 0,
        "ready_optimal": len(errors) == 0 and len(warnings) == 0,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
