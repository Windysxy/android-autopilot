from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

_CACHE_LOCK = threading.RLock()
_ADB_PATH_CACHE: Optional[str] = None
_U2_CACHE: dict[str, Any] = {}
_WINDOW_SIZE_CACHE: dict[tuple[str, int], tuple[tuple[int, int], float]] = {}
_ANIM_SCALE_CACHE: dict[str, tuple[Optional[float], float]] = {}
_FG_APP_CACHE: dict[tuple[str, int], tuple[str, float]] = {}
_ORIGINAL_IME_MEM: dict[str, str] = {}

_WINDOW_SIZE_TTL_SEC = 10.0
_ANIM_SCALE_TTL_SEC = 15.0
_FG_APP_TTL_SEC = 3.0
_ADB_IME_MARKERS = ("adbkeyboard", "fastinputime", "com.github.uiautomator")


@dataclass
class DeviceSummary:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    abi: str = ""
    android_release: str = ""
    sdk: str = ""


def find_adb() -> str:
    global _ADB_PATH_CACHE
    if _ADB_PATH_CACHE and os.path.isfile(_ADB_PATH_CACHE):
        return _ADB_PATH_CACHE
    adb = shutil.which("adb")
    if adb:
        _ADB_PATH_CACHE = adb
        return adb
    candidates = [
        os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
        os.path.expanduser("~/Android/Sdk/platform-tools/adb"),
    ]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            _ADB_PATH_CACHE = path
            return path
    raise RuntimeError("adb not found in PATH or standard Android SDK locations")


def run_adb(
    args: list[str],
    serial: Optional[str] = None,
    timeout: float = 30.0,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = [find_adb()]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


def capture_screencap_adb(serial: str, timeout: float = 10.0) -> bytes:
    """Capture a raw PNG screenshot directly via `adb exec-out screencap -p` (zero uiautomator2)."""
    cmd = [find_adb()]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(["exec-out", "screencap", "-p"])
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"adb exec-out screencap timed out after {timeout}s") from exc
    except OSError as exc:
        raise RuntimeError(f"adb exec-out screencap failed to execute: {exc}") from exc

    if res.returncode != 0:
        err = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"adb exec-out screencap failed (exit {res.returncode}): {err or 'unknown error'}")
    data = res.stdout or b""
    if not data.startswith(b"\x89PNG"):
        raise RuntimeError(f"adb exec-out screencap returned invalid PNG data ({len(data)} bytes)")
    return data


def list_devices(detailed: bool = True) -> list[DeviceSummary]:
    res = run_adb(["devices", "-l"], check=True)
    devices: list[DeviceSummary] = []
    for line in res.stdout.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta: dict[str, str] = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                meta[k] = v
        summary = DeviceSummary(
            serial=serial,
            state=state,
            model=meta.get("model", ""),
            product=meta.get("product", ""),
        )
        if detailed and state == "device":
            props = run_adb(
                [
                    "shell",
                    "getprop ro.product.cpu.abi; getprop ro.build.version.release; getprop ro.build.version.sdk",
                ],
                serial=serial,
                check=False,
            )
            lines = [p.strip() for p in props.stdout.splitlines()]
            if len(lines) >= 1:
                summary.abi = lines[0]
            if len(lines) >= 2:
                summary.android_release = lines[1]
            if len(lines) >= 3:
                summary.sdk = lines[2]
        devices.append(summary)
    return devices


def resolve_serial(serial: Optional[str] = None) -> str:
    chosen = serial or os.environ.get("ANDROID_SERIAL") or os.environ.get("AAP_SERIAL")
    if chosen:
        return chosen
    online = [d for d in list_devices(detailed=False) if d.state == "device"]
    if not online:
        raise RuntimeError("No online Android device found via adb. Connect a device and enable USB debugging.")
    if len(online) > 1:
        serials = ", ".join(f"{d.serial} ({d.model})" for d in online)
        raise RuntimeError(
            f"Multiple Android devices connected ({serials}). Specify one with -s/--serial or ANDROID_SERIAL."
        )
    return online[0].serial


def connect_u2(serial: Optional[str] = None, use_cache: bool = True) -> tuple[str, "u2.Device"]:
    resolved = resolve_serial(serial)
    if use_cache and resolved in _U2_CACHE:
        return resolved, _U2_CACHE[resolved]
    import uiautomator2 as u2

    device = u2.connect(resolved)
    if use_cache:
        _U2_CACHE[resolved] = device
    return resolved, device


def get_cached_u2(serial: str) -> Optional[Any]:
    return _U2_CACHE.get(serial)


def invalidate_device_caches(serial: Optional[str] = None) -> None:
    """Clear all per-device caches (all display_ids for `serial`, or all serials if None)."""
    with _CACHE_LOCK:
        if serial is None:
            _U2_CACHE.clear()
            _WINDOW_SIZE_CACHE.clear()
            _ANIM_SCALE_CACHE.clear()
            _FG_APP_CACHE.clear()
        else:
            _U2_CACHE.pop(serial, None)
            _ANIM_SCALE_CACHE.pop(serial, None)
            for key in [k for k in _WINDOW_SIZE_CACHE if k[0] == serial]:
                _WINDOW_SIZE_CACHE.pop(key, None)
            for key in [k for k in _FG_APP_CACHE if k[0] == serial]:
                _FG_APP_CACHE.pop(key, None)


def invalidate_u2(serial: Optional[str] = None) -> None:
    invalidate_device_caches(serial)


def cached_u2_serials() -> list[str]:
    return sorted(_U2_CACHE.keys())


def get_cached_window_size(
    serial: str,
    d: Optional[Any] = None,
    force_refresh: bool = False,
    display_id: int = 0,
) -> Optional[tuple[int, int]]:
    eff_display = int(display_id or 0)
    key = (serial, eff_display)
    now = time.monotonic()
    with _CACHE_LOCK:
        if not force_refresh and key in _WINDOW_SIZE_CACHE:
            size, ts = _WINDOW_SIZE_CACHE[key]
            if (now - ts) < _WINDOW_SIZE_TTL_SEC:
                return size

    # `uiautomator2.Device.window_size()` always returns Display 0; never use it for secondary displays.
    if eff_display == 0:
        dev = d or _U2_CACHE.get(serial)
        if dev is not None:
            try:
                w, h = dev.window_size()
                if w > 0 and h > 0:
                    size_val = (int(w), int(h))
                    with _CACHE_LOCK:
                        _WINDOW_SIZE_CACHE[key] = (size_val, now)
                    return size_val
            except Exception:
                pass
    with _CACHE_LOCK:
        return _WINDOW_SIZE_CACHE[key][0] if key in _WINDOW_SIZE_CACHE else None


def set_cached_window_size(serial: str, size: tuple[int, int], display_id: int = 0) -> None:
    if size[0] > 0 and size[1] > 0:
        key = (serial, int(display_id or 0))
        with _CACHE_LOCK:
            _WINDOW_SIZE_CACHE[key] = ((int(size[0]), int(size[1])), time.monotonic())


def update_cached_window_size(serial: str, size: tuple[int, int], display_id: int = 0) -> None:
    """Atomically refresh cached screen dimensions (e.g., on stream orientation/rotation change)."""
    set_cached_window_size(serial, size, display_id=display_id)


def invalidate_window_size(serial: Optional[str] = None, display_id: Optional[int] = None) -> None:
    with _CACHE_LOCK:
        if serial is None:
            _WINDOW_SIZE_CACHE.clear()
        elif display_id is None:
            for key in [k for k in _WINDOW_SIZE_CACHE if k[0] == serial]:
                _WINDOW_SIZE_CACHE.pop(key, None)
        else:
            _WINDOW_SIZE_CACHE.pop((serial, int(display_id)), None)


def get_cached_anim_scale(serial: str, force_refresh: bool = False) -> Optional[float]:
    now = time.monotonic()
    with _CACHE_LOCK:
        if not force_refresh and serial in _ANIM_SCALE_CACHE:
            val, ts = _ANIM_SCALE_CACHE[serial]
            if (now - ts) < _ANIM_SCALE_TTL_SEC:
                return val
    res = run_adb(["shell", "settings", "get", "global", "animator_duration_scale"], serial=serial, check=False)
    raw = (res.stdout or "").strip()
    scale: Optional[float]
    try:
        scale = float(raw) if raw and raw != "null" else 1.0
    except ValueError:
        scale = None
    with _CACHE_LOCK:
        _ANIM_SCALE_CACHE[serial] = (scale, now)
    return scale


def invalidate_anim_scale(serial: Optional[str] = None) -> None:
    with _CACHE_LOCK:
        if serial is None:
            _ANIM_SCALE_CACHE.clear()
        else:
            _ANIM_SCALE_CACHE.pop(serial, None)


def get_cached_fg_app(serial: str, display_id: int = 0) -> Optional[str]:
    key = (serial, int(display_id or 0))
    with _CACHE_LOCK:
        entry = _FG_APP_CACHE.get(key)
    if entry is None:
        return None
    pkg, ts = entry
    if (time.monotonic() - ts) < _FG_APP_TTL_SEC:
        return pkg
    return None


def set_cached_fg_app(serial: str, pkg: Optional[str], display_id: int = 0) -> None:
    cleaned = (pkg or "").strip()
    if serial and cleaned:
        key = (serial, int(display_id or 0))
        with _CACHE_LOCK:
            _FG_APP_CACHE[key] = (cleaned, time.monotonic())


def invalidate_fg_app(serial: Optional[str] = None, display_id: Optional[int] = None) -> None:
    with _CACHE_LOCK:
        if serial is None:
            _FG_APP_CACHE.clear()
        elif display_id is None:
            for key in [k for k in _FG_APP_CACHE if k[0] == serial]:
                _FG_APP_CACHE.pop(key, None)
        else:
            _FG_APP_CACHE.pop((serial, int(display_id)), None)


def _ime_state_file(serial: str) -> Path:
    safe_serial = re.sub(r"[^A-Za-z0-9_.-]", "_", serial)
    cache_dir = Path(tempfile.gettempdir()) / "android-autopilot"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{safe_serial}-orig-ime.txt"


def _is_test_ime(ime_id: str) -> bool:
    lower = (ime_id or "").lower()
    return any(marker in lower for marker in _ADB_IME_MARKERS)


def record_original_ime(serial: str) -> Optional[str]:
    """Record the device's original default IME (ignoring AdbKeyboard/FastInputIME)."""
    if serial in _ORIGINAL_IME_MEM:
        return _ORIGINAL_IME_MEM[serial]
    state_file = _ime_state_file(serial)
    if state_file.exists():
        saved = state_file.read_text(encoding="utf-8").strip()
        if saved and not _is_test_ime(saved):
            _ORIGINAL_IME_MEM[serial] = saved
            return saved

    res = run_adb(["shell", "settings", "get", "secure", "default_input_method"], serial=serial, check=False)
    current = (res.stdout or "").strip()
    if current and current != "null" and not _is_test_ime(current):
        _ORIGINAL_IME_MEM[serial] = current
        try:
            state_file.write_text(current, encoding="utf-8")
        except OSError:
            pass
        return current
    return None


def get_recorded_ime(serial: str) -> Optional[str]:
    if serial in _ORIGINAL_IME_MEM:
        return _ORIGINAL_IME_MEM[serial]
    state_file = _ime_state_file(serial)
    if state_file.exists():
        saved = state_file.read_text(encoding="utf-8").strip()
        if saved and not _is_test_ime(saved):
            _ORIGINAL_IME_MEM[serial] = saved
            return saved
    return None


def restore_original_ime(serial: str, fallback_to_system_ime: bool = False) -> Optional[str]:
    """Restore previously recorded default IME via `ime set`, returning the restored IME id or None.

    When no recorded IME exists and `fallback_to_system_ime=True`, checks whether the current
    default IME is a test/ADB IME (`_ADB_IME_MARKERS`) and switches back to the first available
    non-test system IME from `adb shell ime list -s`.
    """
    orig = get_recorded_ime(serial)
    if orig:
        res = run_adb(["shell", "ime", "set", orig], serial=serial, check=False)
        if res.returncode == 0:
            return orig
        return None

    if not fallback_to_system_ime:
        return None

    cur_res = run_adb(["shell", "settings", "get", "secure", "default_input_method"], serial=serial, check=False)
    current = (cur_res.stdout or "").strip()
    if not current or current == "null" or not _is_test_ime(current):
        return None

    list_res = run_adb(["shell", "ime", "list", "-s"], serial=serial, check=False)
    if list_res.returncode != 0:
        return None
    candidates = [ln.strip() for ln in (list_res.stdout or "").splitlines() if ln.strip()]
    system_ime = next((ime for ime in candidates if not _is_test_ime(ime)), None)
    if not system_ime:
        return None

    set_res = run_adb(["shell", "ime", "set", system_ime], serial=serial, check=False)
    if set_res.returncode == 0:
        return system_ime
    return None


def restore_all_recorded_imes() -> dict[str, Optional[str]]:
    restored: dict[str, Optional[str]] = {}
    for serial in list(_ORIGINAL_IME_MEM.keys()):
        restored[serial] = restore_original_ime(serial)
    return restored
