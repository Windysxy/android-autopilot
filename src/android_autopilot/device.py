from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Optional

import uiautomator2 as u2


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
    adb = shutil.which("adb")
    if adb:
        return adb
    candidates = [
        os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
        os.path.expanduser("~/Android/Sdk/platform-tools/adb"),
    ]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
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


def connect_u2(serial: Optional[str] = None) -> tuple[str, u2.Device]:
    resolved = resolve_serial(serial)
    device = u2.connect(resolved)
    return resolved, device
