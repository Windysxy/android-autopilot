---
name: android-autopilot
description: Fast, semantic-first Android UI automation and debugging using the `android-autopilot` (`aap`) CLI. Use whenever automating, inspecting, tapping, typing, or verifying UI and system state on a connected Android phone, tablet, or emulator via ADB instead of slow raw `adb screencap` + coordinate guessing.
---

# Android Autopilot (`aap`)

Use `aap` (`android-autopilot`) for all Android device interaction and debugging. It runs over persistent `uiautomator2` + ADB so semantic UI inspection and clicks take ~50–200ms instead of multi-second screenshot + coordinate math loops.

## Core Operating Rules (Semantic-First)

1. **NEVER start with a raw `adb screencap` just to find where to tap.**
   - Run `aap tree -i` (or `aap tree`) first to inspect the pruned semantic UI tree.
   - Tap directly by cached index (`aap click --index N`), `resource-id` (`aap click --id <short_id>`), `text` (`aap click --text "..."`), or `content-desc` (`aap click --desc "..."`).
2. **Inspect structured state before guessing why something failed.**
   - Run `aap state --pkg <package>` to see top Activity, screen orientation, active notifications (including Android 16+ `shortCriticalText` / `PROMOTED_ONGOING`), and recent `logcat` errors in one call.
3. **Replace blind `sleep` with conditional waits.**
   - Use `aap wait --text "..."` or `aap wait --activity MainActivity` instead of `sleep 3`.
4. **Use `aap snap` ONLY for visual verification or non-tree surfaces.**
   - Visual checks (layout truncation, colors, Super Island capsule, home widgets): `aap snap` (downscaled JPEG, fast).
   - Hard-to-locate custom views / launcher widgets: `aap snap --som` overlays `#N` Set-of-Mark boxes directly onto the downscaled screenshot and caches those exact indices — then call `aap click --index N` with zero pixel math.
5. **Run `aap doctor` first on a new device (and `aap prep` when suboptimal).**
   - `aap doctor` is read-only and checks host `adb`, device authorization, Android API level, lockscreen/wakefulness, OEM input-injection permission, `uiautomator2` health, and animation/stay-awake settings.
   - If `aap doctor` or any command surfaces an `[ERROR]` or `[WARN]` requiring user action (e.g. `device_unauthorized`, `input_injection_denied` on Xiaomi/OPPO/vivo, `device_locked`, `secure_flag_or_screen_off`), **relay the exact remediation hint to the user immediately** instead of retrying blindly.
   - If `aap doctor` warns `animations_enabled` or `stay_awake_disabled`, run `aap prep` once for ~25–40% faster, rock-solid sessions.
   - If `aap tree` warns `opaque_ui_surface` (Unity/Unreal/Canvas game), switch to `aap snap` + `aap click --xy`.
   - If `aap open` fails with `activity_not_exported`, launch the app package (`aap open <pkg>`) and navigate via UI, or add a debug-only DeepLink in `src/debug/`.

## Command Quick Reference

```bash
# 1. Diagnose & prepare device
aap doctor                   # Read-only pre-flight check (host + OEM perms + optimal hints)
aap devices
aap prep                     # Disable animations + USB stay-awake + verify u2 & input perms

# 2. Fast semantic UI navigation (no screenshots needed)
aap tree                     # Pruned UI tree + caches indices [1..N]
aap tree -i                  # Interactive elements only (buttons, toggles, inputs)
aap click --index 3          # Tap cached element [3] (~30-80ms)
aap click --text "设置"      # Tap by exact text (add -c for substring)
aap click --id widget_toggle_btn
aap click --desc "返回" -c
aap type "hello 中文" --id search_input --clear --enter
aap scroll-to --text "高级设置" --click
aap swipe up
aap key back                 # back | home | recent | enter

# 3. Wait & jump directly
aap open com.example.app
aap open "app://debug/page?tab=2"
aap wait --activity TrafficStatsActivity --timeout 5
aap wait --text "运行中" --timeout 5

# 4. Structured state & logs
aap state --pkg com.example.app
aap notifs --pkg com.example.app
aap logcat --pkg com.example.app -n 50 -l E

# 5. Visual verification & Set-of-Mark fallback
aap snap                     # Fast 1080px JPEG screenshot
aap snap --som               # Screenshot + #N bounding boxes + element legend

# 6. Install APK
aap install path/to/app-debug.apk --launch com.example.app

# 7. Eliminate per-command startup latency (v0.2: batch & local Unix-socket daemon)
aap daemon start             # Start persistent local daemon; all `aap` calls auto-route through it
aap daemon status            # Inspect daemon PID, uptime, cached u2 devices
aap daemon stop              # Stop daemon (also auto-exits after 30 min idle)
aap batch -c 'open com.example.app; wait --activity MainActivity; click --text "设置"; wait --activity SettingsActivity; tree -i'
aap batch - <<'EOF'          # Or pipe multi-line commands / JSON array via stdin
open com.example.app
wait --activity MainActivity --timeout 5
click --text "设置"
wait --activity SettingsActivity --timeout 5
tree -i
EOF
```

## Multi-Device, Slow-Device & JSON Mode

- Target a specific device with `-s <serial>` (or set `ANDROID_SERIAL`).
- Pass `--no-daemon` (or `AAP_NO_DAEMON=1`) to bypass a running local daemon for a specific call.
- On multi-step debugging sessions, run `aap daemon start` once (or combine steps with `aap batch`) to cut 5-step end-to-end latency from ~4.9s down to **~1.5–2.0s**.
- On laggy/low-end devices or heavy emulators, pass `--slow` (or `--timeout-scale 2.5` / `AAP_TIMEOUT_SCALE=2.0`) before the subcommand (`aap --slow click --text "设置"`): scales waits, dynamic bounds-stability settling, input-focus polling, and scroll settling without slowing down fast devices.
- Pass `--json` before the subcommand (`aap --json tree`, `aap --json click --text "设置"`) for structured machine parsing.

## Troubleshooting

- **`INJECT_EVENTS` / click denied on Xiaomi / HyperOS**: Enable **Settings → Developer options → USB debugging (Security settings)** on the device, then re-run `aap prep`.
- **Element index not found**: `aap click --index N` reads the cache from the most recent `aap tree` or `aap snap --som`. Re-run `aap tree` after any screen transition.
- **Target off-screen in a list**: Use `aap scroll-to --text "..." --click` instead of blind `swipe` loops.
