# 嘉立创 EDA 专业版（EasyEDA Pro / JLCEDA Pro）原生 CLI 操作指南与避坑

> **首选路线：官方桌面端内置原生 CLI（`lceda-pro` / `easyeda-pro`，V4.1.70+，推荐 V4.1.118+，无需任何外部 MCP、Node.js 桥接或插件连接器）。**
> 通用硬件工程原则沿用 [SKILL.md](../SKILL.md)；复杂高密多层主控板优先走 Altium + `pcbtwin`，嘉立创 Pro 主要用于既有工程维护与中小规模快速打样板。

---

## 一、官方内置原生 CLI 工作流（首选 · 零 MCP）

嘉立创 EDA 专业版桌面客户端从 **V4.1.70** 起将完整命令行客户端直接内置于可执行文件本体（国内版 `lceda-pro.exe`，海外版 `easyeda-pro`；在线、半离线与离线模式均支持，网页版不支持）。

### 1.1 会话首步：检测安装路径、发行版与版本门禁

每次新会话开始时先运行跨平台检测脚本（只读，不自动启动或关闭编辑器），切忌混用 `lceda-pro` 与 `easyeda-pro` 的会话：

```powershell
# Windows PowerShell（推荐）
.\mcps\easyeda\detect-easyeda-cli.ps1
# 或 Git Bash / macOS / Linux
bash ./mcps/easyeda/detect-easyeda-cli.sh
```

**功能版本门禁表**（先读版本号，再决定是否启用对应 API，绝不盲调）：

| 最低版本 | 解锁能力 | 缺失时的降级做法 |
|---|---|---|
| **V4.1.70** | 内置 CLI 基础命令（`doctor`、`open`、`session`、`invoke`、`functions`、`doc`、`--search`、`--mcp`） | 低于 `4.1.70` 不支持原生 CLI，提示升级客户端或退回第三节旧版兼容方案 |
| **V4.1.79** | `DMT_Project.waitForReady`、`DMT_EditorControl.waitForDocumentReady` | — |
| **V4.1.83** | 原理图高速异步 **Source API**（`SCH_Source*`，免开页、不走画布渲染） | 退回传统画布 API（`SCH_Primitive*`） |
| **V4.1.91** | `SCH_SourcePin.getGeometry`（返回已含旋转/镜像的引脚朝向与包围盒） | 手工由器件姿态推算引出线方向 |
| **V4.1.106** | `SCH_SourceDocument.waitForPersistReady` / `getPersistState`（`.eprj3` 落盘屏障） | 显式保存并校验落盘时间戳 |
| **V4.1.118** *(推荐)* | `SCH_Document.waitForAllDocsConsistent`（网表/DRC/画布读模型一致性屏障） | 回退传统画布 API 并显式刷新核对，绝不静默读脏缓存 |

### 1.2 核心纪律：运行时发现命令 + 渐进式 `doc` 查询

CLI 子命令与 API 随版本持续演进，**永远以本机客户端的实时 `--help` 与 `doc` 输出为唯一权威**，绝不靠记忆猜参数：

```bash
lceda-pro --help                                       # 查权威命令列表与精确版本号
lceda-pro --search gerber                              # 用英文关键词模糊检索命令
lceda-pro <command> --help                             # 执行前先读当前命令帮助

# 渐进式查询官方 API 与文件格式文档（严禁直接跑无参 `doc api` / `doc format` 撑爆上下文！）
lceda-pro doc api --search createBoard                 # 第 1 步：关键词检索
lceda-pro doc api --class-name DMT_Board               # 第 2 步：查单个类的方法与 callPath
lceda-pro doc api --class-name DMT_Board --method-name createBoard  # 第 3 步：查单个方法详情
lceda-pro doc format --search wire                     # 查设计文件格式类型名
lceda-pro doc format --class-name TMSchComponent       # 查具体结构字段定义
```

### 1.3 Session 生命周期、`.eprj3` 双向同步与 `invoke`

| 命令 | 用途与安全边界 |
|---|---|
| `lceda-pro doctor` | 探测本地服务与身份（`doctor` 成功不等于已打开工程） |
| `lceda-pro open [--path <工程.eprj3>] [--headless]` | 打开窗口并返回 `sessionId`；`.eprj3` 文件夹工程与编辑器保持双向同步（改磁盘自动重载、编辑器保存自动落盘） |
| `lceda-pro session list` | 列出所有窗口会话与来源（`origin: cli` vs `origin: user`） |
| `lceda-pro invoke --session <id> --code "..."` | 在编辑器内执行 async JS 片段（返回 JSON）；大脚本改用文件读取或短块，勿撞 OS 命令行长度上限 |
| `lceda-pro session close --session <id> --destroy` | **任务结束必须关闭自己建的 CLI 会话并带 `--destroy`**；严禁擅自关闭/终止 `origin: user` 窗口，严禁未经用户明确要求执行 `stop` / `session abort` / `activate` |

- **可选内置 MCP**：若个别客户端必须使用 MCP 协议，新版客户端本身已直接内置 `lceda-pro --mcp stdio` 与 `lceda-pro --mcp http --port 3030`（运行 `lceda-pro --mcp --help` 核对当前语法），不再需要外部 Node.js MCP 桥接服务。

### 1.4 原理图 Source API 与双等待屏障（关键铁律）

- **原理图优先用 `SCH_Source*`**：`sch_SourceDocument`、`sch_SourcePrimitiveComponent`、`sch_SourcePrimitiveWire`、`sch_SourcePrimitiveAttribute`（网络标签在此类下，不在文本类下）、`sch_SourcePin`。每次调用必须显式传完整三元组 `{ projectId, schematicName, pageName }`（从 `DMT_Schematic.getAllSchematicsInfo()` 读取，禁止猜测）。
- **PCB 暂用稳定画布 API**：当前版本 `PCB_Source*` / `DMT_Source*` 仍处 Alpha 阶段（且无 `PCB_SourceDocument`），PCB 操作优先用稳定的 `PCB_Primitive*` 接口，勿假设 PCB Source API 与原理图对等。
- **严检内层 `res.ok` 并等待正确屏障**：`invoke` 外层 `ok: true` 仅代表 JS 代码跑完，不代表写入成功或已落盘！
  1. 先校验 `res.ok`（失败直接抛错，不继续往下写）；
  2. **读磁盘 / 切会话 / 交接 `.eprj3` 前**：必须等待 `await eda.sch_SourceDocument.waitForPersistReady({ projectId })`（云端工程返回 `{ notApplicable: true }` 视为通过；遇 `PERSIST_TIMEOUT` 可放大 `timeoutMs` 至最大 `120000` 重试，遇 `PERSIST_FAILED` 按真实失败处理）；
  3. **导出网表 / 跑 DRC / 查飞线 / 截图前**：必须等待 `await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 })`。
- **Source 写入是字面精确的**：不会自动吸附、合并或清理旧图元——导线必须水平/垂直且端点与引脚精确重合（穿过引脚不算连接，十字交叉默认不连）；`properties` 中禁止传内部保留键（`Symbol`、`Device`、`Footprint`、`Unique ID` 等，否则报 `PARAM_INVALID`）。

### 1.5 Windows PowerShell 捕获输出必避大坑

> **实测铁律**：嘉立创桌面端 `lceda-pro.exe` / `easyeda-pro.exe` 为 GUI 子系统程序，在 Windows PowerShell 中直接写 `$x = & lceda-pro --help` 或 `& lceda-pro ... > out.txt` **会拿到空输出**！
>
> **正确调用方式**（三选一）：
> 1. 优先用 **Git Bash** 或 **Python `subprocess.run([exe, ...], capture_output=True, text=True)`** 直接调用；
> 2. 在 PowerShell 中必须走管道 `& $exe ... | Out-String`；
> 3. 或用 `Start-Process -FilePath $exe -ArgumentList ... -Wait -NoNewWindow -RedirectStandardOutput out.txt`。

---

## 二、实战避坑清单（原理图 / PCB / 工程交付通用）

### 2.1 后台无干扰与可视化核验
- **严禁抢前台**：禁止调用 `activate` 拉起前台窗口或做全局键鼠模拟；优先用 `--headless` 会话、后台 API 与导出物（Gerber / BOM / 网表 / PNG 截图）自行回读核验。
- **以实测回读为准，不信外层成功提示**：每次关键修改后执行保存、等待对应屏障、再做新回读或导出截图；原生 `DRC` 存在未解决违规即判失败。

### 2.2 原理图与网络陷阱
- **坐标系与单位**：原理图用 raw 单位（10 mil）、**Y 轴向上**、5 raw 网格；PCB 常用 mil。画模块框 `sch_PrimitiveRectangle.create(topLeftX, topLeftY, w, h)` 时 `topLeftY` 是上边沿（更大 Y 值）、高度向下延伸；矩形背景须显式填 `fillColor: "none"`（`null` 可能带默认填充遮挡器件）。
- **红色显示文字 ≠ 电气连接**：严禁只放文本冒充网络标签；必须使用真实网络标签（`SCH_SourcePrimitiveAttribute.addNetLabel`）或网络端口，并经网表导出复核电气连通性。
- **删器件不会自动删其扇出网络标签与导线**：修改或替换原理图器件前，必须先按引脚/坐标邻域清理旧导线与旧网络标签，避免残留孤立网络标签造成隐性短接。
- **同极导通器件防短路**：四脚轻触开关（如 TS-1187A）内部 `1=2`、`3=4` 同极导通，绝不可给同极两脚赋不同网络。
- **API 细节避坑**：
  1. `otherProperty` 键名用英文（如 `"Supplier Part"`、`"Manufacturer"`），中文键可能触发异常；
  2. `sch_PrimitiveComponent.getAll()` 可能返回无位号的符号/标志对象，统计真实器件须过滤 `designator != null`；
  3. 文本对齐枚举若上下文未注入，按 `doc api` 查实对应数值后再传；
  4. 大 JSON 参数写临时文件传输，避免命令行转义截断。

### 2.3 PCB 布局、铺铜与 `pcbtwin` 多层数字孪生闭环
- **复杂多层板（6~8 层 BGA / 高压板）直接接入 `pcbtwin`**：`pcbtwin` 已原生支持嘉立创 `.eprj3` 文件夹、`.epro2` 工程包、`.epcb2`/`.epcb` 与 `lceda-pro invoke` 实时快照——可先用 `pcbtwin parse-easyeda` 建同构 `board.json`（含经实板验证的 `TOP` 与 `BOT` 镜像焊盘变换、真实叠层与板内铣槽），在离线孪生里跑完逐束手画、`padfix → arcify → finalize` 同心原生圆弧、实心 `Region`/`C1` 渐变、逐网高亮审计与绕槽高压检查，再用 `pcbtwin sync-easyeda patch-epcb --validate`（经官方 `lceda-pro format validate` 校验 0 错后触发 `.eprj3` 双向热重载）或 `sync-easyeda plan --js-out`（云端工程批写入 `PCB_PrimitiveLine/Arc/Via/Fill`）写回并做 `diff = (0, 0)` 回读核验（兼容嘉立创原生交点自动拆线）。
- **复杂板先关 GND 铺铜逐组布线**：布线与返工阶段先隐藏/暂停 GND 铺铜、保留电源骨架，按信号功能组逐组走通并视觉看图自检；默认 GND 留给用户或按明确授权执行。
- **弃用自动排版/自动布线出交付板**：自动排版/自动布线在多页高密板上容易产生交叉乱线和低并排率；复杂主控板仍坚持分区手工布局与逐束参数化布线。
- **离线格式校验与直读**：可用 `lceda-pro format validate --file <path>` 校验 `.esch2` / `.epcb2` / `.epan2`；也可离线解压 `.epro2` / 直读 `.eprj3` 核查真实焊盘网络与引脚映射。

---

## 三、旧版兼容说明（V4.1.60 及更早无内置 CLI 客户端）

- 若仍需维护 **V4.1.60** 或内置浏览器 Web 版等尚未内置官方 CLI 的旧环境，可选用第三方开源桥接项目 [zhoushoujianwork/easyeda-agent](https://github.com/zhoushoujianwork/easyeda-agent)（含超时与无头导出补丁的 Fork：[LuweiLiao/easyeda-agent](https://github.com/LuweiLiao/easyeda-agent)）。
- 官方内置 CLI 完整参考与实战案例见 [easyeda/easyeda-cli-skill](https://github.com/easyeda/easyeda-cli-skill) 与 [easyeda/using-easyeda-cli-to-design-pcb-with-ai](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai)。
