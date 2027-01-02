---
name: android-autopilot
description: Fast, semantic-first Android UI automation and debugging using the `android-autopilot` (`aap`) CLI. Use whenever automating, inspecting, tapping, typing, or verifying UI and system state on a connected Android phone, tablet, or emulator via ADB instead of slow raw `adb screencap` + coordinate guessing.
---

# Android Autopilot (`aap`)

Use `aap` (`android-autopilot`) for all Android device interaction and debugging. It runs over persistent `uiautomator2` + ADB so semantic UI inspection and clicks take ~50–200ms instead of multi-second screenshot + coordinate math loops.

## Core Operating Rules (Semantic-First)

1. **NEVER start with a raw `adb screencap` just to find where to tap.**
   - Run `aap observe` (adaptive: returns lightweight text tree when semantics are clean, automatically attaches JPEG/SoM when hybrid/WebView/unlabeled blind spots are detected) or `aap tree -i` first.
   - Tap directly by cached index (`aap click --index N`), universal label (`aap click --label "..."` — matches BOTH `text` and `content-desc` and prefers clickable nodes/ancestors!), `resource-id` (`aap click --id <short_id>`), `text`, or `content-desc`.
   - Use `--clickable` or `--instance N` when multiple elements share identical labels.
   - For typing into Jetpack Compose, WebView, or unlabeled inputs without a `resource-id`, use `aap type "TEXT" --xy X,Y` (symmetric with `click --xy`). Pure ASCII + `--xy` (without `--clear`/`--use-ime`) degrades cleanly to pure ADB even if `uiautomator2` is unavailable.
   - **4-tier text input & scrcpy control fast path**: When `aap daemon start --stream` is running (uses bundled `scrcpy-server-5.0.1.jar`, no separate host `scrcpy` install needed; override via `AAP_SCRCPY_SERVER_JAR`), `click`, `scroll-to --click`, and `swipe` automatically route over the persistent `scrcpy` control socket (`input_backend="scrcpy_control"`, ~1–5ms) and fall back transparently to `adb shell input` if unavailable. `aap type` follows 4 tiers: (1) safe ASCII via `scrcpy_inject_text` (or `adb input text`), (2) native Accessibility `ACTION_SET_TEXT`, (3) `scrcpy_clipboard_paste` (handles Unicode/Compose/WebView without IME switch, waits for `ACK_CLIPBOARD`, restores backup clipboard after 300ms), and (4) `AdbKeyboard` fallback (auto-restores original system IME by default via `--restore-ime`; pass `--keep-ime` only for rapid consecutive Unicode inputs).
   - **Observation-bound `--state` OCC & `--space capture` coordinate scaling**: `aap tree` and `aap observe` print `[state=st_xxxxxxxx]` in their header line (with zero extra ADB calls) and pin the corresponding stream frame in memory (`_STATE_RING`). Pass `--state st_xxxxxxxx` to `click` / `type` / `swipe` to guard against stale UI, orientation flips (`stale_state_ref`), or popup window occlusion (`blocked_by_new_window`) in `<= 20ms` when `--stream` is active (auto-following small DPI-adaptive layout shifts via lazy `u2` fallback if the local ROI changed). Whenever passing pixel coordinates read from a downscaled screenshot (`aap snap --preset agent`), ALWAYS pass `--space capture` on `click --xy`, `type --xy`, or `swipe --from/--to` so `aap` scales them to physical screen pixels once at entry without manual math or double-scaling.
   - **Never blindly retry `uncertain_action_outcome` (exit code 2)**: When a write command loses its daemon connection AFTER dispatch, `aap` refuses to silently replay it and exits `2` with `uncertain_action_outcome`. Always re-run `aap observe` / `aap tree` / `aap state` to reconcile what happened before deciding whether to retry.
   - **Verify completion with `aap verify` / `batch --verify-pkg`**: Never declare a flow or test complete purely from sending the last click. Use `aap verify --pkg <pkg> --mark` before a flow and `aap verify --pkg <pkg> [--text T|--id ID|--label L]` after (or `aap batch --verify-pkg <pkg>`) to verify live UI state, zero post-checkpoint crashes/ANRs across `main,system,crash` buffers, zero crash-restarts (`pid_restarted=False`), and recording visual health (`black_frame_count`, `white_frame_count`, `flash_count`).
   - **Host-side `DaemonPolicy` safety gate & Trust Boundary**: Start a guarded daemon with `aap daemon start --stream --policy policy.json` (`allow_pkgs`, `readonly_pkgs`, `block_labels`, `allow_search_input`, `allow_escape_keys`). Policy is frozen in the host daemon (cannot be overridden by client `AAP_*` env vars; starting with a conflicting `--policy` returns `daemon_policy_mismatch`). *Trust boundary*: `DaemonPolicy` is an in-band deterministic guardrail against UI prompt injection, accidental destructive clicks, and cross-app drift when acting through `aap`; OS-level shell sandboxing remains the host coding agent's responsibility.
2. **Inspect structured state before guessing why something failed.**
   - Run `aap state --pkg <package>` for a compact 3-line summary (top Activity, pixel screen size/orientation, wake state, notification/error counts; pass `--log-lines N` to include error logcat lines, or `--json` for full JSON).
   - Run `aap notifs --pkg <package>` for compact one-line-per-notification output (including Android 16+ `shortCriticalText` / `PROMOTED_ONGOING`).
3. **Replace blind `sleep` with conditional or visual-convergence waits.**
   - Use `aap wait --text "..."` or `aap wait --activity MainActivity --settle` instead of `sleep 3` (`--settle` / `--settle-ms` waits for hierarchy digest stability so animations finish before the next `tree`).
   - On opaque/animated/video surfaces where hierarchy dumps are slow or absent, use `--wait-stable` (on `click`, `swipe`, or `wait`) with optional `--roi x,y,w,h`, `--max-ms 850`, `--mad-threshold 1.5`, and `-o <path>` (saves the converged final frame directly with 0 extra capture!).
   - Need a clean cold start before waiting? Use `aap open <pkg|pkg/.Act> --cold` or `--restart` (runs `am force-stop` first, aligned with `iap open`).
4. **Use `aap snap` ONLY for visual verification or non-tree surfaces, protect coordinate taps with `--guard-ref`, and handle `hierarchy_timeout` cleanly.**
   - Plain visual checks (layout truncation, colors, Super Island capsule, home widgets): `aap snap --preset agent` (`540px/q60`, lowest VLM token cost) or `--preset fast` (`720px/q70`), or set `AAP_SNAP_PRESET=agent`. Without `--som`, `aap snap` **skips `uiautomator2` hierarchy & RPC completely**: when `aap daemon start --stream` is active it reads directly from memory (`capture_backend="stream_slot"` + `frame_id`), otherwise it uses lightweight `adb exec-out screencap -p`.
   - **Prevent TOCTOU mis-clicks**: pass `--guard-ref <frame_id|snap_path>` (and optional `--guard-pkg/--guard-app <pkg>`, `--roi-radius 0.08`, `--guard-threshold 8.0`, `--on-change-out <path>`) to `aap click`. It verifies foreground package (`guard_fg_app_changed`, reporting `expected_app`/`current_app`) and local click-centered ROI MAD (`guard_roi_changed`) under a per-device cross-process write mutex (`device_busy` on contention) — ignoring unrelated background video motion outside the clicked button!
   - Hard-to-locate custom views / launcher widgets: `aap snap --som` overlays `#N` Set-of-Mark boxes directly onto the downscaled screenshot and caches those exact indices — then call `aap click --index N` with zero pixel math.
   - `aap tree`, `aap observe`, and `aap snap --som` support `--dump-timeout <sec>` (default `6s`, or env `AAP_DUMP_TIMEOUT`). On live video / high-FPS / continuously animated screens where hierarchy dumping times out, they return `hierarchy_timeout`, auto-attach a lightweight fallback screenshot, and prompt switching to `aap click --xy X,Y` or `aap type "..." --xy X,Y`.
5. **Run `aap doctor` first on a new device (and `aap unlock` / `aap prep` when needed).**
   - `aap doctor` is read-only and checks host `adb`, device authorization, Android API level, lockscreen/wakefulness, OEM input-injection permission, `uiautomator2` health, and animation/stay-awake settings.
   - To wake/unlock safely, use `aap unlock` (idempotent when already awake & unlocked; automatically wakes and dismisses non-secure swipe lockscreens without asking the user).
   - For a secure PIN/password lockscreen where the user has pre-configured an environment variable, run `aap unlock --pin-env <ENV_VAR>` (reads PIN only from env, never accepts a plaintext `--pin` CLI flag, makes **at most one attempt** to avoid lockout, and automatically bypasses `aap daemon` locally so secrets never cross the Unix socket). Pattern locks (`unsupported_credential_type`) or missing env vars still require asking the user to unlock manually.
   - If `aap doctor` or any command surfaces an `[ERROR]` or `[WARN]` genuinely requiring user action (e.g. `device_unauthorized`, `input_injection_denied` on Xiaomi/OPPO/vivo, `secure_lockscreen` without `--pin-env`, `secure_flag_or_screen_off`), **relay the exact remediation hint to the user immediately** instead of retrying blindly.
   - If `aap doctor` warns `animations_enabled` or `stay_awake_disabled`, run `aap prep` once for ~25–40% faster, rock-solid sessions. After testing, `aap prep --restore` restores the saved snapshot — or, if the snapshot is missing, automatically resets all 3 animation scales to `1.0` (`restored_from_fallback(1.0)`) and switches any lingering AdbKeyboard back to the system IME.
   - If `aap tree` warns `opaque_ui_surface` (Unity/Unreal/Canvas game), switch to `aap snap` + `aap click --xy` / `aap type --xy` (or pass `--stop-on-opaque` to `aap batch` to abort remaining steps immediately with an auto-captured screenshot).
   - If `aap open` fails with `activity_not_exported`, launch the app package (`aap open <pkg>`) and navigate via UI, or add a debug-only DeepLink in `src/debug/`.

## Command Quick Reference

```bash
# 1. Diagnose, unlock & prepare device
aap doctor                   # Read-only pre-flight check (host + OEM perms + optimal hints)
aap devices
aap unlock                   # Idempotent wake + non-secure swipe dismiss (no-op if already unlocked)
aap unlock --pin-env PIN_VAR # Secure PIN/password unlock via env var only (single attempt, bypasses daemon)
aap prep                     # Snapshots original anim/stay-on, disables anims, sets stayon true (AC/USB/wireless), dismisses non-secure lockscreen
aap prep --restore           # Restores saved snapshot (missing snapshot -> fallback 1.0 + restored_from_fallback(1.0)) & cleans up lingering AdbKeyboard
aap --agent-help             # Print <20-line cheat sheet for sub-agent system prompts

# 2. Fast semantic UI navigation (no screenshots needed)
aap observe                          # Adaptive: delays 400ms on loading WebView; tree-only when text-rich; timeout -> fallback snap
aap observe --preset fast --dump-timeout 6
aap tree                             # Pruned UI tree (auto-retries mid-transition; filters off-screen & occluded)
aap tree -i --settle --dump-timeout 6
aap click --index 3 --state st_9c4e12ab # OCC-checked tap against observed state (<=20ms with --stream)
aap click --xy 270,900 --space capture  # Auto-scale downscaled capture coordinates to physical pixels
aap click --label "设置"             # Universal match (text OR content-desc, clickable-first!)
aap click --text "设置" --clickable --instance 0
aap click --id widget_toggle_btn
aap click --desc "返回" -c
aap type "hello" --id search_input                  # Pure ASCII skips IME switching
aap type "hello" --xy 540,320                       # Coordinate focus (Compose/WebView/no-id; pure ASCII degrades to pure ADB if u2 fails)
aap type "中文" --id search_input                   # AdbKeyboard fallback auto-restores system IME by default (--restore-ime)
aap type "中文" --id search_input --keep-ime        # Keep AdbKeyboard during rapid consecutive Unicode typing
aap scroll-to --label "高级设置" --container-id list --scale 0.75 --duration-ms 300 --click
aap swipe up --id wheel_year                        # Swipe inside a specific wheel/control bounds
aap swipe --from 180,1200 --to 180,900 --duration-ms 250
aap key back                 # back | home | recent | enter | wakeup (auto-dismisses non-secure curtain) | unlock

# 3. Wait & jump directly
aap open com.example.app
aap open com.example.app --cold             # Force-stop + clean cold launch (or --restart for slightly longer stop settle)
aap open com.example.app/.MainActivity --restart
aap open "app://debug/page?tab=2"
aap wait --activity TrafficStatsActivity --settle --timeout 5
aap wait --text "加载中" --gone --settle-ms 300 --timeout 5

# 4. Compact state, logs & deterministic post-action verification (add global `--json` for full JSON)
aap state --pkg com.example.app              # 3-line summary (skips logcat by default)
aap state --pkg com.example.app --log-lines 10
aap notifs --pkg com.example.app
aap logcat --pkg com.example.app -n 50 -l E
aap verify --pkg com.example.app --mark      # Snapshot device-clock epoch + PIDs before a test flow
aap verify --pkg com.example.app --text "设置"  # Verify live UI + 0 new crashes/ANRs + no PID restart + visual health

# 5. Visual verification, TOCTOU guard, visual settling & Set-of-Mark fallback
aap snap --preset agent -o /tmp/before.jpg        # 540px/q60; uses daemon stream FrameSlot if active, else adb screencap
aap snap --som --dump-timeout 6                   # Screenshot + #N bounding boxes + element legend (degrades cleanly on timeout)
aap click --xy 540,1800 --guard-ref /tmp/before.jpg --on-change-out /tmp/changed.jpg --wait-stable -o /tmp/after.jpg
aap wait --wait-stable --roi 0.0,0.1,1.0,0.8 --max-ms 850 --mad-threshold 1.5 -o /tmp/settled.jpg

# 6. Install APK
aap install path/to/app-debug.apk --launch com.example.app

# 7. Eliminate per-command latency, scrcpy control/stream FrameSlot, sessions & annotated recording
aap daemon start --stream --policy ./policy.json                 # Bundled scrcpy-server 5.0.1 + frozen host safety policy
aap -S qa1 daemon start --stream                                 # Isolated session (socket, tree cache, recording state; env AAP_SESSION)
aap daemon stream status     # Inspect active background video streams & `control_ready` (`daemon stream start|stop|status`)
aap daemon status            # Inspect daemon PID, uptime, cached u2 devices, active streams (`control_ready`) & recordings
aap daemon status --check    # Exit 0 if running, exit 1 if stopped (works in text & `--json` modes)
aap daemon stop              # Stop daemon (also stops streams/recordings, restores recorded IME)
aap record start -o /tmp/run.mp4 --max-size 540 --fps 20 --annotate  # Tee from FrameSlot + burn click/swipe/guard/anomaly overlays on stop
aap record stop              # Finalize MP4 + 48x48 temporal analysis; offline `--annotate` runs outside daemon exec_lock!
aap record analyze /tmp/run.mp4                                  # Offline 0-token temporal anomaly scan on any MP4
aap batch -c '[{"cmd": "click", "label": "Next", "fallbacks": [{"xy": [540, 1800]}]}]'  # Structured fallback selectors (`fallback_used`)
aap batch --verify-pkg com.example.app -c 'open com.example.app --cold; sleep 0.3; wait --activity MainActivity --settle; click --text "设置"; tree -i'  # Auto-checkpoint + verify receipt; hard-aborts tail on guard/policy blocks even with --continue-on-error
aap batch --stop-on-opaque -c 'open com.game.app; observe; click --label "Play"' # Aborts on opaque_ui_surface + attaches screenshot; batch summarizes all `snapshots` & total elapsed_ms
aap batch - <<'EOF'          # Or pipe multi-line commands / JSON array via stdin (failed steps report top_app)
open com.example.app
wait --activity MainActivity --settle --timeout 5
click --text "设置"
wait --activity SettingsActivity --settle --timeout 5
tree -i
EOF
```

## Multi-Device, Slow-Device & JSON Mode

- Target a specific device with `-s <serial>` (or set `ANDROID_SERIAL`), target a specific display with `-d <display_id>` / `--display <display_id>`, and isolate parallel agent runs with `-S <session>` / `--session <session>` (or `AAP_SESSION`, max 32 alphanumeric/`_`/`-` chars; isolates daemon socket, tree cache, and recording state while keeping default paths unchanged when omitted).
- Pass `--no-daemon` (or `AAP_NO_DAEMON=1`) to bypass a running local daemon for a specific call. `aap unlock` (and any `aap batch` referencing `unlock` / `--pin-env`) always bypasses the daemon automatically so PIN environment variables never leave the local process.
- On multi-step debugging sessions, run `aap daemon start --stream` once (or combine steps with `aap batch`) to cut 5-step end-to-end latency from ~4.9s down to **~1.5–2.0s**, enable ~1–5ms `scrcpy` control taps/swipes/typing, and unlock 0-extra-load `FrameSlot` snaps & `--wait-stable` convergence (static live screens converge immediately with `final_mad=0.0` without `adb screencap` fallback). Use `aap daemon status --check` in scripts to test readiness cleanly by exit code.
- On laggy/low-end devices or heavy emulators, pass `--slow` (or `--timeout-scale 2.5` / `AAP_TIMEOUT_SCALE=2.0`) before the subcommand (`aap --slow click --text "设置"`): scales waits, dynamic bounds-stability settling, input-focus polling, and scroll settling without slowing down fast devices.
- Pass `--json` before the subcommand (`aap --json tree`, `aap --json state`, `aap --json notifs`) for structured machine parsing.
- Configure global defaults for multi-agent setups via `AAP_SESSION`, `AAP_DUMP_TIMEOUT` (default `6` seconds), `AAP_LOCK_TIMEOUT` (default `10` seconds for per-device write mutex), `AAP_SNAP_PRESET=agent`, `AAP_SNAP_MAX_WIDTH=540`, `AAP_SNAP_QUALITY=60`, and `AAP_SCRCPY_SERVER_JAR` (all `AAP_*` env vars except `AAP_DAEMON_SOCKET`/`AAP_NO_DAEMON` plus `ANDROID_SERIAL` are forwarded transparently through `aap daemon`).

## Troubleshooting

- **Android 16/17 (API 36+) `uiautomator2 >= 3.17.0` `u2dir/u2.apk` push error**: `aap doctor` detects this automatically (`u2_android17_incompatible`). Ensure `uiautomator2>=3.2.0,<3.17.0` is installed.

- **`INJECT_EVENTS` / click denied on Xiaomi / HyperOS**: Enable **Settings → Developer options → USB debugging (Security settings)** on the device, then re-run `aap prep`.
- **`hierarchy_timeout` on video/live/animated screens**: Live surfaces often block `uiautomator2` XML dumps. Use the auto-attached fallback screenshot with `aap click --xy X,Y` / `aap type "..." --xy X,Y`, or tune `--dump-timeout` / `AAP_DUMP_TIMEOUT`.
- **Long Jetpack Compose lazy lists stopping early or missing items**: Use `aap scroll-to --label "..." --scale 0.75 --duration-ms 300 --click`. `scroll-to` requires two consecutive unchanged visible-node snapshots before declaring end-of-list and falls back to the nearest clickable ancestor when clicking a non-clickable text child.
- **Element index not found**: `aap click --index N` reads the cache from the most recent `aap tree` or `aap snap --som`. Re-run `aap tree` after any screen transition.
- **Target off-screen in a list**: Use `aap scroll-to --text "..." --click` instead of blind `swipe` loops.
