# Changelog

All notable changes to `android-autopilot` will be documented in this file.

## [0.3.2] - 2026-12-08

### Fixed & Generalized (Deep Multi-Step Validation & Zero-Overfit Structural Hardening)
- **Window Z-order, official `drawing-order`, and effective-bounds occlusion geometry**: Direct children of `<hierarchy>` are separate Android Windows in top-to-bottom z-order, whereas siblings inside a Window are ordered bottom-to-top using Android's official `drawing-order` attribute (handling `elevation` / `bringToFront` overlays that appear earlier in XML). `_effective_opaque_rect()` + `_mark_occluded_within()` compute each sibling's actual real-content bounding region (ignoring empty ViewStub/overlay layout slots and non-overlapping regions), so transparent FAB overlays, empty overlay containers, and disjoint tablet/foldable split-pane drawers never falsely occlude visible UI.
- **Language-agnostic & app-agnostic rendering-surface blind-spot detection**: Replaced app-specific ID / localized string matching with pure Android SDK rendering-surface classes (`SurfaceView`, `TextureView`, `GLSurfaceView`, `WebView`, `FlutterView`, `ReactRootView`, `GeckoView`, `XWalkView`) combined with a `16×16` geometric semantic-coverage grid (`uncovered_surface_ratio >= 0.45`). Works uniformly across Chromium browsers (Edge/Chrome/Brave), mini-programs, Flutter, maps, and custom canvases in any system language without hardcoding resource-ids or locale strings.
- **Safe native Accessibility Unicode fallback**: `aap type` now falls back to unfocused `EditText` via `ACTION_SET_TEXT` only when unambiguous (`count == 1` or explicitly targeted, never guessing field #0 on multi-input forms), recognizes masked password fields (`password=True`) without double-typing, and wraps `INSTALL_FAILED_USER_RESTRICTED` with an actionable `[adb_keyboard_install_blocked]` hint.

## [0.3.1] - 2026-12-08

### Fixed (Cross-App Validation on Xiaomi DeskClock, Settings, Edge, Bilibili & Play Store)
- **Native Accessibility Unicode input (`ACTION_SET_TEXT`)**: `aap type` now prefers `set_text()` for Chinese/Unicode input before falling back to `d.send_keys()` (`AdbKeyboard.apk`), completely avoiding `INSTALL_FAILED_USER_RESTRICTED` on HyperOS/OPPO/vivo and leaving the user's system IME untouched.
- **Eliminated ~1s missing-selector wait on `--label` / `desc` clicks**: `_read_selector_info()` now checks `sel.exists` (~25ms) before reading `sel.info`, avoiding `uiautomator2`'s ~1s implicit wait when `--label` falls through from `text` to `description` (verified on DeskClock `添加闹钟` button).
- **100%-anonymous splash/overlay detection**: `detect_partial_opaque_ui()` now also triggers `partial_opaque_ui` when a screen exposes only 1–2 completely unlabeled interactive nodes (e.g. splash screens or full-screen custom overlays).

## [0.3.0] - 2026-12-08

### Added (P0 / P1 / P2 Real-World One UI & Commercial App Hardening)
- **P0-1 Label fidelity & universal `--label`**: `ui_tree.py` preserves `text` vs `content-desc` provenance during clickable-container label roll-up (`desc`-only children now emit `desc="..."` instead of masquerading as `text="..."`); added `--label` (`-l`) across `click`, `type`, `scroll-to`, `wait`, and `swipe` to match either `text` or `content-desc`.
- **P0-2 Clickable-first matching & disambiguation**: `perform_click` and `scroll-to --click` prioritize `clickable=True` nodes (and resolve clickable ancestors via XML so non-clickable section headers never steal taps from identically-named menu items); added `--clickable` and `--instance N`.
- **P0-3 Targeted `swipe` & scoped `scroll-to`**: `aap swipe` now supports `--id`, `--index`, `--desc`, `--label` (swiping inside a specific date-wheel column or carousel bounds) as well as `--from x1,y1 --to x2,y2 --duration-ms`; `aap scroll-to` adds `--container-id` and `--container-index`.
- **P0-4 Off-screen & multi-Fragment ghost filtering**: `parse_hierarchy_xml` filters out-of-viewport slide-in nodes (with auto-retry in `dump_ui_tree` while a screen is mid-transition) and occluded lower stacked Fragment sibling branches (`--include-offscreen` / `--include-occluded` opt-in); `snap --som` skips `enabled=false` nodes by default (`--include-disabled` opt-in).
- **P1-5 Physical pixel `screen_size` fix**: `aap state` now resolves physical/override pixels via `wm size` + display orientation (or hot cached `u2.window_size()`), fixing Samsung One UI (Android 16/17) reporting logical dp instead of pixels.
- **P1-6 IME auto-record/restore & ASCII fast path**: `aap type` uses `adb shell input text` for safe pure ASCII (zero IME switch), automatically records the original system IME before Unicode input, supports `--restore-ime`, and auto-restores original IME on `aap daemon stop` and new `aap prep --restore`.
- **P1-7 Sub-200ms daemon semantic clicks**: Cached per-serial `window_size` and `animator_duration_scale` + merged single-RPC initial selector check + fast 0.0x animation path cut warm daemon semantic click latency from ~620–720ms down to **~165ms** (and 5-step `daemon + batch` down to **~1.38s**).
- **P2-8 Semantic blind-spot detection & `aap observe`**: `aap tree` computes `anonymous_clickable_ratio` and empty WebView/Flutter/hybrid container detection (`[WARN] partial_opaque_ui`); new `aap observe` returns lightweight text tree when semantics are clear and automatically attaches a downscaled SoM/JPEG screenshot when blind spots or empty trees occur.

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
