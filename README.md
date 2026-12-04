# Android Autopilot (`aap`)

面向 AI Agent 的极速、语义优先（Semantic-First）Android 自动化操作与调试 CLI + Skill。

解决传统 AI 调试安卓设备的最大痛点：**告别「高分辨率截图 → 多模态猜坐标 → `adb input tap`」的慢速脆弱循环**，通过常驻 `uiautomator2` UI 树 + 元素索引缓存 + Set-of-Mark（SoM）叠框 + 结构化状态快照，将单次定位与点击压缩到 **100ms 级别**。

---

## 核心特性

- **语义 UI 树优先（`aap tree`）**：自动过滤纯容器与不可见节点，输出精简可交互清单并缓存编号 `[1..N]`，配合 `aap click --index N` 毫秒级精准点击。
- **语义选择器与中文直输（`aap click` / `type` / `scroll-to`）**：支持 `--id`、`--text`、`--desc`、`--contains` 定位，支持中文/Unicode 直接输入，支持滚动查找目标并点击。
- **条件轮询等待（`aap wait`）**：按元素出现/消失或顶层 Activity 轮询等待，彻底取代盲目 `sleep`。
- **抗卡顿自适应容错（`--slow` / `--timeout-scale` / `AAP_TIMEOUT_SCALE`）**：点击前采用动态坐标稳定校验（快机首轮 ~80ms 放行，卡顿掉帧机最长等至 1.5s×倍率）、输入前轮询焦点就绪（取代硬编码 `sleep`）、滚动后布局稳定与触底早停检测、`dump_hierarchy` 瞬时异常自动重试。
- **低延迟视觉 + Set-of-Mark 兜底（`aap snap --som`）**：仅在视觉验收或非标准控件场景抓图，自动降采样为轻量 JPEG 并叠加 `#N` 编号框，AI 直接报编号点击，无需心算像素坐标。
- **结构化系统快照（`aap state` / `notifs` / `logcat`）**：一键返回当前顶层 Activity、屏幕方向、指定包名通知（含 Android 16+ `shortCriticalText` / `PROMOTED_ONGOING`）与最新错误日志。
- **环境自检与运行时诊断（`aap doctor` + 结构化提示）**：只读检查宿主机 `adb`、设备授权/锁屏/息屏、Android 版本、各厂商输入注入权限（小米/OPPO/vivo/华为精确指引）、动画与常亮状态；运行时自动识别游戏/Canvas 自绘界面（`opaque_ui_surface`）、`FLAG_SECURE` 黑屏截图、`exported="false"` 路由受限与 `INJECT_EVENTS` 拦截，直接向 Agent 给出可转述给用户的修复建议。
- **一键测试机预检（`aap prep`）**：关闭系统过渡动画、USB 常亮防锁屏，自动校验 `uiautomator2` 通道与输入注入权限。

---

## 安装

前置依赖：本机已安装 `adb` 且设备已开启 USB 调试。

使用 `uv`（推荐）：

```bash
uv tool install -e /path/to/android-autopilot
```

或使用 `pipx`：

```bash
pipx install -e /path/to/android-autopilot
```

安装完成后全局可用 `android-autopilot` 及其短别名 `aap`。

---

## 快速上手

```bash
# 运行只读环境体检（识别缺失工具、厂商权限拦截、锁屏、非最优动画配置等）
aap doctor

# 查看已连接设备
aap devices

# 首次测试机初始化（关动画、USB 常亮、自检权限）
aap prep

# 拉取当前页面语义 UI 树（极速，无需截图）
aap tree -i

# 按编号 / 文本 / ID 精准点击
aap click --index 1
aap click --text "设置"
aap click --id widget_toggle_btn

# 条件等待目标页面或文字出现
aap wait --activity MainActivity --timeout 5
aap wait --text "运行中" --timeout 5

# 查看结构化状态（顶层 Activity + 通知 + 错误日志）
aap state --pkg com.example.app

# 视觉验收或 Set-of-Mark 编号截图
aap snap
aap snap --som
```

---

## 配套 Agent Skills

仓库自带两套互补的标准 Agent Skill（可一键安装到 Antigravity / Claude Code / Cursor / Codex 等 Agent 工具中）：

1. **`skills/android-autopilot/SKILL.md`（外部操作层）**：教 AI 优先用 `aap doctor` / `aap tree` / 语义点击 / `aap state` / 条件等待操作设备，按需再走 `aap snap --som` 视觉兜底。
2. **`skills/android-ai-friendly/SKILL.md`（工程 AI 友好度层）**：指导 AI 为自研 Android 工程搭建零泄漏的 `src/debug/` 直达路由（`DebugRouterActivity`）、状态观测/注入桥（`DebugBridgeProvider`）、`debug-map.json` 契约清单与 5 行 `AGENTS.md` 触发指针，并在写业务代码时保持稳定控件 ID 与极速单 ABI 调试构建。

---

## 真机评测报告

- 方向一（`android-autopilot` 外部语义交互层）：[`docs/benchmark-report.md`](./docs/benchmark-report.md)
- 方向二（`android-ai-friendly` + `aap` 联合工程化评测）：[`docs/ai-friendly-benchmark-report.md`](./docs/ai-friendly-benchmark-report.md)

---

## License

MIT
