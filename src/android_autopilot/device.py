from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import uiautomator2 as u2

_ADB_PATH_CACHE: Optional[str] = None
_U2_CACHE: dict[str, Any] = {}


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


def invalidate_u2(serial: Optional[str] = None) -> None:
    if serial is None:
        _U2_CACHE.clear()
    else:
        _U2_CACHE.pop(serial, None)


def cached_u2_serials() -> list[str]:
    return sorted(_U2_CACHE.keys())
