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

### 1.4 原理图 Source API、云端两阶段落盘铁律与双等待屏障

> **实测致命大坑（JLCEDA Pro V4.1.126 ONLINE 云端工程已复现确认）**：
> 在 **ONLINE 云端工程**中，直接调用 `eda.sch_SourcePrimitiveWire.add()` 与 `eda.sch_SourcePrimitiveAttribute.addNetLabel()` 虽然内层返回 `ok: true`，但在 `eda.sch_Document.save()` 之后**并不会持久化到云端**——一旦新开无头会话或刷新工程冷重载，所有 Source 建出的导线与网络标签会**全部消失**（仅器件与网络标志保留）！

因此原理图写入必须按工程模式严格分流：

- **ONLINE 云端工程（强制两阶段落盘）**：
  1. **Pass 1（Source API 放器件与元数据）**：使用 `sch_SourcePrimitiveComponent.add` 放置器件（可在 `properties` 中一并写入原生复用图块 `Reuse Block` / `Group ID` / `Channel ID`）、用 `sch_SourcePin.setNoConnect` 标未用脚、用 `sch_SourcePrimitiveComponent.updateAttribute` 预定位关键属性；
  2. **画布同步屏障**：打开目标页并轮询等待 `sch_Document.waitForAllDocsConsistent` 且 `sch_PrimitiveComponent.getAll()` 器件数达到预期（确认 Source 变更已同步至当前画布，**绝不在 Pass 2 混调 Source 写接口**）；
  3. **Pass 2（纯画布 API 连线、标符与排版清零）**：用 `eda.sch_PrimitiveWire.create(coords, net)` 画正交导线与网标、用 `eda.sch_PrimitiveComponent.createNetFlag('Ground'|'Power', net, x, y, 0, false)` 放 100% 竖直电源/地符、用 `sch_PrimitiveRectangle/Text` 画无填充红框与批注，随后执行**字体规范化与水平网标防碰撞居中后处理**（`pcbtwin sch-easyeda polish-js`），最后 `await eda.sch_Document.save()`；
  4. **独立冷重载回读验收**：切页或新开无头会话重读全页真实图元 + 跑原生 DRC + 导出网表基线 + 跑 `pcbtwin sch-audit` 确认 `0 issues`。
- **本地 `.eprj3` 文件夹工程**：可使用 `SCH_Source*`（三元组 `{ projectId, schematicName, pageName }` 必须从 `DMT_Schematic.getAllSchematicsInfo()` 读取，禁止猜测），写完同样须校验 `res.ok`、等待 `waitForPersistReady` / `waitForAllDocsConsistent`，并经冷重载确认落盘。
- **PCB 暂用稳定画布 API**：当前版本 `PCB_Source*` / `DMT_Source*` 仍处 Alpha 阶段（且无 `PCB_SourceDocument`），PCB 操作优先用稳定的 `PCB_Primitive*` 接口，或直接走 `pcbtwin sync-easyeda patch-epcb --validate`（本地 `.eprj3`）。
- **严检内层 `res.ok` 与双屏障**：`invoke` 外层 `ok: true` 仅代表 JS 代码跑完，不代表写入成功或已落盘！
  1. 先校验 `res.ok`（失败直接抛错，不继续往下写）；
  2. **读磁盘 / 切会话 / 交接 `.eprj3` 前**：等待 `await eda.sch_SourceDocument.waitForPersistReady({ projectId })`（云端工程返回 `{ notApplicable: true }` 视为通过；遇 `PERSIST_TIMEOUT` 可放大 `timeoutMs` 至最大 `120000` 重试，遇 `PERSIST_FAILED` 按真实失败处理）；
  3. **导出网表 / 跑 DRC / 查飞线 / 截图前**：等待 `await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 })`。
- **云端单画布锁、独立冷重载防自锁与无头未登录静默失败判别**：当用户桌面 GUI 已经打开同一云端工程时，新开 `--headless` 会话会被云端画布锁阻塞（同一机器上的多个嘉立创进程无论在线或半离线均共享同一后台锁）；先跑 `lceda-pro session list`，若已有对应工程的 `origin: user` 会话则直接复用该 `sessionId` 原地操作，且**严禁关闭任何 `origin: user` 用户桌面会话**（更不得抢占用户正在查看的其他工程窗口）。若构建会话由当前脚本自行创建（`build_owned == true`），在启动全新 `--headless` 冷重载验收会话之前**必须先幂等关闭并 `--destroy` 自有构建会话以释放工程锁（防止自锁）**。无头会话调用 `openProject(projectUuid)` 若静默返回 `false`，**先调 `await eda.sys_Environment.getUserInfo()` 检查是否返回空对象 `{}`（客户端未登录账号）**，严禁误判为工程损坏或擅自拉起前台登录弹窗；确认已登录后再预热 `eda.dmt_Team.getAllInvolvedTeamInfo()` / `eda.dmt_Project.getAllProjectsUuid(teamUuid)` 打开工程。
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

### 2.1 后台最大化运行、零抢前台与操作后适合窗口
- **严禁放到前台，纯后台运行 + 窗口最大化**：禁止调用 `activate` 拉起前台窗口或做全局键鼠模拟；纯后台任务优先用 `--headless` 会话；使用桌面 GUI 会话时保持窗口在**后台置底最大化**（`SW_SHOWNOACTIVATE` + `HWND_BOTTOM` + 主屏工作区尺寸，绝不抢占用户焦点或缩成小窗），通过后台 API 与导出物（Gerber / BOM / 网表 / PNG 截图）自行回读核验。
- **板子/原理图文件操作完毕必做“适合窗口”**：每次修改、铺铜或审查结束、保存前后，PCB 必须执行 `await eda.pcb_Document.zoomToBoardOutline()`（兜底 `await eda.dmt_EditorControl.zoomToAllPrimitives()`），原理图必须执行 `await eda.dmt_EditorControl.zoomToAllPrimitives(tabId)`（`pcbtwin sync-easyeda` 与 `sch-easyeda polish-js` 已内置自动执行），确保用户切回时整板/整页完整居中显示。
- **以实测回读为准，不信外层成功提示**：每次关键修改后执行保存、等待对应屏障、再做新回读或导出截图；原生 `DRC` 存在未解决违规即判失败。

### 2.2 原理图风格、排版碰撞与 API 陷阱（必读）

> 原理图整体风格（A4 红框分区、三级文字、100% 真实正交拓扑、100% 竖直净版蓝地与 `RC-1`~`RC-5` 几何规范）完整定义见 **[schematic-style.md](schematic-style.md)**。下面列出嘉立创 EDA Pro 独有的高频技术陷阱与闭环命令：

- **坐标系与单位**：原理图用 raw 单位（10 mil）、**Y 轴向上**、5 raw 网格；PCB 常用 mil。画模块框 `sch_PrimitiveRectangle.create(topLeftX, topLeftY, w, h, 0, 0, '#C83232', 'none', 1, 0)` 时 `topLeftY` 是上边沿（更大 Y 值）、高度向下延伸；矩形背景须显式填 `fillColor: "none"`（`null` 可能带默认填充遮挡器件）。
- **共线自动合并网标右偏（`RC-1`）与折线 90° 竖排网标（`RC-2`）**：
  - `sch_PrimitiveWire.create(pts, net)` 会自动合并共线分段，并把网标**左端**锚在整段中点，导致水平网标集体右偏撞引脚号、撞电阻本体或压住 T 型节点圆点；对 L/Z 折线还会随机挂到竖线段并设为 `rotation: 90`。
  - **根治**：建完每页后必须遍历导线 `Name` 属性，调用 `eda.sch_PrimitiveAttribute.modify(aid, { x, y, rotation: 0 })` 将 100% 网标强制水平居中于无节点、无引脚、无垂直穿线、无红框边界的净空子段（直接用 `pcbtwin sch-easyeda polish-js`）。
- **垂直电容极板压字（`RC-3`）与基础库 `6.75pt` 小字（`RC-5`）**：
  - 垂直放置的电容蓝色极板真实半宽 `9~10 raw`，右侧属性必须 `x ≥ cx + 12 raw`（左侧右端 `≤ cx - 12 raw`），密集电容列距 `≥ 65~75 raw` 或上下错层；
  - 部分基础库器件（如常见 0402 电阻/LED）默认字号仅 `6.75pt` 显小且发灰，后处理须统一将 `< 9pt` 可见属性规范至 `10pt`。
- **`netflag` 禁止调 `sch_PrimitiveComponent.modify()`**：
  - 对电源/地符调用 `sch_PrimitiveComponent.modify` 会直接抛出 `"仅当器件类型为元件时允许使用该函数进行修改"`；移动或修正电源/地符必须先 `sch_PrimitiveComponent.delete(id)` 再 `createNetFlag(..., 0, false)`；
  - 净版蓝地 `GND` 隐藏冗余红字：通过 `sch_PrimitiveAttribute.getAllPrimitiveId(fid)` 找到 `Name` / `Global Net Name` 属性并设 `{ valueVisible: false }`。
- **原生复用图块持久化与跨通道同构校核**：
  - 在 `sch_SourcePrimitiveComponent.add` 的 `properties` 中显式写入 `'Reuse Block'`（通道模块名）、`'Group ID'`（分组编号）、`'Channel ID'`（通道内同构元件编号），可随网表与 `.epro2` 无损传递至 PCB，实现多通道一键复用布局布线；
  - 落盘后必须自动化校验同一 `Group ID` 下各通道的器件总数与 `Channel ID` 集合 `100%` 同构一致（零漏标、零重复、零错配），防止导入 PCB 执行布局传递时出现器件脱组或残缺。
- **红色显示文字 ≠ 电气连接**：严禁只放文本冒充网络标签；必须使用带 `net` 的导线或真实网络标签/网络标志，并经网表导出复核电气连通性。
- **删器件不会自动删其扇出网络标签与导线**：修改或替换原理图器件前，必须先按引脚/坐标邻域清理旧导线与旧网络标签，避免残留孤立网络标签造成隐性短接。
- **同极导通器件防短路**：四脚轻触开关（如 TS-1187A）内部 `1=2`、`3=4` 同极导通，绝不可给同极两脚赋不同网络。
- **多页原理图显式切页、PNG 身份精确绑定与深色主题黑底修复**：
  - **多页 Pass 2 画线与冷重载必须显式 `openDocument(pageUuid)` 切页**：循环处理多页原理图时，每页执行画线、几何统计或冷重载核验前必须调用 `await eda.dmt_EditorControl.openDocument(pageUuid)` 并等待文档就绪，严禁停在同一活动页循环导致跨页串图或超时；
  - 导出原理图 2× PNG 使用 `await eda.sch_ManufactureData.getPngFile('xxx.png', false, 2)`（**无** `getExportImageFile` 方法）；回传 ZIP/多图时必须按**真实页名或唯一 `pageUuid` 精确绑定**，严禁按文件名排序下标盲配 `sheet_names[idx]`；
  - **必须先逐页保存并提取画布几何快照，最后再跑整本 PDF/SVG 导出**：批量调用 `getExportDocumentFile(..., 'PDF', undefined, 'All Schematic')` 可能切换当前活动页上下文，因此逐页 `zoomToAllPrimitives()`、`save()` 与 `sch_Primitive*.getAll()` 几何快照必须在导出 PDF 之前完成；且当客户端处于深色画布主题时，导出的 SVG/PDF 流会注入全画布黑色/深灰背景填充块（如 `0 0 0 rg ... re f` 或 `#gridPattern`），出图后必须校验四角背景像素为纯白 `RGB=(255, 255, 255)`（若为深色则将画布底色矩形替换为纯白 `#ffffff` 重渲染）；
  - 多页大图导出不要与大批量写图塞在同一次 `invoke` 里（易触发 `120s` 超时）；先存盘再独立导出，把 `Uint8Array` 暂存 `globalThis` 按 `3 MB` 分块 `btoa` 回传 Python 解压；大 JS 脚本一律走 `--code-file <tmp.js>`。
- **原理图零碰撞闭环命令（接入 `pcbtwin`）**：
  ```bash
  # 1. 生成原理图几何导出 / 自动排版后处理 / 两阶段建图引擎 JS（配合 lceda-pro invoke --code-file）
  pcbtwin sch-easyeda dump-js   -o dump_sch.js
  pcbtwin sch-easyeda polish-js -o polish_sch.js
  pcbtwin sch-easyeda engine-js -o sch_engine.js

  # 2. 对导出的真实画布几何跑 11 项零容忍碰撞审计，并自动在 2x PNG 上画编号红圈标注图
  pcbtwin sch-audit sch_geom.json -o sch_audit.json --png-dir ./renders/sch --redpen-dir ./renders/audit_redpen
  ```
- **其他 API 细节避坑**：
  1. `otherProperty` 键名用英文（如 `"Supplier Part"`、`"Manufacturer"`），中文键可能触发异常；
  2. `sch_PrimitiveComponent.getAll()` 会返回图框（`componentType === 'sheet'`）与网络标志（`'netflag'`），统计真实器件须过滤 `componentType !== 'sheet'` 且 `designator != null`；
  3. `文本对齐枚举`：文本对齐枚举若上下文未注入，按 `doc api` 查实对应数值后再传（常见 `1=top-left`、`3=bottom-left`）；
  4. **全隐藏网名冷重载自动复活与符号 `Name = ={Manufacturer Part}` 防 BOM 拆行**：多页原理图整理版面时，若把某个具名网络的**全部**网名标签都设为隐藏（`valueVisible: false`），嘉立创编辑器在**独立冷重载打开时会静默自动恢复显示**导致意外压线重字——每个具名网络必须显式指定并保留至少一处净空可见网名，且 `pcbtwin sch-audit` 必须在独立冷重载之后执行才算数；多源或后补符号统一将显示 `Name` 设为 `={Manufacturer Part}`（并将文字移回规范位），可根除同料号器件在导出 BOM 中被拆成多行。

### 2.3 PCB 布局、铺铜与 `pcbtwin` 多层数字孪生闭环
- **复杂多层板（6~8 层 BGA / 高压板）直接接入 `pcbtwin`**：`pcbtwin` 已原生支持嘉立创 `.eprj3` 文件夹、`.epro2` 工程包、`.epcb2`/`.epcb` 与 `lceda-pro invoke` 实时快照——可先用 `pcbtwin parse-easyeda` 建同构 `board.json`（含经实板验证的 `TOP` 与 `BOT` 镜像焊盘变换、真实叠层与板内铣槽），在离线孪生里跑完逐束手画、`padfix → arcify → finalize` 同心原生圆弧、实心 `Region`/`C1` 渐变、逐网高亮审计与绕槽高压检查，再用 `pcbtwin sync-easyeda patch-epcb --validate`（经官方 `lceda-pro format validate` 校验 0 错后触发 `.eprj3` 双向热重载）或 `sync-easyeda plan --js-out`（云端工程批写入 `PCB_PrimitiveLine/Arc/Via/Fill`）写回并做 `diff = (0, 0)` 回读核验（兼容嘉立创原生交点自动拆线）。
- **复杂板先关 GND 铺铜逐组布线**：布线与返工阶段先隐藏/暂停 GND 铺铜、保留电源骨架，按信号功能组逐组走通并视觉看图自检；默认 GND 留给用户或按明确授权执行。
- **弃用自动排版/自动布线出交付板**：自动排版/自动布线在多页高密板上容易产生交叉乱线和低并排率；复杂主控板仍坚持分区手工布局与逐束参数化布线。
- **离线格式校验、孤儿 `PAD_NET` 历史引用与真实合并 Gerber 极性准则**：
  1. 可用 `lceda-pro format validate --file <path>` 校验 `.esch2` / `.epcb2` / `.epan2`；注意历史工程删减器件或缩减连接器引脚数（如 `60P→49P`）后，解包 `.epru` 记录流中常残留指向旧引脚的孤儿 `PAD_NET` 或 `POURED` 引用导致 `format validate` 报存量警告——离线局部候选须对比修改前后问题指纹集合 `diff == 0`，最终放行一律以客户端冷重载重铺铜后的原生 DRC 为准。
  2. **严禁仅用 `.epro2` 未合并 `FILL` 或粗糙 `POURED` 多边形判“同网微缝 / 切孔 / 跨地槽”**：独立 `FILL` 两两求距会把已在另一侧融合为同一连通铜岛的凹角或绕异网过孔的合法避让缺口误报为狭缝（盲目补铜反致短路！），漏计 Gerber `D03` 独立过孔盘会误报功率孔“半切”，仅看 `POURED` 会漏掉内层 `1,000+` 条过孔桥接 `Arc` 铜区误报晶振跨槽；一切铜皮微缝、孔环包络与参考面连续性审计必须基于**真实导出 RS-274X Gerber 按极性顺序布尔合并（`G36/G37 Region + D01 Track/Arc + D03 Flash`）+ Excellon `DRL`**（`AP-42`）。
  3. **清理零铜变重复段与无分支共线覆盖拆分段**：多次迭代或回读后易残留完全重合重复线段及 `deg=2` 无分支/无孔的共线覆盖短段（既虚增统计线长又制造伪 `0°` 锐角报警）；清理前后须校验受影响网络铜面并集对称差 `sym_diff == 0.000000 mm²` 且焊盘连通分量 `1 → 1`。
- **`.epro2` 导出单参数防密码加密铁律（极易踩坑）**：`eda.sys_FileManager.getProjectFile(fileName, password)` 的**第 2 个参数是 ZIP 加密密码，绝不是 `projectUuid`**！若误传 `(projectName, projectUuid)`，导出的 `.epro2` 内部全部条目会被静默加密，导致 `zipfile` 与 `pcbtwin parse-easyeda` 离线回读完全失败；必须**只传 1 个参数 `getProjectFile(projectName)`**，并在导出后用 `zipfile.ZipFile` 校验全部条目 `(zinfo.flag_bits & 0x1) == 0`（`encrypted = 0`）且多板均可被 `pcbtwin` 正常解析。
- **无头 3D STEP 基板默认厚度偏差与纯刚体 Z 平移名义校正**：无头环境中 `overwriteCurrentPhysicalStackingConfiguration` 为只读桩，导出的 `3d.step` 基板实体常按引擎默认厚度输出（例如 6 层 `1.20 mm` 板实测导出 `1.787 mm` 偏厚 `+0.587 mm`、8 层全 2 oz `2.03 mm` 板导出 `1.881 mm` 偏薄 `-0.149 mm`，底面均锁在 `Z = 0.000 mm`）。做多板叠装或散热器/外壳精密干涉校核前，必须用 OpenCascade 从 `Z = 0` 底面提取含外框/沉孔/半孔的精确平面重拉伸至名义制造厚度 $T_{\text{nom}}$，并对顶面器件与顶面丝印施加**纯刚体平移 $\Delta Z = T_{\text{nom}} - T_{\text{raw}}$**（底面器件严格保持 $\Delta Z = 0$，**严禁对器件做 Z 轴缩放**，回读校验器件包络尺寸误差 `< 10^{-9}\text{ mm}$`）。
- **多板共库按板去无源丝印框隔离**：当同一项目多块板共用通用 `0402/0201` 封装库而仅需清除高密控制板丝印框“暴风雪”时，严禁直接修改通用封装；应在项目私有库（`PER_LIB`）中克隆专属器件并绑定无丝印封装（保留原符号、3D STEP 与复用块属性），确保配对板零受影响（`AP-37`）。
- **真·盘中孔全开、预切 `FILL` 安全开窗回填与按板区分盖油**：高密免费盘中孔板上 `≥0.35 mm` 贴片盘与调试圆盘强制居中打孔，`0.40/0.50 mm` 长脚 QFN 可采用焊盘内奇偶径向错位 VIPPO 消除表层外扇废狗腿；若大电流厚铜板采用预切实心 `FILL` 多边形挡住信号盘中孔，可对内层异网 `FILL` 做最小安全圆环开窗并同步回填废弃狗腿孔空洞（`LV-18`）。阻焊策略按每块板定：细密丝印控制板显式设 `topSolderMask=-1000, bottomSolderMask=-1000` 双面盖油护字，大电流厚铜板若指定塞树脂电镀平齐不盖油则保持不盖油；弹簧探针烧录圆盘设 `topPasteExpansion=-1000` 关闭 `GTP` 钢网（`LV-17`、`C-STAMP-05`）。
- **原生 WebGPU 3D 视觉验收门禁与盖油盘中孔黑点渲染假象**：布线/ECO 收尾后、交付终审前，使用 JLCEDA Pro 原生 3D 视图（开启丝印，俯视 + 象限放大 + 斜视）独立验收单面占板宽松度（`≤60%`）、0 丝印裁切、3D 器件贴板姿态与 0 碰撞（`verification.md` 门禁 #3）。注意 WebGPU 3D 着色器即便对已显式双面盖油（`top/bottomSolderMask=-1000`、`GTS/GBS` 独立过孔开窗 `= 0`）的树脂塞孔电镀盖帽 VIPPO 仍会绘制钻孔黑点，高倍特写下看似压丝印笔画——须交叉核对真实 `GTS/GBS` 叠 `GTO/GBO` 交集为 `0` 以区分着色器假象与真开窗破字。

- **铺铜缺口、改线拆段、缩水 STEP 与铜条外框丝印复查**：
  - 孔边出现双圈或偏心缺口时，分别显示全层、顶层、底层的禁铺对象，按中心和作用层与钻孔表对齐。核实用途后再决定是否清理，见 [AP-44](../playbook/anti-patterns.md#ap-44-安装孔已经对齐外层依旧出现偏心缺铜)。
  - 在 `Safe Spacing` 矩阵中按行、列名称找 `Board Outline` 与 `TH Pad`、`Hole` 的交叉项。三角矩阵中两项可能分属不同行，不能沿同一行按下标猜。对照 [C-STAMP-07](../playbook/circuits/邮票孔模块.md#c-stamp-07-邮票半孔与板框的间距例外只用于已确认的孔) 做单孔试验，保存后逐项比较局部与默认矩阵，并核对区域绑定的规则名。
  - **改线自动拆分邻段与图元 ID 漂移**：修改单段电源或信号走线时，嘉立创画布可能自动在交点处拆分相邻共线线段并重新分配线段编号；分步改线必须按实际几何端点重新查询核验，严禁跨步沿用旧图元 ID。
  - **导出缩水占位 3D 模型与底层载流铜片外框压开窗**：部分库器件导出的原始 STEP 会把功率 MOS 退化为不足 `1 mm` 的小方块、或将 `2.0 mm` 厚贴片铜片导出为 `0.51 mm` 薄片，做器件与散热间隙核查前须核对三维包围盒尺寸并用手册最大外形包络替换异常模型（`AP-46`）；标准一键导出 `GBO` 可能把背面载流铜片封装外框印入裸阻焊开窗，交付制板包须采用清零裸窗外框且保留位号的丝印层（核对其他铜层、钻孔与阻焊文件逐字节不变），试印用网格分窗钢网单独分目录存放（`C-DRV-11`）。
- **底层丝印 `mirror=false` 防双镜像反字、过孔 `modify` 取整、零长度虚飞线与 `GTP`/`DRL`/`LAYER_PHYS` 导出核验（V4.1.128 实测）**：
  1. **第 4 层（底层丝印 `GBO`）严禁设 `mirror=true`**：嘉立创第 4 层自带底视镜像，若调 API 传 `mirror=true` 会在顶视透视下“正排显示”（双重镜像），实物翻板后反而变成反字；底层丝印必须统一设 **`mirror=false`**，并对真实导出的 `GBO` 做水平翻转渲染确认正读（`AP-55`）。
  2. **原生移动过孔 mil 取整与写后零长度虚飞线**：调原生移动接口微调公制过孔（如 `0.25/0.45 mm` = `9.8425/17.7165 mil`）时可能被静默取整为 `9.8/17.8 mil`，移孔后须回读核对尺寸并在必要时按精确值恢复；批量写入导线/圆弧/填充后当前活动会话可能暂报长度为零的虚飞线，必须 `save() → --destroy → 全新冷重载会话` 从磁盘复查真实飞线与 DRC。
  3. **`DNP` 钢网开口剥离、双份 `DRL` 过孔去重、混合封装 `SMD=No` 与云端多层 `LAYER_PHYS` 回退分账**：仅设 `Add into BOM = no`（或仅设元件级 `topPasteMask = -3937`）不会自动关闭导出 `GTP` 中的焊盘钢网开口，不印膏的 `DNP`/测试盘必须在真实 `GTP` 中核验相交面积为 `0.00000 mm²`（可用 `pcbtwin gerber-audit --strip-paste-refs ... --strip-paste-out ...` 自动剥离指定位号/测试盘锡膏图元并校验其余文件逐字节未变）；导出钻孔包中 `Drill_PTH_Through.DRL` 与 `Drill_PTH_Through_Via.DRL` 会重复列出全部过孔（且含 `G85` 金属化长槽），`pcbtwin gerber-audit` 已内置自动去重与槽形胶囊建模；带表贴脚与镀槽壳脚的混合 Type-C 座在坐标表中常为 `SMD=No`，下单须显式注明必贴；`V4.1.128` 中 `IPCB_PhysicalStackingConfiguration` 写入接口返回 `false`（预览接口），即使在内存补齐 4/6 层 `LAYER_PHYS` 记录，在线 `save()` 并冷重载后六个工作铜层与规则仍在、但 `LAYER_PHYS` 会静默回退为默认 2 层物理表（导出 STEP 板体回到 `1.694–1.787 mm`，已由 `pcbtwin stackup-audit` `STACKUP_MISSING_ACTIVE_COPPER_LAYERS` 捕获），须将云端工作包与补齐介质物理表的离线叠层校验包分账保存，并在发板下单时按真实多层光绘手选目标板厂阻抗叠层编号（`AP-55`、`AP-56`）。
  4. **商城零售库存与贴片厂装配库库存分账核查**：元件在零售商城页面显示库存为 `0` 时，可能仍在贴片厂 SMT 装配库（或反之）保有正库存，阶段 4 备料核查须将零售采购库存与 SMT 装配库库存分开记录，并对立创系统库厂家字段为空的保护/专用器件按随附官方规格书补齐精确品牌与来料极性首件核对项。
  5. 并列多个窗口时，先核实工程标识及当前 PCB 文档标识。保存后区分原画布回读、重新导出和独立会话重开（全程仅允许关闭本轮自建受控无头会话，严禁全局强杀进程误伤并行会话）。保留用户窗口，按约定恢复整板视图。
  6. **桌面窗口最小化/遮挡节流、刚开板导 STEP 丢实体与无头打开本地包触发 `HALF_OFFLINE` 避坑**：
     - **窗口最小化或被完全遮挡会触发后台渲染节流**：桌面会话若处于最小化或完全被其他窗口盖住状态，`openDocument`、`getRatlines` 与重铺铜可能卡慢 `1–3 min` 甚至触发 CLI `invoke` 超时——**超时后脚本往往仍在后台执行，严禁盲目重发写操作**（必先只读回读现场状态，耗时写操作改用“异步启动 + 轮询 `globalThis` 状态变量”，并保持窗口后台最大化不抢焦点）。
     - **刚打开 PCB 立即导 STEP 易漏异步加载模型**：`openDocument` 后若立即调用 STEP 导出，尚未异步加载完的连接器等 3D 子模型会被静默漏掉（文件体积偏小且缺实体）；导出 STEP 后必须核对三维实体总数与板上实装有模型器件数一致。
     - **`open --path <本地工程> --headless` 触发后台 `HALF_OFFLINE` 半离线与 `.epru` 图页名持久化**：无头打开过本地工程包后，CLI `mode query` 及后续新建后台无头会话会变成 `HALF_OFFLINE`、调用 `openProject(<云端UUID>)` 恒返 `false`，而此时用户前台窗口内 `isOnlineMode()` 仍为 `true`（切勿误判为用户未切在线！命令行无法直接切回 `ONLINE`）——应先跑完全部本地流程，再请用户完全退出并重开客户端（不打开该工程）后执行云端更新脚本，且云端导入后须新开会话才能读出完整网表；若重打包后原理图页名因改名 API 无效而退回 `P1_2` 类自动编号，可在 `.epro2` 内直接同步更新 `.epru` 对应 `SCH_PAGE` 的 `META.title` 与 `@Page Name` 属性并通过 `zipfile.testzip()` 校验（`AP-58`）。
  7. **“网络-网络”间距规则矩阵、位号丝印唯一最近归属与个人工程零长度空记录（V4.1.140 实测）**：
     - **单网设更小间距无效，必须写“网络-网络（Net-by-Net）”规则且清查串联二级电源/射频子网**：在嘉立创 DRC 中仅给 `GND` 单网指定比全局默认（如 `0.152 mm` / 铺铜 `0.254 mm`）更小的间距（如 `0.127 mm` 走线/过孔或 `0.150 mm` 铺铜）**完全不生效**（DRC 取两对象各自规则的较大值）；必须通过**设计规则 → 安全间距 → 网络-网络**（`getNetByNetRules` / `overwriteNetByNetRules`）将 `GND` 与其余目标网络类及未分类单网逐对挂接，**对内层既有电源铺铜所在网络类、全部经二极管/磁珠/片内稳压引出的二级直流供电支路（含后备纽扣电池网）以及经 `0 Ω`/隔直电容串联的射频天线子网将 `copperRuleName` 置为 `null`（回退默认 `0.254 mm` 宽退地）**，防止漏网支路被按 `0.150 mm` 信号规则紧贴灌地或内层电源铜重铺膨胀变形（后续每新增一个网络都须在网络-网络表补一行，无网络的 `NC` 焊盘仍按全局默认间距计算）；铺地后对反焊盘夹出的 `< 0.09 mm` 细铜桥或无法打孔缝合的单端接地长铜条，可用 `eda.pcb_PrimitiveRegion.create(layer, poly, [7])`（规则类型 `[7]` 局部禁止铺铜小区）精准掐断细丝而不破坏相邻走线，或在精确不侵占主散热反焊盘隔离槽的前提下补最小同网 `SOLID FILL` 铜块且**不调用全板 `rebuildAllCopperRegions()`**（防重切远端圆弧，并在改动框外验证全层 Gerber 对称差为 `0.000000 mm²`，`RT-48`）；同时在 `V4.1.140` 客户端上复核 `overwriteCurrentPhysicalStackingConfiguration` 仍为返回 `false` 的只读桩，但在 **`--mode offline` 离线工程中向 `.epro2` / `.epru` 直接注入介质 `SUBSTRATE` `LAYER`（`362..365`）与完整 `LAYER_PHYS` 并重导入 `.eprj3` 后，独立无头冷重载 `pcb_Layer.getStackup()` 与原生 3D STEP 导出均能按真实物理板厚原生生效**（注意原生导出基板 STEP 的 XY 外包络存在四周各内缩 `0.5 mil / 0.0127 mm` 的半 mil 量化特征，仅同步回 `ONLINE` 云端 `save()` 时 `LAYER_PHYS` 才可能回退为 2 层表），发板下单仍须人工锁定板厂阻抗叠层编号与钢网内盘中散热孔的**树脂塞孔加盖铜（VIPPO）**工艺。
     - **高密双面板位号丝印“唯一最近归属”离线审计（`pcbtwin silk-audit`）、简洁位号/接口图例对位与局部改网零重铺/基线 DRC 对照**：除射频屏蔽密区阻容统一隐藏位号并另出带全位号装配图 PDF 外，全板所有可见位号（顶/底分算）必须同时满足**距自身器件包络 `≤ 1.0 mm` 且自身器件为同面严格最近器件（`nearest == self`）**、位号字符精简（推荐 `≤ 8–12` 字符，禁把长语义写进位号造成 `> 8 mm` 宽丝印在走廊无解）、多脚连接器功能脚序丝印图例横向对准自身焊盘排中心（边距 `≤ 2.5 mm`，防横偏 `9+ mm` 误导插线）、零压焊盘且底层 `mirror=false`，可直接对 `.epro2` 或 `board.json` 运行 `pcbtwin silk-audit` 一次性核验（含 `SILK_DESIGNATOR_TOO_LONG` 与 `SILK_PIN_LEGEND_OFFSET`）；在冻结铺地与钻孔的板上做局部上拉改下拉 ECO 时，优先就近借相邻器件已有 `GND` 焊盘短连并原位保留死端旧电源孔（保 `.DRL` 与非改动层 `0.000000 mm²` 对称差，`RT-49`），跑 `pcb_Drc.check` 必置于 `waitForAllDocsConsistent()` 屏障之后并对可疑 `Import Changes` 做只读基线隔离副本 A/B 对照；**调用 `eda.pcb_PrimitiveComponent.modify(comp, {x, y})` 无头微移已连线器件时，API 仅平移器件焊盘而不会橡皮筋拉伸既有走线端点，必须同步删除并重画受影响的引出线段且冷重载核验 `100%` 引脚连通**；在已布通高密板上修正差分长短腿偏斜时，优先保持既有过孔与铜层不变、仅在较短单腿紧邻走廊插入正交长号折返段（零新增过孔，`RT-52`）；任何非地走线或阻容微调后，此前导出的建议地孔坐标表必须立即作废并基于冷重载快照重跑全层净距复测，且叠合 `board.json` 与 Gerber 前必确认两者出自同一次保存快照并剥净顶/底双面 `*_DNP` 后缀可选件的 `GTP`/`GBP` 锡膏；个人空间历史工程源文件偶留画布读不到的零长度空线段记录（不进 Gerber，导入全新团队空间工程后自动清零，`AP-59` / `AP-60` / `AP-62` / `AP-63`）。

### 2.4 ODB++ 导出与工业级 EM / PDN / 热仿真对接避坑
- 调用 `eda.pcb_ManufactureData.getOpenDatabaseDoublePlusFile()` 可直接导出标准 `.tgz` 格式 **ODB++** 制造数据库，对接 MATLAB RF PCB Toolbox、ANSYS SIwave / EDB 与 Icepak 等工业多物理场求解器。
- **导入仿真前必须完成三项实证核修（否则 IR-Drop 与电热结果严重失真）**：
  1. **覆写默认 `1 oz` 叠层铜厚**：嘉立创 ODB++ 导出会将所有铜层默认标记为 `1 oz`（`35 µm`），导入 EDB/MATLAB 后必须按实际板厂叠层手工覆写每层精确铜厚（例如全 `2 oz` 功率栈层）、介质厚度与介电常数。
  2. **核补无网名 `FILL` 铜区**：实心 `FILL` 填充铜区在 ODB++ 转换至 EDB 时可能丢失网络名（导入为未分配网络 `""`），必须在跑直流压降或电热耦合前对照孪生/Gerber 逐块核对并重绑真实网络。
  3. **修正过孔孔壁镀铜占比**：默认 `100%` 实心过孔假设会严重低估大电流换层孔的直流电阻与焦耳热，必须按真实工艺孔壁镀铜厚度与钻孔直径折算有效导电截面积比例（例如 `25.4 µm` 孔壁镀铜、`0.30 mm` 钻孔对应有效金属截面积约 `17%`），再开展 PDN IR-Drop 与双向电热 CFD 仿真。

---

## 三、旧版兼容说明（V4.1.60 及更早无内置 CLI 客户端）

- 若仍需维护 **V4.1.60** 或内置浏览器 Web 版等尚未内置官方 CLI 的旧环境，可选用第三方开源桥接项目 [zhoushoujianwork/easyeda-agent](https://github.com/zhoushoujianwork/easyeda-agent)。
- 官方内置 CLI 完整参考与实战案例见 [easyeda/easyeda-cli-skill](https://github.com/easyeda/easyeda-cli-skill) 与 [easyeda/using-easyeda-cli-to-design-pcb-with-ai](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai)。
