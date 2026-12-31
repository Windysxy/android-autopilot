from types import SimpleNamespace

from PIL import Image

from android_autopilot.actions import press_key
from android_autopilot.diagnostics import (
    detect_inject_events_error,
    detect_non_exported_error,
    detect_opaque_surface,
    is_solid_black_image,
    oem_input_permission_hint,
    parse_keyguard_state,
    run_doctor,
)
from android_autopilot.setup_device import dismiss_non_secure_keyguard, prepare_device


def test_oem_hints():
    assert "USB debugging (Security settings)" in oem_input_permission_hint("Xiaomi", "Redmi")
    assert "Disable permission monitoring" in oem_input_permission_hint("OPPO")
    assert "simulated clicks" in oem_input_permission_hint("vivo")


def test_detect_opaque_surface():
    unity_xml = '<hierarchy><node class="android.view.SurfaceView" package="jp.game.unity"/></hierarchy>'
    diag = detect_opaque_surface(unity_xml, interactive_count=0)
    assert diag is not None and diag["code"] == "opaque_ui_surface"
    assert detect_opaque_surface(unity_xml, interactive_count=5) is None


def test_detect_non_exported_error():
    err = "java.lang.SecurityException: Permission Denial: starting Intent ... not exported from uid 10084"
    diag = detect_non_exported_error(err, "")
    assert diag is not None and diag["code"] == "activity_not_exported"


def test_detect_inject_events_error():
    err = "SecurityException: Injecting to another application requires INJECT_EVENTS permission"
    diag = detect_inject_events_error(err, manufacturer="Xiaomi")
    assert diag is not None
    assert diag["code"] == "input_injection_denied"
    assert "Xiaomi" in diag["hint"]


def test_is_solid_black_image():
    black = Image.new("RGB", (64, 64), (0, 0, 0))
    non_black = Image.new("RGB", (64, 64), (10, 20, 30))
    assert is_solid_black_image(black) is True
    assert is_solid_black_image(non_black) is False


def _mock_doctor_env(monkeypatch, prop_stdout: str):
    monkeypatch.setattr("android_autopilot.diagnostics.find_adb", lambda: "/usr/bin/adb")
    monkeypatch.setattr(
        "android_autopilot.diagnostics.list_devices",
        lambda detailed=False: [SimpleNamespace(serial="SER123", state="device")],
    )
    monkeypatch.setattr("android_autopilot.diagnostics.resolve_serial", lambda s: "SER123")

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        if args == ["version"]:
            return SimpleNamespace(returncode=0, stdout="Android Debug Bridge version 1.0.41\n", stderr="")
        if args[:2] == ["shell", "input"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout=prop_stdout, stderr="")

    monkeypatch.setattr("android_autopilot.diagnostics.run_adb", _fake_adb)

    class _FakeU2:
        @staticmethod
        def connect(serial):
            return SimpleNamespace(dump_hierarchy=lambda compressed=False: "<hierarchy/>")

    import sys

    monkeypatch.setitem(sys.modules, "uiautomator2", _FakeU2)


def test_doctor_non_secure_swipe_lockscreen_not_device_locked(monkeypatch):
    prop_stdout = "\n".join(
        [
            "Xiaomi",
            "Xiaomi",
            "25032RP42C",
            "15",
            "35",
            "OS2.0",
            "0",
            "15",
            "mWakefulness=Awake",
            "showing=true",
            "CredentialType: NONE",
            "User \"Owner\" (id=0): deviceLocked=0",
        ]
    )
    _mock_doctor_env(monkeypatch, prop_stdout)
    res = run_doctor("SER123")
    codes = [w["code"] for w in res["warnings"]]
    assert "swipe_lockscreen_showing" in codes
    assert "device_locked" not in codes
    dev_info = res["checks"]["device_info"]
    assert dev_info["credential_type"] == "NONE"
    assert dev_info["keyguard_secure"] is False
    assert dev_info["keyguard_showing"] is True
    assert dev_info["keyguard_locked"] is False


def test_doctor_pin_but_trust_unlocked_reports_swipe_lockscreen(monkeypatch):
    prop_stdout = "\n".join(
        [
            "Google",
            "google",
            "Pixel",
            "15",
            "35",
            "",
            "0",
            "15",
            "mWakefulness=Awake",
            "showing=true",
            "CredentialType: PIN",
            "User \"Owner\" (id=0): deviceLocked=0",
        ]
    )
    _mock_doctor_env(monkeypatch, prop_stdout)
    res = run_doctor("SER123")
    codes = [w["code"] for w in res["warnings"]]
    assert "swipe_lockscreen_showing" in codes
    assert "device_locked" not in codes
    assert res["checks"]["device_info"]["credential_type"] == "PIN"
    assert res["checks"]["device_info"]["keyguard_secure"] is False


def test_doctor_secure_pin_locked_reports_device_locked(monkeypatch):
    prop_stdout = "\n".join(
        [
            "Xiaomi",
            "Xiaomi",
            "25032RP42C",
            "15",
            "35",
            "OS2.0",
            "0",
            "15",
            "mWakefulness=Awake",
            "showing=true",
            "CredentialType: PIN",
            "User \"Owner\" (id=0): deviceLocked=1",
        ]
    )
    _mock_doctor_env(monkeypatch, prop_stdout)
    res = run_doctor("SER123")
    codes = [w["code"] for w in res["warnings"]]
    assert "device_locked" in codes
    assert "swipe_lockscreen_showing" not in codes
    dev_info = res["checks"]["device_info"]
    assert dev_info["credential_type"] == "PIN"
    assert dev_info["keyguard_secure"] is True
    assert dev_info["keyguard_locked"] is True


def test_parse_keyguard_state_missing_fields_fails_closed():
    parsed = parse_keyguard_state("mWakefulness=Awake\nshowing=true\n")
    assert parsed["keyguard_showing"] is True
    assert parsed["credential_type"] is None
    assert parsed["device_locked"] is None
    assert parsed["keyguard_secure"] is True


def test_dismiss_non_secure_keyguard_refuses_secure_lockscreen(monkeypatch):
    cmds: list[list[str]] = []

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        if len(args) >= 2 and "CredentialType:" in args[1]:
            return SimpleNamespace(
                returncode=0,
                stdout="mWakefulness=Awake\nshowing=true\nCredentialType: PIN\ndeviceLocked=1\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)
    res = dismiss_non_secure_keyguard("SER123", sleep_fn=lambda _: None)
    assert res["ok"] is False
    assert res["reason"] == "secure_lockscreen"
    assert not any("swipe" in c for c in cmds)
    assert not any("dismiss-keyguard" in c for c in cmds)
    assert not any(c[-1] == "82" for c in cmds)


def test_dismiss_non_secure_keyguard_swipes_hyperos_curtain(monkeypatch):
    cmds: list[list[str]] = []
    query_count = {"n": 0}

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        if len(args) >= 2 and "CredentialType:" in args[1]:
            query_count["n"] += 1
            showing = "showing=true" if query_count["n"] < 3 else "showing=false"
            return SimpleNamespace(
                returncode=0,
                stdout=f"mWakefulness=Awake\n{showing}\nCredentialType: NONE\ndeviceLocked=0\n",
                stderr="",
            )
        if args == ["shell", "wm", "size"]:
            return SimpleNamespace(returncode=0, stdout="Physical size: 2000x3000\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)
    res = dismiss_non_secure_keyguard("SER123", sleep_fn=lambda _: None)
    assert res["ok"] is True
    assert res["dismissed"] is True
    assert res["method"] == "swipe_up"
    assert ["shell", "wm", "dismiss-keyguard"] in cmds
    assert ["shell", "input", "keyevent", "82"] in cmds
    assert ["shell", "input", "swipe", "1000", "2460", "1000", "660", "280"] in cmds


def test_dismiss_non_secure_keyguard_dismiss_and_menu_sufficient(monkeypatch):
    cmds: list[list[str]] = []
    query_count = {"n": 0}

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        if len(args) >= 2 and "CredentialType:" in args[1]:
            query_count["n"] += 1
            showing = "showing=true" if query_count["n"] == 1 else "showing=false"
            return SimpleNamespace(
                returncode=0,
                stdout=f"mWakefulness=Awake\n{showing}\nCredentialType: NONE\ndeviceLocked=0\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)
    res = dismiss_non_secure_keyguard("SER123", sleep_fn=lambda _: None)
    assert res["ok"] is True
    assert res["dismissed"] is True
    assert res["method"] == "wm_dismiss_keyguard+menu"
    assert not any("swipe" in c for c in cmds)


def test_prepare_device_calls_stayon_true_and_dismiss(monkeypatch, tmp_path):
    monkeypatch.setattr("android_autopilot.setup_device._prep_state_file", lambda s: tmp_path / f"{s}.json")
    cmds: list[list[str]] = []

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        if args[:4] == ["shell", "settings", "get", "global"]:
            return SimpleNamespace(returncode=0, stdout="1.0\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    dismiss_calls: list[str] = []

    def _fake_dismiss(serial, send_wakeup=True):
        dismiss_calls.append(serial)
        return {"ok": True, "dismissed": True, "method": "swipe_up"}

    monkeypatch.setattr("android_autopilot.setup_device.run_adb", _fake_adb)
    monkeypatch.setattr("android_autopilot.setup_device.dismiss_non_secure_keyguard", _fake_dismiss)

    res = prepare_device("DEV_TRUE", None, disable_animations=True, stay_awake=True, restore=False)
    assert res["ok"] is True
    assert ["shell", "svc", "power", "stayon", "true"] in cmds
    assert not any(c == ["shell", "svc", "power", "stayon", "usb"] for c in cmds)
    assert dismiss_calls == ["DEV_TRUE"]
    assert res["checks"]["keyguard"]["dismissed"] is True


def test_press_key_unlock_and_wakeup(monkeypatch):
    cmds: list[list[str]] = []
    dismiss_args: list[tuple[str, bool]] = []

    def _fake_adb(args, serial=None, check=False, timeout=30.0):
        cmds.append(list(args))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _fake_dismiss(serial, send_wakeup=True):
        dismiss_args.append((serial, send_wakeup))
        return {"ok": True, "dismissed": True, "method": "wm_dismiss_keyguard+menu"}

    monkeypatch.setattr("android_autopilot.actions.run_adb", _fake_adb)
    monkeypatch.setattr("android_autopilot.setup_device.dismiss_non_secure_keyguard", _fake_dismiss)

    r_unlock = press_key("SER1", None, "unlock")
    assert r_unlock["ok"] is True
    assert r_unlock["key"] == "unlock"
    assert dismiss_args[-1] == ("SER1", True)

    r_wake = press_key("SER1", None, "wakeup")
    assert r_wake["ok"] is True
    assert r_wake["key"] == "wakeup"
    assert ["shell", "input", "keyevent", "KEYCODE_WAKEUP"] in cmds
    assert dismiss_args[-1] == ("SER1", False)
    assert r_wake["keyguard"]["dismissed"] is True
