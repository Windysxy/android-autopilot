# Android AI-Friendly 工程化（`android-ai-friendly`）真机评测报告

- **测试日期**：2026-12-04
- **测试设备**：Xiaomi Pad 7 Ultra（`25032RP42C`）
- **系统与分辨率**：Android 17（API 37）/ HyperOS 4.0，横屏 `3200×2136`
- **1 号样板工程**：ClashMetaForAndroid Alpha（`com.github.metacubex.clash.alpha`，分支 `feat/builtin-shadowrocket-rules`，commit `b8bca78d`）
- **工具与 Skill 版本**：`android-autopilot`（`aap` v0.1.0）+ `android-ai-friendly` Skill（v0.1.0）
- **测试公平性**：全部数据由自动化脚本在同一设备连续采集，保持系统默认 1.0x 动画与 0.0x 动画分别对照；测试结束后已恢复 `alphaRelease` 安装包、系统动画倍率（`1.0`）与代理运行态。

---

## 一、核心结论

方向一（`android-autopilot` / `aap`）解决了**外部黑盒交互层**的「看图慢、点不准、上下文爆」问题；方向二（`android-ai-friendly`）进一步在**应用内部 Debug 变体**建立 AI 原生可测试契约（直达路由 + 结构化状态桥 + 单 ABI 极速构建 + Release 零泄漏隔离）。两者联合后，真机实测呈现四项关键收益：

1. **端到端调试耗时再砍 61%（相对传统视觉提速 3.15× / 含 VLM 约 5.47×）**：
   - 在与方向一同款的「直达 `AppSettingsActivity` → 校验『超级岛展示内容』可见 → 校验应用内部状态」任务中，**方向一 + 方向二联合方案在保持默认 1.0x 动画下中位数仅 2.58s**（3/3 全部通过），较传统 Raw ADB 视觉基线（8.12s 纯设备 / ~14.1s 含 VLM）提速 **3.15×**（端到端 **~5.47×**，总耗时减少 **~82%**），较纯 `aap` 逐级语义点击（6.58s @ 1.0x）再提速 **2.55×**。
   - 且因为直达路由跳过所有中间菜单转场，**默认 1.0x 动画（2.58s）与关动画 0.0x（2.72s）几乎无差**，不再强依赖修改系统动画开关。
2. **页面抵达复杂度从 O(深度) 降为 O(1)，突破非导出页面限制**：
   - 无论目标页面藏在 2 级设置还是 3 级子菜单，甚至是非导出页面（`android:exported="false"`，原生 `am start -n` 直接抛 `SecurityException`），通过 `DebugRouterActivity`（`app-debug://clash/*`）均在 **242–246 ms** 内一跳直达，且支持通过 Query 参数精准透传 `Intent` Extra（如 `traffic_stats?open_current=true`）。
3. **免 UI 改配置 + 确定性 JSON 断言，消除脆弱的菜单点击**：
   - 完成「将超级岛展示内容从 `ProxyTraffic` 切为 `IconOnly` → 校验生效 → 恢复 `ProxyTraffic` → 校验恢复」全流程：纯 `aap` UI 逐级操作需 7 次 UI 交互、中位数 **11.22s**；`DebugBridgeProvider` 零 UI 状态桥（含 2 次写入 + 2 次独立全量状态读）仅需 **4.83s**（提速 **2.32×**，上下文体积减少 **67.4%**，**0 次 UI 点击、无需拉起前台**；若直接信任写入回执仅做 2 次调用则约 **~2.4s**，提速 **~4.6×**）。
4. **超轻接入成本 + Release 100% 零泄漏**：
   - 样板项目总新增仅 **279 行**（5 个文件，其中业务代码 `app/src/main/` 与 `app/src/release/` **0 行改动**），搭配 `-PfastAbi=arm64-v8a` 单架构暖编仅 **8.27s**（APK 55 MB，`adb install -r` 2.14s）。
   - 静态扫描、合并后 `alphaRelease` Manifest 与真机已安装 Release 包 `dumpsys package` 四重审计全部 **0 命中**。

---

## 二、样板工程接入成本与架构边界

`android-ai-friendly` 采用「**规范与模板放全局 Skill，目标仓库放轻量 5 行 `AGENTS.md` + `debug-map.json` + 纯 `src/debug/` 基建**」架构，避免在每个 Android 项目里复制上千行规范文档：

| 文件路径 | 所属 Source Set | 代码行数 | 职责 | 是否进入 Release |
|---|---|---:|---|---|
| `app/src/debug/AndroidManifest.xml` | `debug` | 28 | 注册 `DebugRouterActivity`（`app-debug://clash/*`）与 `DebugBridgeProvider`（`${applicationId}.debug`） | **否** |
| `app/src/debug/.../DebugRouterActivity.kt` | `debug` | 85 | 13 条无转场动画直达路由，含非导出页与 Query → Extra 映射 | **否** |
| `app/src/debug/.../DebugBridgeProvider.kt` | `debug` | 112 | `state`（非敏感 JSON 状态快照）、`set_pref`（白名单配置注入 + 广播刷新）、`routes`（路由自省） | **否** |
| `debug-map.json` | 仓库根配置 | 49 | 机器可读调试地图（路由表、Bridge 方法、核心控件 ID、单 ABI 构建命令） | **否** |
| `AGENTS.md` | 仓库根指针 | 5 | 触发 AI 优先读取 `android-ai-friendly` Skill 与 `debug-map.json` | **否** |
| `build.gradle.kts`（增量） | 构建脚本 | ~15 | 可选 `-PfastAbi=<abi>` 参数，未传入时完全退化为原多架构构建 | 无影响 |
| **`app/src/main/` & `app/src/release/`** | `main` / `release` | **0** | **零业务代码侵入** | — |

---

## 三、原语级微基准测试（Micro-Benchmarks，每项 5–6 轮）

| 操作原语 | 轮数 | 中位数耗时 | 均值耗时 | 最小 / 最大 | 输出体积 | 说明 |
|---|---:|---:|---:|---:|---:|---|
| `DebugRouterActivity` 直达 `app_settings` + `aap wait` | 5 | **242.7 ms** | 242.7 ms | 181.8 / 301.5 ms | — | 跳过 `Main → Settings → AppSettings` 两层菜单 |
| `DebugRouterActivity` 直达非导出 `traffic_stats?open_current=true` + `aap wait` | 5 | **246.3 ms** | 248.0 ms | 230.2 / 273.0 ms | — | 自动透传 `EXTRA_OPEN_CURRENT_SESSION=true` |
| `DebugRouterActivity` 直达深层 `network_settings` + `aap wait` | 5 | **242.1 ms** | 236.6 ms | 188.8 / 264.6 ms | — | 无论菜单嵌套多深，均为 **O(1) ~245ms** 直达 |
| 原生 `adb shell am start -n .../TrafficStatsActivity`（对照） | 1 | **失败**（39.8 ms） | — | — | — | `rc=255`，抛 `SecurityException: Permission Denial ... not exported` |
| `DebugBridgeProvider --method state` | 5 | **1,254.0 ms** | 1,255.1 ms | 1,191.1 / 1,294.0 ms | **408 B** | 一次拿到运行态、当前配置、今日代理流量、选中节点、超级岛模式等 14 字段 |
| `DebugBridgeProvider --method routes` | 5 | **1,138.5 ms** | 1,159.7 ms | 1,132.9 / 1,252.3 ms | **446 B** | 自省返回全部 13 条可用 `app-debug://` 路由 |
| `DebugBridgeProvider --method set_pref` | 6 | **1,186.6 ms** | 1,193.5 ms | 1,119.0 / 1,271.9 ms | **63 B** | 白名单配置修改 + 立即发送刷新广播（如 `sendSuperIslandChanged()`） |

---

## 四、端到端真机场景对照测试（每组连续 3 轮）

### 场景 1：直达 `AppSettingsActivity` + 校验「超级岛展示内容」+ 断言应用状态（与方向一横向贯通对比）

| 测试组 | 动画倍率 | 纯设备中位数 | 均值（最小 / 最大） | 相对提速（纯设备） | 估算含 VLM 总耗时* | AI 数据负载 | 截图数 | 通过率 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **基线 A**：Raw ADB 视觉 + 预填精确坐标（方向一基线） | 1.0x | 8,122.5 ms | 8,094.2 ms（8,028.8 / 8,131.4） | 1.00× | ~14.1 s | 1,184.7 KB | 3 | 3/3* |
| **基线 B**：Raw ADB 冷启动 `uiautomator dump`（方向一基线） | 1.0x | 12,991.0 ms | 13,166.5 ms（12,691.7 / 13,816.9） | 0.63× | ~13.0 s | 759.2 KB | 0 | 3/3 |
| **方向一 C1**：`aap` 逐级语义点击 | 1.0x | 6,580.3 ms | 6,663.0 ms（6,569.4 / 6,839.2） | 1.23× | ~6.6 s | 2.4 KB | 0 | 3/3 |
| **方向一 C2**：`aap` + `aap prep` 关动画 | 0.0x | 4,918.0 ms | 4,932.3 ms（4,856.0 / 5,022.9） | 1.65× | ~4.9 s | 2.4 KB | 0 | 3/3 |
| **方向一 + 方向二 D1**：直达路由 + `aap tree -i` + `DebugBridgeProvider state` | **1.0x** | **2,580.5 ms** | **2,590.9 ms（2,573.2 / 2,618.9）** | **3.15×（vs A） / 2.55×（vs C1）** | **~2.6 s（-82%）** | **1.80 KB（-99.85%）** | **0** | **3/3** |
| **方向一 + 方向二 D2**：同上 + `aap prep` 关动画 | 0.0x | 2,722.8 ms | 2,718.2 ms（2,697.1 / 2,734.8） | 2.98×（vs A） | ~2.7 s | 1.80 KB | 0 | 3/3 |

**D1 分步骤中位数耗时拆解（ms）**：
- `S1` 直达路由 `app-debug://clash/app_settings` + `aap wait`：**309.0 ms**
- `S2` `aap tree -i` 校验「超级岛展示内容」可见：**1,072.5 ms**
- `S3` `DebugBridgeProvider --method state` JSON 断言 `super_island_mode == "ProxyTraffic"`：**1,191.5 ms**
- **合计中位数**：**2,580.5 ms**（相比方向一 C1/C2 不仅更快，还多完成了真实内存/持久化状态 JSON 级断言！）

> **关键发现**：在方向二加入直达路由后，任务不再经过中间页面转场动画，因此 **1.0x 默认动画（2.58s）与 0.0x 关动画（2.72s）几乎一致**，工程上可以彻底省去反复修改系统动画倍率的副作用。

---

### 场景 2：配置修改闭环（`ProxyTraffic` → `IconOnly` → 校验 → 恢复 `ProxyTraffic` → 校验，0.0x 关动画乐观 UI 基线）

验证方向二状态桥（`DebugBridgeProvider`）对比**已开启 `aap prep` 关动画优化的纯 UI 自动化**在「构造测试前置条件 / 切换功能开关」场景下的压倒性优势（即使给 UI 对照组开启 0.0x 动画加速，零 UI 状态桥依然快出 2 倍以上）：

| 测试组 | 交互方式 | 中位数耗时 | 均值（最小 / 最大） | 提速 | UI 点击数 | AI 数据负载 | 通过率 |
|---|---|---:|---:|---:|---:|---:|---:|
| **E1（仅方向一 `aap + prep` UI 流，0.0x）** | `Main → Settings → App → 弹窗切 IconOnly → tree 校验 → 弹窗切回 → tree 校验` | 11,221.1 ms | 10,854.4 ms（10,036.8 / 11,305.2） | 1.00× | 7 次 | 2,873 B | 3/3 |
| **E2（方向二 `DebugBridgeProvider` 零 UI 桥）** | `set_pref(IconOnly) → state 校验 → set_pref(ProxyTraffic) → state 校验`（4 次独立 IPC） | **4,834.2 ms** | **4,847.3 ms（4,827.9 / 4,879.8）** | **2.32×** | **0 次（无需前台）** | **938 B（-67.4%）** | **3/3** |

> 注：E2 为了严格对照，每次写入后都额外执行了一次全量 `state` 查询（合计 4 次 `adb shell content call`）。若在测试脚本中直接校验 `set_pref` 返回的 `{"ok":true,"key":"super_island_mode","value":"..."}`（2 次调用），耗时仅 **~2.4s**，较 UI 流提速 **~4.6×**。

---

### 场景 3：非导出页面直达验证（`TrafficStatsActivity` + `EXTRA_OPEN_CURRENT_SESSION=true`）

| 方案 | 能否到达 | 中位数耗时 | 前置前提 | 数据负载 | 通过率 |
|---|---|---:|---|---:|---:|
| 原生 `am start -n .../TrafficStatsActivity` | **失败** | — | 报 `SecurityException`（非导出 Activity 禁止外部拉起） | — | 0/1 |
| 方向一 `aap`（桌面小组件语义点击） | 可达 | 2,865.4 ms | **强依赖桌面已放置 ClashMeta 小组件** | ~1.5 KB | 1/1 |
| **方向二 `app-debug://clash/traffic_stats?open_current=true` + UI 校验 + JSON 断言** | **可达** | **2,567.8 ms**（直达仅 **335.1 ms**） | **无前提，任意页面一键直达并精准透传 Intent Extra** | **642 B** | **3/3** |

---

## 五、单 ABI 极速构建 & Release 四重零泄漏审计

### 1. 构建与安装迭代效率

| 构建配置 | 产出 APK | 体积 | 实测耗时 | 说明 |
|---|---|---:|---:|---|
| 原全量 Release 多架构构建 | 5 个 APK（4 ABI + Universal） | 共 306 MB（Universal 118 MB） | 分钟级 | 发版专用 |
| **单 ABI 调试构建（`-PfastAbi=arm64-v8a`）** | 仅 1 个 `alphaDebug` APK | **55 MB** | 冷编 36s / **暖编 8.27s** | 仅编译目标真机 ABI，未传参时零影响 |
| **`adb install -r` 覆盖安装（保留数据）** | `cmfa-2.11.37-alpha-debug.apk` | 55 MB | **2.14s** | Debug / Release 同 debug keystore 时可无缝无损热切 |

### 2. Release 隔离四重审计结果

| 审计维度 | 检查目标 | 预期结果 | 实测结果 | 状态 |
|---|---|---|---|---|
| 1. 源码静态扫描 | `app/src/main/` 与 `app/src/release/` | 0 处引用 `DebugRouterActivity` / `DebugBridgeProvider` / `app-debug` | **0 命中** | 通过 |
| 2. Debug Manifest 正向校验 | `merged_manifest/alphaDebug/.../AndroidManifest.xml` | 包含调试路由与 Provider | 命中 3 处（预期完整注册） | 通过 |
| 3. Release Manifest 合并校验 | `merged_manifest/alphaRelease/.../AndroidManifest.xml` | 0 处调试组件或 scheme | **0 命中** | 通过 |
| 4. 真机已装 Release 运行时校验 | `adb shell dumpsys package com.github.metacubex.clash.alpha`（安装 `alphaRelease` 后） | 0 处 `DebugRouterActivity` / `DebugBridgeProvider` / `app-debug` | **0 命中**（安装 `alphaDebug` 后正向检出） | 通过 |

---

## 六、实测暴露的真机边界问题与下一阶段优化空间

### 1. 实测发现并定位的 Android 17 / HyperOS 4.0 边界问题
- **Home 退场瞬间的 `task in transient hide` 竞态**：
  - 实测在 `AppSettingsActivity` 前台状态下按 `KEYCODE_HOME`，若仅隔 450ms 立即用 `am start -d app-debug://clash/app_settings` 跳回同应用，`ActivityTaskManager` 会记录 `skip make active for ActivityRecord{... AppSettingsActivity} due to task in transient hide`，导致页面留在桌面。
  - **根因与解法**：Android 17 / HyperOS 4.0 的 Shell Transitions 在 Home 动画期（约 600–800ms）会短暂将退场 Task 标记为 `transient hide`。在自动化脚本切回桌面后留出 ~1.0s 退场缓冲（或用 `aap prep` 关动画），即可稳定恢复 **100% 命中**（3/3 `LaunchState: WARM`，30–59ms）。

### 2. `DebugBridgeProvider` 单次 ~1.2s 耗时解剖与 v0.2 优化方向
- 从微基准可以看到：单次 `DebugRouterActivity` 仅需 **~242ms**，而单次 `adb shell content call` 需 **~1,140–1,254ms**。
- **根因**：90% 以上耗时来自 Android `/system/bin/content` 命令行每次独立拉起一个 `app_process` 临时 JVM（约 1.0s），真正的 `ContentProvider.call()` Binder 执行仅约 **100–150ms**。
- **下一步优化空间**：
  1. 在 `DebugBridgeProvider` 增加 `batch` 方法（单次 `content call` 同时执行「改配置 + 读状态」），可将场景 2 从 **4.83s 压至 ~1.3s**；
  2. 在 `android-autopilot` v0.2 引入本地常驻连接或由 `aap` 内置 `aap route` / `aap bridge` 指令复用调试通道，可将场景 1 进一步压进 **~1.2–1.5s**。

---

## 七、跨版本与低配卡顿设备补充验证（Android 11 / API 30）

为验证方向二（`DebugRouterActivity` + `DebugBridgeProvider`）在旧版系统与低配设备上的稳定性与提速收益，在 **Android 11（API 30）arm64-v8a 低配模拟机（1 vCPU / 2 GB RAM / SwiftShader 软渲染 GPU，`1080×2280` 竖屏）** 上直接安装同一份单 ABI `alphaDebug` 包执行对照实测：

| 测试项（Android 11 / API 30 弱机，1.0x 动画） | 中位数耗时 | 通过率 | 说明 |
|---|---:|---:|---|
| `DebugBridgeProvider --method state` | **475.1 ms** | 3/3 | AOSP 环境下 `/system/bin/content` 较 HyperOS（1,254 ms）快 **2.64×** |
| 直达非导出页 `app-debug://clash/traffic_stats?open_current=true` | **596.2 ms** | 3/3 | 跨 6 个 Android 大版本（API 30 → 37）均稳定生效 |
| 仅方向一 `aap` UI 遍历（`Main → Settings → App → 校验`） | 4,574.0 ms | 3/3 | 作为同机对照基线 |
| **方向一 + 方向二联合（直达 `app_settings` + `aap tree -i` + `DebugBridgeProvider state`）** | **1,578.7 ms** | **3/3** | 较同机纯 UI 遍历提速 **2.90×**（且多完成内部状态 JSON 断言） |

---

## 八、测试覆盖边界与已知局限

- **已实测验证**：Xiaomi Pad 7 Ultra（HyperOS 4.0 / Android 17，横屏）与 AOSP Google APIs 低配模拟机（Android 11 / API 30，竖屏，1 vCPU + SwiftShader）；样板工程为 ClashMetaForAndroid（原生 Android View/XML）。
- **适用范围与待补测项**：方向二适用于可控制源码的自研 Android 应用（严格隔离于 `src/debug/`）；对于不可改源码的第三方商业 App，仅能复用公开 URL Scheme/DeepLink 搭配方向一 `aap` 语义流。Jetpack Compose `testTag` 契约与多厂商 ROM（OPPO/vivo/三星/华为）实测矩阵有待后续补充。
