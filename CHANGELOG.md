# Changelog

All notable changes to `android-autopilot` will be documented in this file.

## [0.2.0] - 2026-12-07

### Added
- **`aap batch`**: Single-process multi-step command execution (`-c "cmd1; cmd2"`, `-f file`, or stdin lines / JSON array of strings or step objects) reusing one persistent `uiautomator2` connection and pre-resolved serial.
- **`aap daemon` (`start` / `stop` / `status`)**: Local Unix domain socket daemon (`0600` permissions, 30-min idle auto-shutdown) with cached `u2.Device` connections and transparent auto-routing from the stdlib-only `entrypoint.py` (~25ms client overhead, zero `click`/`uiautomator2`/`Pillow` import on the client side; bypassable via `--no-daemon` or `AAP_NO_DAEMON=1`).
- **Lazy heavy imports**: Deferred `uiautomator2`, `Pillow`, and auxiliary modules so non-u2 commands (`key`, `state`, `wait --activity`, `click --index`, `devices`) avoid ~180ms cold import tax even without the daemon.

### Fixed
- **OEM zoom-in collapsed sliver & off-screen slide-in click protection**: `_wait_bounds_stable` now validates all 4 rect edges, rejects `<12px` collapsed pre-zoom frames (e.g. HyperOS 4px opening animation slivers), and waits for off-screen slide-in transition rects (`cx >= screen_width`) to enter the visible viewport before tapping — achieving 100% (12/12) pass rate at default 1.0x animations even under sub-2s `batch`/`daemon` execution.

### Performance (Xiaomi Pad 7 Ultra, 5-step / 11-command E2E)
- `aap batch` (single process, no daemon): **3.75s** @ 1.0x / **2.40s** @ 0.0x (down from 6.58s / 4.92s in v0.1.0).
- `aap daemon` + 11 standalone `aap` calls (zero workflow change): **3.13s** @ 1.0x / **1.99s** @ 0.0x.
- `aap daemon` + `aap batch`: **3.14s** @ 1.0x / **1.56s** @ 0.0x (**3.15× faster** than v0.1.0, **5.20× faster** than Raw ADB pure device / **~9.0×** incl. VLM).

## [0.1.0] - 2026-12-07

### Added
- **`android-autopilot` (`aap`) CLI**: Semantic-first Android UI automation & debugging CLI built on persistent `uiautomator2` + ADB (`devices`, `doctor`, `prep`, `tree`, `click`, `type`, `swipe`, `scroll-to`, `wait`, `key`, `open`, `snap`, `state`, `logcat`, `notifs`, `install`).
- **Pre-flight diagnostics & runtime environment hints**: `aap doctor` read-only environment check + OEM-specific `INJECT_EVENTS` remediation (Xiaomi/OPPO/vivo/Huawei), `opaque_ui_surface`, `secure_flag_or_screen_off`, and `activity_not_exported` detection.
- **Adaptive anti-lag resilience**: `--slow` / `--timeout-scale` / `AAP_TIMEOUT_SCALE`, dynamic bounds-stability settling (`_wait_bounds_stable`), focus-aware typing (`_wait_input_focused` with global fallback when search triggers navigate away), scroll-end early stop, and transient `dump_hierarchy` retry.
- **Dual Agent Skills**:
  - `skills/android-autopilot/SKILL.md` (external semantic-first device control)
  - `skills/android-ai-friendly/SKILL.md` + `references/templates.md` (zero-leakage `src/debug/` direct routing, `DebugBridgeProvider`, `debug-map.json`, single-ABI fast builds, Release audit)
- **Plugin & Skill distribution manifests**: `.claude-plugin/marketplace.json` and `.claude-plugin/plugin.json` alongside standard `skills/*/SKILL.md` layout (`skills.sh` compatible).
- **On-device benchmark reports**: `docs/benchmark-report.md` and `docs/ai-friendly-benchmark-report.md` covering Android 17 flagship tablet + Android 11 low-spec emulator validation.
