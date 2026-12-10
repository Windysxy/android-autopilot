# Android 自研工程调试改造（`android-ai-friendly`）真机评测报告

如果说命令行工具 `android-autopilot`（`aap`）解决的是**从外部操作任意 Android 手机**的问题，那么 `android-ai-friendly` 解决的就是更进一步的问题：**当这个 App 是我们自己写代码编译的，能不能在 Debug 调试包里提前给 AI 留好“后门”（页面直达入口和内部状态接口），让调试再快一截，同时保证正式发版时一行调试代码都不带进去？**

这篇报告记录了我们在 1 号样板项目（ClashMetaForAndroid）上接入这套改造方案后的真实耗时、接入工作量和正式包隔离检查结果。

- **测试日期**：2026-12-04
- **测试真机**：Xiaomi Pad 7 Ultra（`25032RP42C`）
- **系统与分辨率**：Android 17（API 37）/ HyperOS 4.0，横屏 `3200×2136`
- **样板工程**：ClashMetaForAndroid Alpha（`com.github.metacubex.clash.alpha`，分支 `feat/builtin-shadowrocket-rules`，commit `b8bca78d`）
- **使用工具**：`android-autopilot`（`aap` v0.1.0）+ `android-ai-friendly` Skill（v0.1.0）
- **测试说明**：同一套脚本连续采集，分别在默认 1.0x 动画和关闭动画（0.0x）下对照测试；测完已装回原 `alphaRelease` 正式包并恢复系统默认设置。

> **先解释几个 Android 工程里的词**：
> - **`src/debug/` 目录（Source Set）**：Android Gradle 构建系统支持按构建类型分目录放代码。放在 `app/src/debug/` 下的代码和配置，**只会在打 Debug 调试包时参与编译**，打 Release 正式包时会被完全忽略。
> - **非导出页面（`android:exported="false"`）**：为了安全，Android 应用里很多二级、三级页面默认不允许外部程序直接通过 `adb shell am start` 拉起，强行拉起会报 `SecurityException`。在 Debug 包里放一个中转页（`DebugRouterActivity`），就能在 App 内部合法跳过去。
> - **`ContentProvider` 状态桥（`DebugBridgeProvider`）**：利用 Android 系统自带的 `adb shell content call` 命令调用 App 内部 Debug 专用组件，直接返回 JSON 格式的内存/配置状态，或者按白名单修改某项开关，不用点界面。
> - **单 ABI 构建（`-PfastAbi=arm64-v8a`）**：正式发版通常要一次编好几种 CPU 架构（32 位、64 位、模拟器 x86 等），体积大、编译慢；本地调试时只编当前手头真机对应的 `arm64-v8a` 架构，能省掉大量编译和安装时间。

---

## 一、先看核心结论

把外部工具 `aap` 和工程内部改造 `android-ai-friendly` 合起来用，真机实测带来 4 点明显收益：

1. **端到端调试再提速 2.55 倍（且不用改手机动画开关）**：
   - 还是跟之前一样的任务（打开 `AppSettingsActivity` → 检查「超级岛展示内容」可见 → 确认应用状态）：在手机保持默认 1.0x 动画的情况下，联合方案中位数只要 **2.58 秒**（3/3 全通过）。对比原始 ADB 截屏方案（8.12 秒纯设备 / 约 14.1 秒含大模型看图）快了 **3.15 倍**（含看图约 **5.47 倍**，耗时减少约 **82%**）；比纯 `aap` 一级一级点进去（6.58 秒）又快了 **2.55 倍**。
   - 因为直达路由跳过了所有中间页面的切换动画，**开默认动画（2.58 秒）和关动画（2.72 秒）几乎没差别**，平时联调不用再去动手机的系统动画设置。
2. **不管页面藏得多深、哪怕不允许外部直接打开，都能 245ms 一跳直达**：
   - 不管页面藏在二级设置还是三级菜单，甚至设置了 `android:exported="false"`（原生 `am start -n` 直接报错被拒），通过 `DebugRouterActivity`（`app-debug://clash/*`）都能在 **242–246 ms** 内一步直达，还支持在链接参数里直接传 `Intent` 参数（比如 `traffic_stats?open_current=true`）。
3. **修改配置和查状态可以不点界面，又快又准**：
   - 测试「把超级岛展示模式从 `ProxyTraffic` 改成 `IconOnly` → 检查生效 → 改回 `ProxyTraffic` → 再次检查」：如果让 `aap` 关掉动画后在界面里一步步点，要点 7 次、耗时 **11.22 秒**；改用 `DebugBridgeProvider` 直接读写状态（包含 2 次修改 + 2 次独立全量状态检查）只要 **4.83 秒**（快 **2.32 倍**，数据量减少 **67.4%**，全程 **0 次点击、甚至不用把 App 拉到前台**；如果直接信写入返回的回执只调 2 次接口，耗时只要约 **2.4 秒**，快约 **4.6 倍**）。
4. **接入成本很低，且确认不会漏进正式版**：
   - 整个样板工程一共只新增了 **279 行**代码（5 个文件），正式业务代码目录 `app/src/main/` 和 `app/src/release/` **一行没改**。
   - 加上单架构编译参数 `-PfastAbi=arm64-v8a` 后，增量编译只要 **8.27 秒**（APK 55 MB，`adb install -r` 覆盖安装 2.14 秒）。
   - 我们对源码、合并后的 Release Manifest 以及装到真机上的 Release 正式包做了 4 轮检查，调试组件残留全部为 **0**。

---

## 二、改造成本有多大？（样板项目文件清单）

为了让这套方法能快速复制到其他 Android 项目，规范文档和代码模板全部放在全局 Skill 里，具体到单个项目仓库，只需要放一个 5 行的 `AGENTS.md` 提示、一份调试清单 `debug-map.json`，以及纯 `src/debug/` 目录下的几个调试文件：

| 文件路径 | 所属构建目录 | 行数 | 作用 | 会打包进正式版吗？ |
|---|---|---:|---|---|
| `app/src/debug/AndroidManifest.xml` | `debug` | 28 | 注册 `DebugRouterActivity`（`app-debug://clash/*`）和 `DebugBridgeProvider` | **不会** |
| `app/src/debug/.../DebugRouterActivity.kt` | `debug` | 85 | 提供 13 条无动画直达路由，支持非导出页和链接参数转 `Intent` 参数 | **不会** |
| `app/src/debug/.../DebugBridgeProvider.kt` | `debug` | 112 | 提供 `state`（返回非敏感状态 JSON）、`set_pref`（按白名单改配置并触发广播刷新）、`routes`（列出所有可用路由） | **不会** |
| `debug-map.json` | 仓库根目录 | 49 | 给 AI 看的调试地图（写明路由表、接口名、核心控件 ID 和快速编译命令） | **不会** |
| `AGENTS.md` | 仓库根目录 | 5 | 告诉 AI 优先读取 `android-ai-friendly` Skill 和 `debug-map.json` | **不会** |
| `build.gradle.kts`（少量改动） | 构建脚本 | ~15 | 支持可选的 `-PfastAbi=<abi>` 单架构参数，不传参数时行为完全不变 | 不影响正式包 |
| **`app/src/main/` 与 `app/src/release/`** | `main` / `release` | **0** | **原有业务代码零改动** | — |

---

## 三、单项接口耗时测试（每项测 5–6 轮）

| 单项操作 | 轮数 | 中位数耗时 | 平均耗时 | 最快 / 最慢 | 返回大小 | 说明 |
|---|---:|---:|---:|---:|---:|---|
| 路由直达 `app_settings` + `aap wait` | 5 | **242.7 ms** | 242.7 ms | 181.8 / 301.5 ms | — | 直接跳过 `主页 → 设置 → 应用设置` 两层菜单 |
| 路由直达非导出页 `traffic_stats?open_current=true` + `aap wait` | 5 | **246.3 ms** | 248.0 ms | 230.2 / 273.0 ms | — | 自动传递 `EXTRA_OPEN_CURRENT_SESSION=true` |
| 路由直达深层页 `network_settings` + `aap wait` | 5 | **242.1 ms** | 236.6 ms | 188.8 / 264.6 ms | — | 不管页面藏在几级菜单里，都是约 **245ms** 直达 |
| 对比：原生 `adb shell am start -n .../TrafficStatsActivity` | 1 | **失败**（39.8 ms） | — | — | — | 返回 `rc=255`，报 `SecurityException`（非导出页禁止外部拉起） |
| `DebugBridgeProvider --method state` | 5 | **1,254.0 ms** | 1,255.1 ms | 1,191.1 / 1,294.0 ms | **408 B** | 一次查出运行状态、当前配置、今日流量、当前节点、超级岛模式等 14 个字段 |
| `DebugBridgeProvider --method routes` | 5 | **1,138.5 ms** | 1,159.7 ms | 1,132.9 / 1,252.3 ms | **446 B** | 列出当前支持的全部 13 条 `app-debug://` 路由 |
| `DebugBridgeProvider --method set_pref` | 6 | **1,186.6 ms** | 1,193.5 ms | 1,119.0 / 1,271.9 ms | **63 B** | 按白名单修改配置并立即发刷新广播（如 `sendSuperIslandChanged()`） |

---

## 四、三个真实调试场景对比（每组连续跑 3 轮）

### 场景 1：直达「应用设置」+ 检查「超级岛展示内容」显示 + 确认内部状态

把这组结果和前一篇报告里的原始 ADB、纯 `aap` 放在一起对比：

| 测试组 | 动画倍率 | 纯设备中位数 | 平均（最快 / 最慢） | 纯设备相对提速 | 含看图估算总耗时* | 发给 AI 数据量 | 截图数 | 通过率 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **基线 A**：原始 ADB 截屏 + 预填坐标 | 1.0x | 8,122.5 ms | 8,094.2 ms（8,028.8 / 8,131.4） | 1.00× | ~14.1 s | 1,184.7 KB | 3 | 3/3* |
| **基线 B**：原始 ADB `uiautomator dump` | 1.0x | 12,991.0 ms | 13,166.5 ms（12,691.7 / 13,816.9） | 0.63× | ~13.0 s | 759.2 KB | 0 | 3/3 |
| **仅 `aap`（C1）**：逐级按文字点击 | 1.0x | 6,580.3 ms | 6,663.0 ms（6,569.4 / 6,839.2） | 1.23× | ~6.6 s | 2.4 KB | 0 | 3/3 |
| **仅 `aap`（C2）**：逐级点击 + 关动画 | 0.0x | 4,918.0 ms | 4,932.3 ms（4,856.0 / 5,022.9） | 1.65× | ~4.9 s | 2.4 KB | 0 | 3/3 |
| **联合方案（D1）**：直达路由 + `aap tree -i` + `state` 接口断言 | **1.0x** | **2,580.5 ms** | **2,590.9 ms（2,573.2 / 2,618.9）** | **3.15×（比 A）/ 2.55×（比 C1）** | **~2.6 s（快 82%）** | **1.80 KB（省 99.85%）** | **0** | **3/3** |
| **联合方案（D2）**：同上 + 关动画 | 0.0x | 2,722.8 ms | 2,718.2 ms（2,697.1 / 2,734.8） | 2.98×（比 A） | ~2.7 s | 1.80 KB | 0 | 3/3 |

**D1 每一步耗时拆解（中位数）**：
- `S1` 直达路由 `app-debug://clash/app_settings` + `aap wait`：**309.0 ms**
- `S2` 用 `aap tree -i` 检查「超级岛展示内容」在界面上可见：**1,072.5 ms**
- `S3` 用 `DebugBridgeProvider --method state` 校验内部配置确实是 `super_island_mode == "ProxyTraffic"`：**1,191.5 ms**
- **合计**：**2,580.5 ms**（比纯界面点击不仅快了一倍多，还多做了内部数据的精确断言）。

> **一个很实用的发现**：加上直达路由后，因为不再经过多级页面切换，手机开着默认 1.0x 动画（2.58 秒）和特意关掉动画（2.72 秒）几乎一样快，平时调试不用再去动系统动画设置。

---

### 场景 2：来回切换功能配置并验证（`ProxyTraffic` → `IconOnly` → 校验 → 恢复 → 校验）

这里专门拿**已经关掉动画（0.0x）的纯 UI 自动化**当对照组，对比**直接调状态桥接口**在构造测试前置条件、切换功能开关这类任务上的差距：

| 测试组 | 操作方式 | 中位数耗时 | 平均（最快 / 最慢） | 提速 | 界面点击次数 | 发给 AI 数据量 | 通过率 |
|---|---|---:|---:|---:|---:|---:|---:|
| **E1（仅 `aap` 关动画走界面，0.0x）** | 主页 → 设置 → 应用 → 弹窗切 `IconOnly` → 读树校验 → 弹窗切回 → 读树校验 | 11,221.1 ms | 10,854.4 ms（10,036.8 / 11,305.2） | 1.00× | 7 次 | 2,873 B | 3/3 |
| **E2（`DebugBridgeProvider` 不点界面）** | `set_pref(IconOnly)` → `state` 校验 → `set_pref(ProxyTraffic)` → `state` 校验（共 4 次调用） | **4,834.2 ms** | **4,847.3 ms（4,827.9 / 4,879.8）** | **2.32×** | **0 次（不用切前台）** | **938 B（省 67.4%）** | **3/3** |

> 注：E2 为了严格对比，每次改完配置后都多查了一次完整的 `state`（一共 4 次 `adb shell content call`）。如果直接看 `set_pref` 返回的确认结果（2 次调用），总耗时只要约 **2.4 秒**，比点界面快约 **4.6 倍**。

---

### 场景 3：直达不允许外部打开的页面（`TrafficStatsActivity` 并传参）

| 方案 | 能不能打开 | 中位数耗时 | 使用前提 | 发给 AI 数据量 | 通过率 |
|---|---|---:|---|---:|---:|
| 原生 `am start -n .../TrafficStatsActivity` | **失败** | — | 报 `SecurityException`（页面 `exported="false"` 禁止外部拉起） | — | 0/1 |
| 仅用 `aap`（去桌面点小组件） | 可以 | 2,865.4 ms | **前提是桌面上必须已经摆好了 ClashMeta 小组件** | ~1.5 KB | 1/1 |
| **直达路由 `app-debug://clash/traffic_stats?open_current=true` + 界面与状态校验** | **可以** | **2,567.8 ms**（打开页面仅 **335.1 ms**） | **无任何前提，从任意页面一键直达并精准传参** | **642 B** | **3/3** |

---

## 五、单架构快速编译 & 正式包隔离检查

### 5.1 编译和安装耗时对比

| 构建方式 | 生成 APK | 大小 | 实测耗时 | 说明 |
|---|---|---:|---:|---|
| 原先的完整多架构 Release 构建 | 5 个 APK（4 种架构 + 通用包） | 共 306 MB（通用包 118 MB） | 分钟级 | 发版时用 |
| **单架构 Debug 构建（`-PfastAbi=arm64-v8a`）** | 仅 1 个 `alphaDebug` APK | **55 MB** | 首次 36s / **增量编译 8.27s** | 只编当前真机架构，不传参时不影响原有流程 |
| **`adb install -r` 覆盖安装（保留本地数据）** | `cmfa-2.11.37-alpha-debug.apk` | 55 MB | **2.14s** | 用同一套调试签名时可以直接覆盖切换 |

### 5.2 确认调试代码没有漏进正式版（4 项检查）

| 检查项 | 检查位置 | 预期结果 | 实测结果 | 结论 |
|---|---|---|---|---|
| 1. 源码静态扫描 | `app/src/main/` 与 `app/src/release/` | 不应出现 `DebugRouterActivity`、`DebugBridgeProvider`、`app-debug` | **0 处** | 通过 |
| 2. Debug 包清单正向检查 | 合并后的 `alphaDebug` `AndroidManifest.xml` | 应该能看到调试路由和 Provider | 命中 3 处（符合预期） | 通过 |
| 3. Release 包清单检查 | 合并后的 `alphaRelease` `AndroidManifest.xml` | 不应出现任何调试组件或路由协议 | **0 处** | 通过 |
| 4. 真机已装正式包检查 | 真机装完 `alphaRelease` 后查 `dumpsys package` | 运行时包信息里不含任何调试组件 | **0 处**（换装 `alphaDebug` 后能正常查到） | 通过 |

---

## 六、实测发现的边界问题与优化方向

### 6.1 Android 17 / HyperOS 4.0 上踩到的一个系统动画坑

- **现象**：当 `AppSettingsActivity` 正在前台时，如果按 Home 键回桌面后只等 450ms 就立刻用 `am start -d app-debug://clash/app_settings` 重新拉起，系统日志会打印 `skip make active ... due to task in transient hide`，画面停在桌面进不去。
- **原因与处理**：Android 17 / HyperOS 4.0 的窗口退场动画大约持续 600–800ms，动画没播完时系统会短暂忽略重新拉起同一应用的请求。脚本里回桌面后多留约 1 秒缓冲（或者关掉动画），就能稳定 3/3 正常拉起（热启动仅 30–59ms）。

### 6.2 为什么 `DebugBridgeProvider` 单次要花 ~1.2 秒？怎么继续提速？

- 前面的单项测试里，跳页面只要 **~242ms**，但调一次 `adb shell content call` 查状态却花了 **1,140–1,254ms**。
- **原因**：90% 以上的时间并不是花在 App 里，而是 Android 系统的 `/system/bin/content` 命令每次执行都要临时拉起一个独立的 Java 进程（`app_process`，耗时约 1 秒），真正执行 `ContentProvider.call()` 代码只花了 **100–150ms**。
- **后续可以这样优化**：
  1. 在 `DebugBridgeProvider` 里加一个 `batch` 方法，一次 `content call` 同时完成“改配置 + 读新状态”，场景 2 的耗时就能从 **4.83 秒压到 ~1.3 秒**；
  2. 结合 `aap` 的常驻进程或内置 `aap route` / `aap bridge` 复用连接，场景 1 可以进一步压进 **1.2–1.5 秒**。

---

## 七、在 Android 11 低配模拟机上的兼容验证

为了确认这套 `src/debug/` 改造在老版本 Android 和低配设备上一样稳定，我们把同一份单架构 `alphaDebug` 包直接装到了 **Android 11（API 30）1 核低配模拟机**（2 GB 内存、SwiftShader 软渲染、`1080×2280` 竖屏）上重跑了关键项目：

| 测试项（Android 11 低配模拟机，默认 1.0x 动画） | 中位数耗时 | 通过率 | 说明 |
|---|---:|---:|---|
| `DebugBridgeProvider --method state` | **475.1 ms** | 3/3 | 原生 AOSP 系统下 `/system/bin/content` 比 HyperOS（1,254ms）快 **2.64 倍** |
| 直达非导出页 `app-debug://clash/traffic_stats?open_current=true` | **596.2 ms** | 3/3 | 从 Android 11 到 Android 17 跨 6 个大版本都能正常直达 |
| 对照：仅用 `aap` 逐级点界面（`主页 → 设置 → 应用 → 校验`） | 4,574.0 ms | 3/3 | 同机纯界面遍历基线 |
| **联合方案（直达 `app_settings` + `aap tree -i` + `state` 接口断言）** | **1,578.7 ms** | **3/3** | 比同机纯界面点击快 **2.9 倍**，还多做了内部状态 JSON 校验 |

---

## 八、适用范围与待补充项

- **已实测设备**：Xiaomi Pad 7 Ultra（HyperOS 4.0 / Android 17 横屏）和 AOSP 低配模拟机（Android 11 / API 30 竖屏）；样板工程为使用原生 Android View/XML 的 ClashMetaForAndroid。
- **适用边界**：这套 `src/debug/` 改造适用于自己有源码的 Android 项目；如果是没有源码的第三方 App，只能用外部工具 `aap` 配合 App 自己公开的 DeepLink 来操作。Jetpack Compose 的 `testTag` 约定以及更多国产 ROM（OPPO/vivo/三星/华为）的真机表现，留待后续继续补测。
