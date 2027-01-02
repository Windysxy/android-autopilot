# Changelog

All notable changes to `android-autopilot` will be documented in this file.

## [0.6.0] - 2027-01-02

### Added & Improved
- **写操作防重复触发与非交互终端修复（`protocol: 2` 两阶段握手 + 非 TTY `batch` 路由）**：
  - `entrypoint.py` 与 `daemon.py` 新增向后兼容的 `protocol: 2` 两阶段握手：守护进程拿到执行锁、确认客户端仍在等待（非阻塞 `MSG_PEEK` 探活，避免排队期间已断开的客户端留下“幽灵点击”）后，先回传 `{"phase":"dispatched"}` 再执行命令；未声明 `protocol: 2` 的旧客户端和 `send_daemon_request` 仍完全兼容。
  - 一旦点击、输入、滑动、按键等写操作已进入 `dispatched` 阶段后发生连接断开或超时，`entrypoint.py` 严禁在本地静默重跑，直接返回 `uncertain_action_outcome` 并以退出码 `2` 结束，提醒先重新查看页面状态；查询类只读命令（含 `record status`/`record analyze`）或尚未派发的命令仍安全退回本地执行。
  - 修复在 Claude Code、Cursor、Gemini CLI、Antigravity 等非交互终端（`stdin` 不是 TTY）里执行 `aap batch -c` / `aap batch -f` 时错误绕过 `daemon` 的问题，现在只有真正需要从标准输入读管道的 `batch -` 才走本地执行。
- **批处理文本/JSON 双模硬熔断（`aap batch`）**：修复默认文本模式下拿不到拦截错误码以及 `fallbacks` 绕过守卫继续尝试的问题。`cli.py` 与 `batch.py` 现通过线程局部槽加文本正则双通道提取错误码；只要命中前台切换（`guard_fg_app_changed`）、点击区域变化（`guard_roi_changed`）、页面状态过期（`stale_state_ref`）、新窗口遮挡（`blocked_by_new_window`）、策略拦截（`blocked_by_pkg_policy` / `blocked_by_label_policy`）、结果不确定（`uncertain_action_outcome`）或设备锁超时（`device_busy`），会立即跳过该步 `fallbacks` 并无视 `--continue-on-error` 熔断后续步骤，返回 `aborted_speculative_tail=True`。
- **绑定页面状态的点击预检（`--state` + `_STATE_RING` 固定帧引用）**：
  - `aap tree` 与 `aap observe` 现在无需额外调用 `adb`，直接从已解析的界面树推断前台应用并生成状态编号 `[state=st_xxxxxxxx]`，在守护进程内存中通过按 `(serial, session, display_id)` 分区的 16 槽 `_STATE_RING` 固定保存观测瞬间的视频帧引用（解决 `FrameSlot` 16 帧环形队列在 1 秒多后滚出旧帧的问题）。
  - 给 `click`、`type`、`swipe` 传入 `--state st_xxxxxxxx` 后，开启 `--stream` 时先走内存快路径（比对帧号 → 全图 `48×48` 灰度差 → 点击点局部区域灰度差，全程不连接 `uiautomator2`，横竖屏翻转直接拦截）；仅在未开流或局部画面已变化时才按需连接 `uiautomator2` 抓树，检测新窗口遮挡（`blocked_by_new_window`）并在屏幕自适应容差内自动跟随轻微偏移，超容差或元素消失返回 `stale_state_ref`。
- **统一的截图坐标空间自动换算（`--space screen|capture`）**：为 `click --xy`、`type --xy` 和 `swipe --from/--to` 统一增加 `--space screen|capture`，按 `(serial, session, display_id)` 分区查找最近一次压缩截图与物理屏幕尺寸，在动作入口一次性完成换算（避免 `type` 内部调用 `click` 时二次缩放），越界返回 `coordinate_out_of_bounds`；在平板高分屏上误传压缩图坐标但未加 `--space capture` 时自动给出 `coord_space_warning` 提示。
- **跨重启崩溃核验与完工凭据（`aap verify` / `aap batch --verify-pkg`）**：
  - 新增 `aap verify --pkg <包名>`（支持 `--mark` 打检查点、`--since-state` 锚定时间窗以及 `--text`/`--id`/`--label` 界面断言）与 `aap batch --verify-pkg <包名>`。
  - 通过单条设备端命令 `date +%s.%N; pidof <pkg>` 记录手机本地时钟与进程 PID 列表，扫描 `adb logcat -b main,system,crash -d -v epoch *:E` 三个缓冲区并只统计检查点之后的新日志，准确区分正常冷启动（`cold_started=True`）和崩溃后自动重启换 PID（`pid_restarted=True`），同时汇总 `RecordManager` 刚结束或进行中的录屏画面异常统计（`black_frame_count`、`white_frame_count`、`flash_count`）。
- **宿主机只读安全策略门禁（`DaemonPolicy` / `aap daemon start --policy`）**：
  - 新增 `policy.py` 与 `aap daemon start --policy <policy.json>`（也支持启动前在宿主机环境设置 `AAP_POLICY_FILE` / `AAP_ALLOW_PKGS` / `AAP_READONLY_PKGS` / `AAP_BLOCK_LABELS`）。策略在守护进程启动时冻结为只读对象，客户端无法通过环境变量覆盖或清空；若同会话守护进程已带着不同策略在运行，`daemon start --policy` 会拒绝复用并返回 `daemon_policy_mismatch`。
  - 全面封堵绕过路径：修复 `perform_type` 忽略点击拦截返回值继续输入回车的问题；`block_labels` 同时覆盖按标签/编号点击、`scroll-to --click` 和裸 `click --xy`（结合帧稳定判定复用最多 15 秒内存界面树反查按钮文字，画面变动时自动抓实时树）；`readonly_pkgs` 同步拦截 `type --enter`、`key enter` 等提交按键（支持 `allow_search_input` 放行搜索框）；`allow_pkgs` 覆盖 `click`、`type`、`swipe`、`key`（支持 `allow_escape_keys` 放行返回键）、`scroll-to` 和 `open`。被拦截事件自动记入录屏并在 `--annotate` 下烧录红色拦截框。
- **全局多屏参数（`-d / --display`）**：为 `aap` 顶层命令新增 `-d / --display <ID>` 并透传至界面树抓取、前台应用检查、点击、输入、滑动、核验和批处理链路。

## [0.5.0] - 2027-01-02

### Added & Improved
- **内置 `scrcpy-server` 5.0.1 与高速双向控制通道**：仓库直接内置 `scrcpy-server-5.0.1.jar`（附带 `LICENSE-APACHE-2.0` 与 `NOTICE` 声明，支持 `AAP_SCRCPY_SERVER_JAR` 环境变量覆盖），无需宿主机单独安装 `scrcpy` 即可开启视频流与控制通道。`aap daemon start --stream` 启用双通道模式后，点击（`click`、`scroll-to --click`）和滑动（`swipe`）会优先通过常驻二进制控制连接下发（跳过每次拉起 `adb shell input` 的进程开销），连接断开或不可用时自动退回原有 `adb shell input`。横竖屏旋转时自动同步更新视频映射尺寸，手势异常中断或连接关闭时自动发送 `ACTION_CANCEL` 避免触控卡死。`aap daemon status` 和 `aap doctor` 同步展示 `control_ready` 状态。
- **四级递进文本输入（`aap type`）**：在原有「纯 ASCII 快速输入 → 无障碍 `ACTION_SET_TEXT` → `AdbKeyboard`」之间新增第 3 级 `scrcpy` 剪贴板粘贴通道（`scrcpy_clipboard_paste`）。纯 ASCII 优先走 `scrcpy` 直接注入（毫秒级，无需换输入法）；遇到 Compose、WebView 或 `--xy` 坐标聚焦导致无障碍 `set_text` 失效时，自动走 `scrcpy` 设置剪贴板并触发粘贴（等待设备回传 `ACK_CLIPBOARD` 确认，300ms 后自动还原原剪贴板内容，支持 `--clear` 先 `Ctrl+A + DEL` 清空），大幅减少对 `AdbKeyboard.apk` 的依赖。
- **会话隔离（`-S / --session` 与 `AAP_SESSION`）**：新增全局 `-S <名称>` / `--session <名称>` 参数（支持环境变量 `AAP_SESSION`，自动规范化为 32 位以内字母数字/`_`/`-`）。默认不传时路径完全不变；指定会话名后，`daemon` 套接字、PID 文件、UI 控件树缓存和录屏状态文件全部按会话隔离，方便多个 Agent 或自动化脚本并行调试互不干扰。
- **录屏离线操作标注（`aap record start --annotate`）**：新增 `annotator.py` 与 `--annotate` 参数。录屏期间自动记录每次 `click`（含被防误点守卫拦截的 `guard_roi_changed` / `guard_fg_app_changed` 事件）、`swipe`、`type` 的坐标、控件框和关注区域；调用 `aap record stop` 时，先快速封存原始 MP4 和时序异常报告，**释放 `daemon` 执行锁后再在后台线程通过 Pillow + ffmpeg 将点击波纹、目标红/蓝框、防误点 ROI 框和闪屏/黑屏徽章离线烧录进视频**，不阻塞同进程里的其他并发命令。
- **静止画面直接判定停稳（`FrameSlot.stream_alive`）**：修复 `--wait-stable` 在视频流存活但画面完全静止（`scrcpy` 不再输出重复 H.264 帧）时误触发 `adb screencap` 回退的问题；现确认 `stream_alive=True` 且等待窗口内无新帧时，直接判定画面静止（`stable=True, final_mad=0.0, source="stream_slot"`）立即返回。
- **结构化多路兜底步骤（`aap batch` `fallbacks`）**：JSON 批量步骤新增 `fallbacks` 字段，主步骤失败后按顺序自动尝试备选选择器或坐标步骤，成功后在结果中标记 `fallback_used` 与实际执行的命令。
- **多屏隔离与 Android 17 兼容加固**：
  - `ui_tree.py` 支持按 `display_id` 过滤多屏 XML；`inspect.py` 修复 Android 17 中 `Display #11` 排在 `Display #0` 前面导致前台应用识别串屏的问题，并严格按目标屏幕读取分辨率；`device.py` 将屏幕尺寸和前台应用缓存改为 `(serial, display_id)` 维度隔离。
  - `pyproject.toml` 约束 `uiautomator2>=3.2.0,<3.17.0`；`aap doctor` 新增 Android 16/17（API 36+）上 `uiautomator2 >= 3.17.0` 推送 `u2dir/u2.apk` 失败的专项诊断提示与降级命令。

## [0.4.0] - 2026-12-31

### Added
- **后台视频流与内存最新帧槽（`aap daemon start --stream` / `aap daemon stream`）**：新增 `stream.py`，在常驻守护进程里为每台设备开一条低开销的后台视频流（优先使用 `scrcpy-server` 原始 H.264 视频流，不可用时自动退回 `adb exec-out screenrecord`，再由 `ffmpeg` 解成 JPEG 写入只保留最新帧的内存槽 `FrameSlot` 和最近 16 帧的 `frame_id` 索引）。开启后，`aap snap`、画面静止等待和点击前校验都会直接读内存里的最新一帧（`capture_backend="stream_slot"`），不用每次重复调 `adb screencap`；如果本机没装 `ffmpeg` 或视频流断开，会自动退回原有截屏方式并在后台按退避间隔重连。
- **按画面变化判断静止（`--wait-stable`）与更轻量的 `agent` 预设**：
  - `aap snap` 和 `aap observe` 新增 `--preset agent`（`540px / quality=60`），适合大模型快速看图。
  - `click`、`swipe` 和 `wait` 新增 `--wait-stable`、`--roi x,y,w,h`（支持 `0..1` 比例坐标或屏幕像素坐标）、`--max-ms`（默认 `850`）、`--mad-threshold`（默认 `1.5`）和 `--out/-o`。它会把连续帧缩成 `48×48` 灰度图计算像素平均绝对差（MAD），一旦两帧差异小于阈值就立刻返回；传入 `-o` 时直接保存停稳后的最后一帧，不再额外截一次屏。
- **防误点校验（`click --guard-ref` / `--guard-pkg` / `--guard-app`）**：针对“看图决定点击位置”到“真正点下去”之间屏幕突然弹出广告、弹窗或切走页面（即 TOCTOU 竞态）的问题，`aap click` 新增 `--guard-ref <frame_id|图片路径>`、`--roi-radius`（默认 `0.08`）、`--guard-threshold`（默认 `8.0`）、`--on-change-out <路径>` 和 `--guard-pkg/--guard-app <包名>`。点击前会先核对前台应用包名（变化时返回 `guard_fg_app_changed`，包含 `expected_app`/`current_app`），再只比对点击坐标周围小区域（ROI）的画面变化（背景视频播放不影响静态按钮），局部差异超限时中止点击、按需保存最新画面并返回 `guard_roi_changed`（退出码 `1`）。
- **单设备跨进程写操作互斥锁（`device_lock.py`）**：使用 `fcntl.flock`（非 POSIX 环境退回线程锁）为 `click`、`swipe`、`type`、`key`、`open`、`scroll-to` 提供同设备跨进程写互斥，同时支持同线程可重入（例如 `type` 内部调用 `click` 或 `batch` 连续步骤不会死锁）。超时时间默认 `10s`（可通过 `AAP_LOCK_TIMEOUT` 或 `--lock-timeout` 调整），超时返回结构化 `device_busy` 错误与退出码 `1`。
- **分流录屏与零大模型开销的画面异常分析（`aap record` + `visual_ops.py`）**：新增 `aap record start|stop|status|analyze`（默认 `--max-size 540 --fps 20`）。当后台视频流开启时，`record start` 直接从内存帧槽分流一份给 `ffmpeg` 编码为 MP4（不给手机增加第二路编码负担），并同步做 `48×48` 灰度时序分析；未开视频流时自动退回 `scrcpy --record`（或 `adb shell screenrecord`）并将状态写入临时文件以便 `--no-daemon` 下也能正常 `record stop`。`TemporalAnalyzer` 与离线命令 `aap record analyze <mp4>` 可检测页面切换次数（相邻帧 MAD 上升沿）、单帧闪烁（`MAD(i-2, i) < 2.0` 且 `MAD(i-1, i) > 12.0`）、纯黑帧（均值 `< 12` 且标准差 `< 4`）和纯白帧（均值 `> 248` 且标准差 `< 4`，避免把正常亮白界面误报成白屏）。
- **守护进程环境变量透传与 `batch` 参数别名补全**：`entrypoint.py` 和 `daemon.py` 现透传所有 `AAP_*` 环境变量（`AAP_DAEMON_SOCKET` 和 `AAP_NO_DAEMON` 除外）及 `ANDROID_SERIAL`；`daemon status` 同步展示当前活跃的视频流和录屏会话；`batch.py` 补齐所有 v0.4.0 参数的 snake_case 别名。

## [0.3.4] - 2026-12-31

### Added & Improved (P0–P2 Stability, Timeout Protection & Safe Unlock)
- **Coordinate focus for `aap type --xy X,Y`**: Added `--xy X,Y` (matching `click --xy`, supporting `x,y` and `[x, y]`, validating via `click.BadParameter`) to tap coordinates, confirm focus with bounded `_wait_input_focused()` probing (preventing 300s `uiautomator2` RPC stalls), and continue into ASCII / Accessibility `set_text` / IME input without mistakenly falling back to field #0 on multi-EditText screens. Pure ASCII `--xy` typing degrades cleanly to ADB tap + `input text` if `connect_u2` fails.
- **Default IME auto-restore (`--restore-ime/--keep-ime`)**: `aap type` now restores the original system IME by default whenever input falls back to `AdbKeyboard` / `FastInputIME`; pass `--keep-ime` for rapid consecutive Unicode typing. Fixed `aap batch` JSON step translation dropping `bool False` values (`{"restore_ime": false}` now emits `--keep-ime`).
- **Cold start & restart for `aap open` (`--cold` / `--restart`)**: Added `--cold` (force-stop + 0.3s + launch) and `--restart` (force-stop + 0.8s + launch) for package and component targets (aligned with `iap open`), skipping `connect_u2` for component/deeplink targets and warning when used on deeplinks.
- **Bounded `dump_hierarchy` timeout & uiautomator2-free `aap snap`**:
  - Added `--dump-timeout` (default `6.0s`, configurable via `AAP_DUMP_TIMEOUT`, forwarded through `aap daemon`) to `tree`, `observe`, and `snap --som`. Uses direct bounded `_jsonrpc_call` on real `uiautomator2` devices (bypassing the 300s default timeout and timeout-triggered restart loop while preserving single-attempt recovery for non-timeout disconnects).
  - On `HierarchyTimeoutError`, `tree`, `observe`, and `snap --som` invalidate the cached `u2` session, attach a lightweight `adb exec-out screencap -p` fallback screenshot, and emit `hierarchy_timeout` with `--xy` guidance.
  - `aap snap` without `--som` now skips `connect_u2` and UI hierarchy reads completely, capturing directly via `adb exec-out screencap -p`.
- **Compose lazy-list `scroll-to` stability & `aap prep --restore` fallbacks**:
  - Added `--scale` (`0.1–0.95`, `0.75` recommended for long Compose `LazyColumn` lists) and `--duration-ms` to `aap scroll-to`; fixed a settle-loop bug where finding a target could fall through to end-of-list detection; switched stall detection to compare visible app node signatures (excluding `com.android.systemui`) across 2 consecutive swipes; added off-screen filtering and micro-scroll retry for clickable-ancestor fallbacks.
  - `aap prep --restore` explicitly marks `restored_from_fallback(1.0)` when no snapshot exists and restores a non-ADB system IME if the device was left on `AdbKeyboard` after `/tmp` cleanup.
- **Non-secure lockscreen handling & safe `aap unlock [--pin-env <ENV_VAR>]`**:
  - Added `parse_keyguard_state` and `dismiss_non_secure_keyguard` (used by `aap doctor`, `aap prep`, `aap key unlock`/`wakeup`) to distinguish swipe lockscreens from PIN/password lockscreens.
  - Added top-level `aap unlock [--pin-env <ENV_VAR>]`: skips idempotently if already unlocked, dismisses swipe lockscreens, rejects pattern locks immediately (`unsupported_credential_type`), reads PIN strictly from the named environment variable with a single attempt (no plaintext `--pin` flag, no credential echo), and bypasses `aap daemon` (including `batch` containing `unlock`) so credentials stay local.
- **`daemon status --check` & `aap batch` summary / `--stop-on-opaque`**:
  - `aap daemon status --check` exits `0` when running and `1` when stopped in both text and `--json` modes.
  - `aap batch` summarizes deduplicated screenshot paths (`snapshots`) and total `elapsed_ms`, and adds `--stop-on-opaque` to abort remaining steps upon `[WARN] opaque_ui_surface` with an automatic fallback screenshot (`opaque_snapshot`).

## [0.3.3] - 2026-12-28

### Added & Improved (P0–P2 Multi-Agent Real-Device Optimizations)
- **P0-1 Compact text output for `aap state` & `aap notifs`**: Both commands now respect the global `--json` flag. In default text mode, `aap state` prints a 3-line summary (device/wake/screen size, foreground package/activity, notification & error counts) and defaults `--log-lines` to `0` (skipping `adb logcat` unless `--log-lines N` is passed; `--json` keeps default `15` for backward compatibility). Fixed `get_logcat(..., lines=0)` returning all lines due to `[-0:]` slicing. `aap notifs` now emits one compact line per notification in text mode.
- **P0-2 Snapshot-based `aap prep --restore`**: `aap prep` now records per-serial original values of `window_animation_scale`, `transition_animation_scale`, `animator_duration_scale`, and `stay_on_while_plugged_in` before modifying them (without overwriting existing snapshots on repeated `prep` calls). `aap prep --restore` restores exact saved values (including bitmask values like `3` or `7` for Developer Options stay-awake) and clears the snapshot on success, falling back to `1.0` / `false` only when no snapshot exists.
- **P1-3 Transition settling (`--settle` / `--settle-ms`) & mid-transition `tree` protection**: Added `--settle` (~250ms) and `--settle-ms <ms>` to `aap wait` and `aap tree` using consecutive `_hierarchy_digest` stability checks so callers don't receive half-animated screens. `dump_ui_tree_detailed` now excludes `com.android.systemui` status-bar nodes when detecting mid-transition off-screen dumps, retries up to 3 times briefly, and emits `[WARN] transition_in_progress` if the screen is still mid-slide.
- **P1-4 Smarter `aap observe` for loading WebViews & text-rich icon screens**: `observe_screen` now waits briefly (`--recheck-ms`, default 400ms) and re-dumps once when hitting an empty tree, empty hybrid/WebView container, or mid-transition state before taking a fallback screenshot—preventing wasted blank-screen captures. `compute_tree_quality` + `detect_partial_opaque_ui` now count non-SystemUI readable text labels and small icon dimensions, downgrading text-rich pages that only have a few small unlabeled icon buttons to `unlabeled_icons_only` instead of forcing repeated visual fallbacks.
- **P2-5 `aap batch` `sleep` docs & failure `top_app` context**: Documented the built-in `sleep <seconds>` step with examples in `aap batch --help`, and attached current foreground `top_app` automatically on failed batch steps (both JSON and text output) to eliminate follow-up state queries.
- **P2-6 Fast screenshot presets & official `--agent-help` cheat sheet**: Added `--preset fast|standard` (`fast` = 720px / quality 70) plus `AAP_SNAP_PRESET`, `AAP_SNAP_MAX_WIDTH`, and `AAP_SNAP_QUALITY` env vars to `snap` and `observe` (forwarded transparently through `aap daemon`). Added `aap --agent-help` printing a compact (<20-line) command cheat sheet ready for multi-agent system prompts (also published in `README.md`).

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
