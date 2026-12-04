from PIL import Image

from android_autopilot.diagnostics import (
    detect_inject_events_error,
    detect_non_exported_error,
    detect_opaque_surface,
    is_solid_black_image,
    oem_input_permission_hint,
)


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
