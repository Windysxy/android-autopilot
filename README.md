# Android Autopilot (`aap`)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skills-SKILL.md-10B981.svg)](./skills)

一套给 AI 编程助手用的 Android 自动化调试工具，包含命令行工具 **`aap`** 和两份配套的 **Agent Skills**。

### 它解决什么问题？

平时让 AI 帮我们操作和调试 Android 手机，传统做法是：**不断截高清图 → 让多模态大模型看图猜像素坐标 → 执行 `adb input tap` → 硬等几秒 `sleep`**。这套办法不仅慢，而且一旦遇到分辨率变化、横竖屏切换或者页面动画没播完，很容易点歪，同时反复传大图也很费 Token。

`android-autopilot` 换了一种更直接的思路，分成两个配合使用的部分：

1. **外部操作工具（`aap` 命令行 + `android-autopilot` Skill）**：不依赖 App 源码，任何开启了 USB 调试的 Android 手机都能用。它通过手机端常驻的 `uiautomator2` 服务，直接读取系统当前的界面控件树，过滤掉看不见的杂项后，只把 **1–3 KB 的精简纯文本**发给 AI；AI 按控件文字或编号直接点击、输入和按条件等待页面就绪。只有在游戏画面、自定义画布等读不到文字控件的场景，才退回到压缩后的编号截图。
2. **自研工程改造指南（`android-ai-friendly` Skill）**：如果你正在开发自己的 Android App，它能指导 AI 在 `src/debug/` 目录下加上“页面直达入口”和“状态查询接口”。以后调试深层页面不用再从首页一级一级点进去，而且这些代码只参与 Debug 调试构建，打包正式版（Release）时不会带进去。

### 先看懂几个常见名词

| 名词 | 简单解释 |
|---|---|
| **`adb`** | Android Debug Bridge，谷歌官方的电脑连手机命令行调试工具。 |
| **`uiautomator2`** | Android 上常用的开源界面自动化服务，装在手机后台后，电脑可以直接查询屏幕上的按钮文字、位置并模拟操作。 |
| **`scrcpy-server`** | 开源投屏工具 `scrcpy` 推送到手机端运行的单文件程序（`.jar`），负责硬件压缩 H.264 视频流并接收毫秒级触控/输入指令；`v0.5.0` 起已内置锁定版本，不用额外装 `scrcpy`。 |
| **语义 UI 树** | 手机屏幕上所有按钮、文字、输入框在系统内部组成的层级结构（类似网页的 DOM 树）。裁剪后发给 AI，比发截图快得多、也更准。 |
| **SoM（Set-of-Mark）编号截图** | 遇到没有文字标签的图标或自绘页面时，自动截一张小图并在每个可点击区域画上 `#1`、`#2` 编号框，AI 直接报编号点击，不用自己算像素坐标。 |
| **`daemon` 常驻进程** | 在电脑后台保持一条与手机的持久连接。开启后，每次执行普通 `aap` 命令都不用重新初始化连接，还可以附带开启一条低开销的后台视频流（`--stream`），把最新画面缓存在内存里供截屏、静帧等待和录屏直接复用。 |
| **MAD（平均绝对差）与 ROI（关注区域）** | 把两张图缩成 `48×48` 灰度图后逐像素算平均差值叫 MAD，用来快速判断画面停稳了没有或有没有闪烁；ROI 指只截取屏幕里的一块区域（例如点击点附近的小方框）来比对，避免被页面别处的动画或视频干扰。 |
| **TOCTOU 防误点校验与状态令牌（`--state`）** | Time-Of-Check to Time-Of-Use，指“刚看完界面决定点这里”到“命令真正发到手机上”的几百毫秒里，屏幕突然弹出广告或切走了页面。`tree`/`observe` 会附带状态编号 `[state=st_xxxxxxxx]`，传给 `click --state` 后会先核对画面有没有变、有没有被新弹窗挡住，有异常就立刻中止点击；截图操作也可以传 `--guard-ref` 做局部像素比对。 |
| **宿主机安全策略（`DaemonPolicy`）** | 启动 `aap daemon --policy policy.json` 时冻结在后台守护进程里的只读防呆规则（允许操作的包名、只读保护应用、禁止点击的敏感按钮关键词），用来防止页面里的恶意文字诱导 AI 误点高危按钮或跨应用误操作。 |
| **Agent Skills（`SKILL.md`）** | 写给 Claude Code、Cursor、Gemini CLI 等 AI 助手看的操作说明书，装上后 AI 就知道什么时候该调用哪些 `aap` 命令。 |

---

## 实测效果对比

在 **Xiaomi Pad 7 Ultra**（Android 17 / HyperOS 4.0）和 **Android 11 低配模拟机**（1 核 CPU、纯软件渲染）上，连续跑同一个 5 步真机调试任务（打开 App → 进设置 → 进应用设置 → 检查配置项可见 → 返回并校验通知和页面状态），中位数耗时对比如下：

> 说明：表中的 `1.0x` 指手机保持系统默认动画速度，`0.0x` 指通过 `aap prep` 临时关闭了系统过渡动画；“含视觉模型估算”按传统方案上传 3 张图、每张看图推理 2 秒估算。

| 方案（标准 5 步调试任务） | 纯设备执行耗时 | 含视觉模型端到端估算 | 发给 AI 的数据量 | 截屏次数 | 通过率 |
|---|---:|---:|---:|---:|---:|
| 传统方式：原始 ADB 截屏 + 人工预填坐标（1.0x） | 8.12s | ~14.1s | 1,184.7 KB | 3 | 3/3 |
| 传统方式：原始 ADB `uiautomator dump`（1.0x） | 12.99s | ~13.0s | 759.2 KB | 0 | 3/3 |
| **仅用 `aap`（v0.1，每步冷启动进程）**（1.0x / 0.0x） | **6.58s / 4.92s** | **~6.6s / ~4.9s** | **2.4 KB（减少 99.8%）** | **0** | **3/3** |
| **仅用 `aap` v0.2（开启 `daemon` 常驻加速）**（1.0x / 0.0x） | **3.13s / 1.99s** | **~3.1s / ~2.0s** | **2.4 KB（减少 99.8%）** | **0** | **3/3** |
| **仅用 `aap` v0.2（`daemon` + `batch` 批量执行）**（1.0x / 0.0x） | **3.14s / 1.56s** | **~3.1s / ~1.6s（快 89%）** | **2.4 KB（减少 99.8%）** | **0** | **3/3** |
| **`aap` + `android-ai-friendly` 联合使用**（默认 1.0x） | **2.58s** | **~2.6s（快 82%）** | **1.8 KB（减少 99.85%）** | **0** | **3/3** |

> 补充验证：在 Android 11 的 1 核低配模拟机上，联合方案只要 **1.58s**（比同机纯界面一步步点击的 4.57s 快了 **2.9 倍**）；把模拟机动画故意调慢到 2.0x 做卡顿测试时，加上 `aap --slow` 依然 **3/3 全部通过**。详细测试过程见文末两篇报告。

---

## 安装

**前置准备**：电脑已安装 `adb`，Android 手机已打开 **开发者选项 → USB 调试**（小米、OPPO、vivo 手机需要一并打开「USB 调试（安全设置）」才允许电脑模拟点击；**整个过程不需要 Root**）。

### 1. 安装命令行工具（`aap` / `android-autopilot`）

直接从 PyPI 安装（推荐，不用下载源码）：

```bash
# 使用 uv（推荐）
uv tool install android-autopilot

# 或使用 pipx
pipx install android-autopilot

# 不想安装、直接临时跑一次环境体检
uvx android-autopilot doctor
```

如果你要改源码本地开发：

```bash
git clone https://github.com/Windysxy/android-autopilot.git
uv tool install -e ./android-autopilot
```

### 2. 安装配套 Agent Skills（`android-autopilot` + `android-ai-friendly`）

仓库里自带两套标准 `SKILL.md`，按你平时用的 AI 编程工具选一种方式装上即可：

```bash
# 方式 A：通过 skills.sh（通用，支持 Claude Code / Cursor / Gemini CLI / Antigravity / Codex / Windsurf / Copilot）
npx skills add Windysxy/android-autopilot
```

```text
# 方式 B：Claude Code 插件市场
/plugin marketplace add Windysxy/android-autopilot
/plugin install android-autopilot
```

```bash
# 方式 C：手动软链到本地 Skills 目录（以 Antigravity / Gemini CLI 为例）
ln -s /path/to/android-autopilot/skills/android-autopilot ~/.gemini/config/skills/android-autopilot
ln -s /path/to/android-autopilot/skills/android-ai-friendly ~/.gemini/config/skills/android-ai-friendly
```

---

## 核心功能

- **精简界面树、超时降级与盲区自动补图（`aap tree` / `aap observe`）**：把屏幕控件过滤成 1–3 KB 的纯文本发给 AI，自动剔除滑出屏幕外或被上层页面遮挡的旧控件，页面刚切换还没滑完时会自动短等重抓，避免抓到只剩状态栏的半成品树。用 `aap observe` 时，如果页面控件文字清晰就只返回文本；刚切进 WebView（网页视图）还在加载白屏时会延迟 400ms 再复查一次，确认是真的盲区才附带编号截图；页面已有充足可读文字、仅少数小图标缺标签时也不再反复强制截屏。`tree`、`observe` 和 `snap --som` 都支持 `--dump-timeout`（默认 `6s`，也可通过环境变量 `AAP_DUMP_TIMEOUT` 设置）：遇到视频播放、直播或持续动效页面导致控件树抓取超时，会自动返回 `hierarchy_timeout` 并改抓一张轻量截图，提示改用 `--xy` 坐标操作，不再一直卡住。
- **更稳的点击、输入和滚动（`click` / `type` / `swipe` / `scroll-to`）**：
  - 点击支持按编号、按文字或无障碍描述（`--label`）、按控件 ID（`--id`）以及原始坐标（`--xy`）；遇到同名按钮可以用 `--clickable` 和 `--instance N` 明确指定点哪一个。开启 `daemon --stream` 后，点击与滑动会优先走内置 `scrcpy-server` 5.0.1 的高速控制连接（不每次拉起 `adb shell input` 子进程），不可用时自动退回原有 ADB 命令。
  - `aap type` 采用四级输入策略：纯英文数字优先走 `scrcpy` 直接注入（回退 `adb shell input text`）；中文/清空场景优先走系统无障碍 `ACTION_SET_TEXT`；遇到 Compose、WebView 或 `--xy` 坐标聚焦导致 `set_text` 不可用时，优先走 `scrcpy` 剪贴板粘贴（带设备确认回执，300ms 后自动还原原剪贴板，不切换输入法）；最后才退回 `AdbKeyboard`（并默认自动还原系统输入法 `--restore-ime`，连续输中文可传 `--keep-ime`）。
  - `aap scroll-to` 新增 `--scale`（滑动幅度 `0.1–0.95`，Compose 懒加载长列表建议 `0.75`）和 `--duration-ms`（滑动时长），必须连续两次滑动后屏幕可见节点集合都没有变化才判定滑到底，防止长列表还没加载出来就被误判到底；如果命中了不可点击的子节点文字，会自动回退去点它最近的可点击父节点。滑动也支持限定在指定滚轮或列表容器里操作。
- **冷启应用与按条件等待（`aap open` / `aap wait`）**：`aap open <目标>` 新增 `--cold` 和 `--restart` 参数，拉起前先用 `am force-stop` 停止旧进程，确保每次调试都从干净的冷启动状态开始（与配套 iOS 调试工具 `iap open` 用法一致）。`aap wait` 可以一直轮询等到某个页面（Activity）打开，或者某个文字出现/消失再继续下一步；加上 `--settle` 或 `--settle-ms 300` 后，会在条件满足后继续确认界面结构已静止再返回，防止紧接着抓树时页面还在动画半程。
- **卡顿手机和慢动画自适应（`--slow` / `--timeout-scale` / `AAP_TIMEOUT_SCALE`）**：点击之前会短暂确认按钮位置已经停稳（防止页面刚弹出来还在缩放或滑动时点偏）；输入前会确认输入框拿到焦点；流畅设备几乎不增加耗时，遇到老机器或慢速模拟器加上 `--slow` 会自动放宽等待窗口。
- **后台常驻、视频流内存帧槽、会话隔离与批量执行（`aap daemon` + `-S/--session` + `aap batch`）**：
  - `aap daemon start` 会在后台起一个常驻服务，开启后平时敲的任何单条 `aap` 命令都会自动复用这条热连接，5 步操作的耗时从 4.92 秒压到 **1.56 秒**。加上 `--stream`（或用 `aap daemon stream start|stop|status` 单独管理）后，后台直接使用内置的 `scrcpy-server` 5.0.1（无须本机另装 `scrcpy`，不可用时自动退回 `adb screenrecord`）加 `ffmpeg` 维持低码率视频流与高速控制通道，把最新一帧和最近 16 帧的 `frame_id` 存在内存里；没装 `ffmpeg` 时自动退回原有截屏流程。`aap daemon status --check` 运行中返回退出码 `0`，已停止返回 `1`（同时显示 `control_ready`、活跃视频流和录屏）。
  - 新增全局 `-S / --session <名称>`（或环境变量 `AAP_SESSION`），按会话隔离守护进程套接字、界面树缓存和录屏状态，方便多任务并行调试互不串台。
  - `aap batch` 可以把多条指令打包在一次进程里连续跑完（内置轻量 `sleep <秒数>` 步骤，某步失败中断时顺带回传当前前台页面，省去回查），结束时自动汇总本批产生的所有截图路径（`snapshots`）和总耗时。JSON 步骤支持 `fallbacks` 备选数组（主选择器失败时自动按顺序尝试备选步骤并标记 `fallback_used`），并支持 `--stop-on-opaque` 在遇到自绘界面时立刻中止并附带截图。
- **画面停稳等待、状态预检、坐标换算与批处理熔断（`--wait-stable` / `--state` / `--space` / `device_busy`）**：
  - `click`、`swipe` 和 `wait` 支持 `--wait-stable`（配合 `--roi x,y,w,h`、`--max-ms 850`、`--mad-threshold 1.5` 和 `-o <路径>`），通过比对相邻帧的 `48×48` 灰度 MAD 判断转场动画有没有播完，停稳后立刻返回并可直接保存停稳那一帧。
  - `tree` 与 `observe` 首行自动输出状态编号 `[state=st_xxxxxxxx]` 并在后台固定保存对应画面帧。`click --index N --state st_xxxxxxxx` 在开启 `--stream` 时会先用内存帧比对（通常在 20ms 以内且不用重新连 `uiautomator2`），发现旋转直接拒绝，发现局部变化才按需重抓界面树检查新窗口遮挡（`blocked_by_new_window`）和位置漂移（小幅偏移自动跟随，超容差返回 `stale_state_ref`）。
  - `click --xy`、`type --xy`、`swipe --from/--to` 统一支持 `--space screen|capture`：如果 AI 是从 `540px` 压缩截图上读出来的坐标，传 `--space capture` 会自动按当前设备和会话对应的屏幕比例换算成真实物理像素，避免在高分平板上点偏或滑短。
  - 与 `daemon` 通信采用两阶段握手（`protocol: 2`）：写操作一旦已派发出去后发生断连或超时，客户端不再静默重跑（防止表单重复提交或开关反复切换），而是直接返回 `uncertain_action_outcome`（退出码 `2`）。在 `aap batch` 中，无论文本还是 JSON 模式，一旦某步命中页面切走、状态过期、新窗口遮挡或策略拦截，都会立刻跳过该步 `fallbacks` 并中止后续步骤。
  - 所有会修改手机界面的写操作自带按设备隔离的跨进程互斥锁（同线程嵌套调用可重入），防止多个子 Agent 同时往同一台手机发点击互相踩踏；等锁超时返回 `device_busy`。
- **完工健康核验与宿主机只读安全策略（`aap verify` / `daemon start --policy`）**：
  - 新增 `aap verify --pkg <包名>` 与 `aap batch --verify-pkg <包名>`：用手机本地时钟记录检查点和进程 PID，操作结束后扫描 `main`、`system`、`crash` 三个日志缓冲区，只检查检查点之后的新崩溃和无响应（ANR，即 Application Not Responding），能准确区分正常的冷启动与崩溃后系统自动重启换 PID，同时附上实时界面校验和录屏画面异常计数（黑屏、白屏、单帧闪烁）。
  - 新增 `aap daemon start --policy <policy.json>`，在后台守护进程启动时冻结一份只读防呆规则（`allow_pkgs` 允许操作的包名白名单、`readonly_pkgs` 只读保护应用、`block_labels` 禁止点击的高危按钮关键词，覆盖语义点击、编号点击、`scroll-to --click`、`key enter`、输入和裸坐标点击），客户端无法用环境变量覆盖。
  - **信任边界说明**：`aap` 不引入 Docker 等容器沙箱。`DaemonPolicy` 的定位是**面向正常通过 `aap` 工具链操作的 AI 助手的在 aap 工具链路内的防呆与防界面提示词注入门禁**（防止页面文字诱导误点高危按钮或跨应用误操作）；如果调用方本身拥有同一台电脑的任意 Shell 权限，OS 级别的进程隔离仍由宿主编程助手自身的沙箱负责。
- **分流录屏、操作轨迹标注与离线异常检测（`aap record`）**：
  - 支持 `aap record start|stop|status|analyze`。如果后台已经开了 `--stream` 视频流，`record start` 直接从内存帧槽分流写 MP4，同时实时统计页面切换次数、单帧闪烁、纯黑帧和纯白帧（要求亮度均值大于 248 且标准差小于 4，避免把正常的浅色白底页面误报成白屏），整个检测只靠本地像素计算，不消耗大模型视觉 Token；没开后台视频流时自动退回 `scrcpy --record`（或 `adb shell screenrecord`）。
  - 给 `aap record start` 加上 `--annotate` 后，录屏结束时会自动离线把点击波纹、控件框、防误点拦截框以及闪屏/黑屏徽章烧录到 MP4 里（在 `daemon` 释放执行锁后离线转码，不阻塞后续操作）。已有的 MP4 录像也可以随时跑 `aap record analyze <视频路径>` 做离线分析。
- **轻量截图与编号点击（`aap snap` / `aap snap --som`）**：真的需要看视觉样式或操作非标准控件时，自动把超高分辨率截图压成几十 KB 的 JPEG；**未传 `--som` 时会彻底跳过 `uiautomator2` 节点树查询和远程调用（RPC），优先读后台视频流的最新内存帧，未开流时直接走轻量的 `adb exec-out screencap -p` 截屏**。加上 `--som` 会在可点击元素上画好 `#1`、`#2` 编号框，AI 直接说点几号就行。支持 `--preset agent`（`540px / quality=60`）、`--preset fast`（`720px / quality=70`）及环境变量 `AAP_SNAP_PRESET` / `AAP_SNAP_MAX_WIDTH` / `AAP_SNAP_QUALITY`。
- **一键获取系统状态与日志（`aap state` / `notifs` / `logcat`）**：默认输出 3 行精简文本摘要（机型/系统/亮屏、前台页面、真实物理分辨率与方向、通知/报错计数，默认不拉 `logcat` 噪音，需看报错时传 `--log-lines N`）；加上 `--json` 输出完整结构化 JSON。通知解析兼容 Android 16+ 实时进度通知。
- **环境体检与故障提示（`aap doctor`）**：只读检查 `adb`、设备授权、是否锁屏息屏、动画倍速和厂商点击权限（针对小米、OPPO、vivo、华为给出具体设置路径）；遇到游戏自绘界面、系统禁止截屏（`FLAG_SECURE`）、非公开页面无法直接打开等情况，会直接给出可读的报错原因。
- **安全唤醒解锁与测试机准备/恢复（`aap unlock` / `aap prep`）**：
  - 新增 `aap unlock [--pin-env <环境变量名>]`：先查当前锁屏状态，已经亮屏解锁就直接跳过；非安全滑动锁屏会自动点亮并划开；遇到带密码/PIN 的安全锁屏时，只从 `--pin-env` 指定的环境变量里读取 PIN（不提供明文 `--pin` 参数，避免密码暴露在命令行参数和历史记录里），只做单次尝试避免误触锁机，并且自动绕过 `daemon` 在本地直接执行。
  - `aap prep` 会在测试前自动记录手机原有的动画倍速、充电不锁屏设置和默认输入法，再临时关掉过渡动画并保持插线常亮；测试完执行 `aap prep --restore` 会按保存的快照还原。即便快照文件丢失，`--restore` 也会自动把三项系统动画缩放复位回 `1.0` 并标注 `restored_from_fallback(1.0)`，同时兜底把残留的 `AdbKeyboard` 切回系统输入法。

---

## 快速上手

```bash
# 1. 先做一次环境体检（只读，不改动手机设置）
aap doctor

# 2. 查看当前连着的设备，按需安全唤醒/解锁
aap devices
aap unlock                         # 已解锁自动跳过；滑动锁屏自动划开
aap unlock --pin-env TEST_PIN      # 安全锁屏仅从环境变量读 PIN，单次尝试且不走 daemon

# 3. 测试前一键准备（关动画、插线常亮、检查权限）
aap prep

# 4. 冷启目标 App，查看当前页面控件树（-i 只看可交互控件）或用 observe 自动补图
aap open com.example.app --cold
aap tree -i --dump-timeout 6
aap observe

# 5. 按编号 / 通用文字标签 / 控件 ID 点击，或按坐标输入文字
aap click --index 1
aap click --label "设置"
aap click --text "通知" --clickable --instance 0
aap click --id widget_toggle_btn
aap type "hello" --xy 540,320                         # Compose / WebView / 无 ID 输入框
aap type "中文搜索" --id search_input                  # 回退 AdbKeyboard 后默认自动还原系统输入法
aap type "连续输入" --id search_input --keep-ime       # 高频连续输中文时显式保留

# 6. 滑动指定控件/滚轮、自定义坐标滑动，或在长列表里滚动查找目标并点击
aap swipe up --id wheel_year
aap swipe --from 180,1200 --to 180,900 --duration-ms 250
aap scroll-to --label "高级设置" --container-id list --scale 0.75 --duration-ms 300 --click

# 7. 老设备或卡顿模拟器模式（放宽等待和稳定窗口）
aap --slow click --text "应用"
aap --slow type "Display" --id search_action_bar

# 8. 按条件等待页面或文字出现（加 --settle 会等转场动画停稳再返回）
aap wait --activity MainActivity --settle --timeout 5
aap wait --text "运行中" --timeout 5

# 9. 查看当前页面摘要、通知与近期报错日志（默认精简文本，加 --json 输出完整 JSON）
aap state --pkg com.example.app
aap state --pkg com.example.app --log-lines 10
aap notifs --pkg com.example.app

# 10. 需要看画面时再截图（未开流时直接走轻量 ADB 截屏；开了 daemon --stream 直接从内存取最新帧）
aap snap --preset agent -o /tmp/before.jpg
aap snap --som --dump-timeout 6

# 11. 状态预检、截图坐标自动换算、防误点校验与画面停稳即返
aap click --index 1 --state st_9c4e12ab
aap click --xy 270,900 --space capture --guard-ref /tmp/before.jpg --on-change-out /tmp/changed.jpg --wait-stable -o /tmp/after.jpg
aap wait --wait-stable --roi 0.0,0.1,1.0,0.8 --max-ms 850 -o /tmp/settled.jpg

# 12. 提速与安全玩法：批量执行 + 完工核验、后台常驻策略门禁与带标注的分流录屏
aap batch --verify-pkg com.example.app --stop-on-opaque -c 'open com.example.app --cold; sleep 0.3; wait --activity MainActivity --settle; click --text "设置"; tree -i'
aap verify --pkg com.example.app --mark
aap verify --pkg com.example.app --text "设置"
aap -S qa1 daemon start --stream --policy ./policy.json
aap -S qa1 daemon status --check # 运行中退出码 0，已停止退出码 1（同时显示 control_ready、策略指纹、活跃视频流和录屏）
aap -S qa1 record start -o /tmp/flow.mp4 --annotate
aap -S qa1 record stop           # 自动返回页面切换、单帧闪烁、纯黑/纯白帧分析结果，并离线烧录操作标注
aap record analyze /tmp/flow.mp4
aap -S qa1 daemon stop

# 13. 测完把手机动画、充电不锁屏和输入法恢复（快照缺失时自动兜底复位 1.0 并还原系统输入法）
aap prep --restore
```

---

## 给多 Agent / 子 Agent 的精简速查表

在「主 Agent 规划 + 快速子 Agent 执行」的架构里，把下面不到 20 行的速查表直接放进子 Agent 的系统提示词（或直接运行 `aap --agent-help` 导出），子 Agent 不用再花好几轮跑 `--help` 查参数，拿起来就能干活：

```text
# Android Autopilot (aap) — Compact Agent Cheat Sheet
Global: aap [-s SERIAL] [-S SESSION] [-d DISPLAY] [--json] [--slow] [--no-daemon] <cmd>
Inspect:
  tree [-i] [--max N] [--settle|--settle-ms MS] [--dump-timeout S] [--include-occluded|--include-offscreen]
  observe [-i|--all-nodes] [--preset agent|fast|standard] [--recheck-ms MS] [--dump-timeout S] [--force-snap]
  state [--pkg PKG] [--no-notifs] [--log-lines N] | notifs [--pkg PKG] | logcat [--pkg PKG] [-n N] [-l E]
  snap [--som] [--preset agent|fast|standard] [--max-width W] [--quality Q] [--dump-timeout S] [-o PATH]
Act:
  click (--index N|--label L|--text T|--desc D|--id ID|--xy X,Y) [--state ST] [--space screen|capture] [--guard-ref ID|PATH] [--wait-stable] [-o PATH]
  type "TEXT" [--index N|--id ID|--label L|--xy X,Y] [--state ST] [--space screen|capture] [--clear] [--enter] [--restore-ime|--keep-ime]
  swipe (up|down|left|right|--from X1,Y1 --to X2,Y2) [--state ST] [--space screen|capture] [--id ID|--index N] [--wait-stable] [-o PATH]
  scroll-to (--label L|--text T|--id ID) [--direction up|down|left|right] [--scale R] [--duration-ms MS] [--click]
  key (back|home|recent|enter|wakeup|unlock|sleep|del) | open (PKG|PKG/.Act|uri://) [--cold|--restart]
Wait, Verify, Record & Batch:
  wait (--text T|--label L|--id ID|--activity ACT|--pkg PKG|--wait-stable) [--roi x,y,w,h] [--settle] [-o PATH]
  verify --pkg PKG [--mark|--since-state ST] [--text T|--id ID|--label L] | record (start [-o MP4] [--annotate]|stop|status|analyze MP4)
  batch -c 'cmd1; sleep 0.3; cmd2' [--verify-pkg PKG] [--continue-on-error] [--stop-on-opaque] (-f file or stdin; `sleep <sec>`)
Setup: doctor | devices | prep [--restore] | unlock [--pin-env VAR] | daemon (start [--stream] [--policy FILE]|stream|status [--check]|stop)
Env: ANDROID_SERIAL, AAP_SESSION, AAP_TIMEOUT_SCALE, AAP_DUMP_TIMEOUT, AAP_LOCK_TIMEOUT, AAP_SNAP_PRESET=agent, AAP_SNAP_MAX_WIDTH=720
```

---

## 配套的两套 Agent Skills

1. **[`skills/android-autopilot/SKILL.md`](./skills/android-autopilot/SKILL.md)（外部操作规范）**：教 AI 优先用 `aap doctor`、`aap tree`、按语义点击、看结构化状态和条件等待来操作手机，确实遇到看不懂的界面再调用 `aap snap --som`。
2. **[`skills/android-ai-friendly/SKILL.md`](./skills/android-ai-friendly/SKILL.md)（自研 App 工程改造规范）**：教 AI 给自己的 Android 项目在 `src/debug/` 下加页面直达路由（`DebugRouterActivity`）、状态读写桥（`DebugBridgeProvider`）、机器可读的调试清单（`debug-map.json`）以及 5 行 `AGENTS.md` 入口提示，同时配置单架构（如 `arm64-v8a`）快速编译和 Release 打包隔离检查，保证调试代码绝对不会进入正式版。

---

## 详细测试报告

- 外部命令行工具实测（`android-autopilot` 对比原始 ADB）：[`docs/benchmark-report.md`](./docs/benchmark-report.md)
- 自研工程改造联合实测（`android-ai-friendly` + `aap`）：[`docs/ai-friendly-benchmark-report.md`](./docs/ai-friendly-benchmark-report.md)

---

## License

[MIT](./LICENSE)
