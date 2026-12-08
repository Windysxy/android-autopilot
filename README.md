# Android Autopilot (`aap`)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skills-SKILL.md-10B981.svg)](./skills)

面向 AI Agent 的极速、语义优先（Semantic-First）Android 自动化调试 **CLI + 双 Agent Skills** 套件。

彻底告别传统「高分辨率截图 → 多模态猜坐标 → `adb input tap` + 盲等 `sleep`」的慢速脆弱循环：通过常驻 `uiautomator2` 语义 UI 树裁剪、元素索引缓存、Set-of-Mark（SoM）视觉兜底、结构化系统快照，以及面向自研 Android 工程的零泄漏 `src/debug/` AI-Friendly 工程脚手架，将常见真机调试闭环压缩 **3×–5×**，同时减少 **99.8%** 的 AI 上下文负载。

---

## 实测对比速览

在 Xiaomi Pad 7 Ultra（Android 17 / HyperOS 4.0）与 Android 11（API 30）低配模拟机（1 vCPU / SwiftShader 软渲染）上连续实测：

| 方案（标准多步调试任务） | 纯设备中位数 | 含 VLM 端到端估算 | AI 上下文负载 | 截图次数 | 通过率 |
|---|---:|---:|---:|---:|---:|
| 传统 Raw ADB 视觉闭环（预填坐标，1.0x） | 8.12s | ~14.1s | 1,184.7 KB | 3 | 3/3 |
| 传统 Raw ADB `uiautomator dump`（1.0x） | 12.99s | ~13.0s | 759.2 KB | 0 | 3/3 |
| **仅方向一 `aap` 语义流（v0.1 多进程）**（1.0x / 0.0x） | **6.58s / 4.92s** | **~6.6s / ~4.9s** | **2.4 KB（-99.8%）** | **0** | **3/3** |
| **仅方向一 `aap` v0.2（`daemon` 单命令自动加速）**（1.0x / 0.0x） | **3.13s / 1.99s** | **~3.1s / ~2.0s** | **2.4 KB（-99.8%）** | **0** | **3/3** |
| **仅方向一 `aap` v0.2（`daemon + batch` 单轮批量）**（1.0x / 0.0x） | **3.14s / 1.56s** | **~3.1s / ~1.6s（-89%）** | **2.4 KB（-99.8%）** | **0** | **3/3** |
| **方向一 `aap` + 方向二 `android-ai-friendly`**（默认 1.0x） | **2.58s** | **~2.6s（-82%）** | **1.8 KB（-99.85%）** | **0** | **3/3** |

> 跨版本补充：在 Android 11（API 30）1 vCPU 低配模拟机上，联合方案仅需 **1.58s**（较同机纯 UI 遍历 4.57s 提速 **2.90×**）；在人为开启 2.0x 慢动画的重度卡顿压测下，`aap --slow` 仍保持 **3/3 全部通过**。完整数据与适用边界见下方两篇评测报告。

---

## 安装

前置依赖：本机已安装 `adb`，目标 Android 设备已开启 **开发者选项 → USB 调试**（小米/OPPO/vivo 需同步开启「允许通过 USB 模拟点击 / 安全设置」；**无需 Root**）。

### 1. 安装 CLI（`aap` / `android-autopilot`）

从 PyPI 安装（推荐，无需克隆仓库）：

```bash
# 使用 uv（推荐）
uv tool install android-autopilot

# 或使用 pipx
pipx install android-autopilot

# 免安装临时体验
uvx android-autopilot doctor
```

从本地源码开发安装：

```bash
git clone https://github.com/Windysxy/android-autopilot.git
uv tool install -e ./android-autopilot
```

### 2. 安装配套 Agent Skills（`android-autopilot` + `android-ai-friendly`）

仓库内置两套标准 `SKILL.md`，支持所有主流 Coding Agent 一键安装：

```bash
# 方式 A：通过 skills.sh（通用：支持 Claude Code / Cursor / Gemini CLI / Antigravity / Codex / Windsurf / Copilot）
npx skills add Windysxy/android-autopilot
```

```text
# 方式 B：Claude Code 原生插件市场
/plugin marketplace add Windysxy/android-autopilot
/plugin install android-autopilot
```

```bash
# 方式 C：手动软链到本地 Agent Skills 目录（以 Antigravity / Gemini CLI 为例）
ln -s /path/to/android-autopilot/skills/android-autopilot ~/.gemini/config/skills/android-autopilot
ln -s /path/to/android-autopilot/skills/android-ai-friendly ~/.gemini/config/skills/android-ai-friendly
```

---

## 核心特性

- **语义 UI 树优先 + 局部盲区自适应（`aap tree` / `aap observe`）**：严格区分 `text` 与 `content-desc` 聚合来源（不再冒充 `text`），默认自动过滤转场屏外节点与多 Fragment 叠加栈被遮挡的「幽灵节点」；`aap observe` 在语义清晰时只返回 1–3 KB 文本树，检测到高比例无文案卡片或空 WebView/Flutter 混合容器（`partial_opaque_ui`）时自动附带轻量 SoM/JPEG 截图。
- **高准确度语义操作（`click` / `type` / `swipe` / `scroll-to`）**：支持 `--label` 通用匹配 `text`/`content-desc`、可点击态优先与祖先回溯 + `--clickable`/`--instance N` 显式消歧；`swipe` 支持指定控件/滚轮（`--id`/`--index`/`--desc`）与自定义坐标区间（`--from`/`--to`/`--duration-ms`），`scroll-to` 支持 `--container-id`/`--container-index` 限定滚动容器；`type` 纯 ASCII 走免切输入法快路径，Unicode 自动记录原 IME 并支持 `--restore-ime` / `daemon stop` / `prep --restore` 恢复。
- **条件轮询等待（`aap wait`）**：按元素出现/消失或顶层 Activity 轮询等待，彻底取代盲目 `sleep`。
- **抗卡顿自适应容错（`--slow` / `--timeout-scale` / `AAP_TIMEOUT_SCALE`）**：点击前采用动态 4 边坐标稳定校验（自动过滤缩放入场 `<12px` 折叠帧与滑入转场屏外坐标，快机首轮 ~80ms 放行，卡顿掉帧机最长等至 `1.5s × 倍率`）、输入前轮询焦点就绪（含跨页搜索栏全局回退）、滚动后布局稳定与触底早停检测、`dump_hierarchy` 瞬时异常自动重试。
- **零冷启动极速执行（`aap batch` + `aap daemon`）**：支持单进程批量执行多步脚本/JSON（`aap batch`）以及本地 Unix Socket 常驻守护进程（`aap daemon start`），普通 `aap` 命令自动走 ~25ms 轻量客户端复用热 `uiautomator2` 连接，5 步端到端耗时从 4.92s 压至 **1.56s**。
- **低延迟视觉 + Set-of-Mark 兜底（`aap snap --som`）**：仅在视觉验收或非标准控件场景抓图，自动降采样为轻量 JPEG 并叠加 `#N` 编号框，AI 直接报编号点击，无需心算像素坐标。
- **结构化系统快照（`aap state` / `notifs` / `logcat`）**：一键返回当前顶层 Activity、物理像素分辨率（基于 `wm size` + 旋转修正，规避 Android 16/17 One UI 逻辑 dp 偏差）、屏幕方向、指定包名通知（含 Android 16+ `shortCriticalText` / `PROMOTED_ONGOING`）与最新错误日志。
- **环境自检与运行时诊断（`aap doctor` + 结构化提示）**：只读检查宿主机 `adb`、设备授权/锁屏/息屏、Android 版本、各厂商输入注入权限（小米/OPPO/vivo/华为精确指引）、动画与常亮状态；运行时自动识别游戏/Canvas 自绘界面（`opaque_ui_surface`）、`FLAG_SECURE` 黑屏截图、`exported="false"` 路由受限与 `INJECT_EVENTS` 拦截。
- **一键测试机预检（`aap prep`）**：关闭系统过渡动画、USB 常亮防锁屏，自动校验 `uiautomator2` 通道与输入注入权限。

---

## 快速上手

```bash
# 运行只读环境体检（识别缺失工具、厂商权限拦截、锁屏、非最优动画配置等）
aap doctor

# 查看已连接设备
aap devices

# 首次测试机初始化（关动画、USB 常亮、自检权限）
aap prep

# 拉取当前页面语义 UI 树或自适应观测（语义清晰仅返树，盲区自动附带截图）
aap tree -i
aap observe

# 按编号 / 通用标签（兼容 text 与 content-desc，可点击优先）/ ID 精准点击
aap click --index 1
aap click --label "设置"
aap click --text "通知" --clickable --instance 0
aap click --id widget_toggle_btn

# 局部滚轮/控件滑动与限定容器滚动
aap swipe up --id wheel_year
aap swipe --from 180,1200 --to 180,900 --duration-ms 250
aap scroll-to --label "高级设置" --container-id list --click

# 恢复设备动画与原始系统输入法
aap prep --restore

# 低端/卡顿设备或重度模拟器模式（放大等待与稳定窗口，快机零拖慢）
aap --slow click --text "应用"
aap --slow type "Display" --id search_action_bar

# 条件等待目标页面或文字出现
aap wait --activity MainActivity --timeout 5
aap wait --text "运行中" --timeout 5

# 查看结构化状态（顶层 Activity + 通知 + 错误日志）
aap state --pkg com.example.app

# 视觉验收或 Set-of-Mark 编号截图
aap snap
aap snap --som

# 极速多步执行：单进程批量（零常驻）或开启本地 Unix Socket 常驻守护进程
aap batch -c 'open com.example.app; wait --activity MainActivity; click --text "设置"; tree -i'
aap daemon start   # 开启后，所有普通单条 `aap` 命令自动走本地 Socket 复用热连接
aap daemon status
aap daemon stop
```

---

## 配套双 Agent Skills

1. **[`skills/android-autopilot/SKILL.md`](./skills/android-autopilot/SKILL.md)（方向一 · 外部操作层）**：教 AI 优先用 `aap doctor` / `aap tree` / 语义点击 / `aap state` / 条件等待操作任意 Android 设备，按需再走 `aap snap --som` 视觉兜底。
2. **[`skills/android-ai-friendly/SKILL.md`](./skills/android-ai-friendly/SKILL.md)（方向二 · 工程 AI 友好度层）**：指导 AI 为自研 Android 工程搭建零泄漏的 `src/debug/` 直达路由（`DebugRouterActivity`）、状态观测/注入桥（`DebugBridgeProvider`）、`debug-map.json` 契约清单与 5 行 `AGENTS.md` 触发指针，并配套极速单 ABI 调试构建与四重 Release 零泄漏审计。

---

## 真机评测报告

- 方向一（`android-autopilot` 外部语义交互层）：[`docs/benchmark-report.md`](./docs/benchmark-report.md)
- 方向二（`android-ai-friendly` + `aap` 联合工程化评测）：[`docs/ai-friendly-benchmark-report.md`](./docs/ai-friendly-benchmark-report.md)

---

## License

[MIT](./LICENSE)
