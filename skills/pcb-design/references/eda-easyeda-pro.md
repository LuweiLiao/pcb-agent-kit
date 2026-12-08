# 嘉立创 EDA 专业版（EasyEDA Pro）操作指南与避坑

> 本文件整合原 `easyeda-agent`（v1.15.0）与 `easyeda-schematic-net-fanout`（v1.2.0）技能精华，完整子参考与标准拓扑模块见上游 [zhoushoujianwork/easyeda-agent](https://github.com/zhoushoujianwork/easyeda-agent)。通用硬件工程原则沿用 [SKILL.md](../SKILL.md)；复杂高密多层主控板优先走 Altium + `pcbtwin`，嘉立创 Pro 主要用于既有工程维护与中小规模快速打样板。

---

## 一、标准工作循环（`easyeda-agent` CLI / MCP / daemon）

1. **明确约束**：核实供电、接口、机械与装配条件，已有授权内自主取舍，仅澄清影响目标的缺失项。
2. **现场健康检查**：读写前跑 `easyeda health` 确认用户已打开的内置浏览器 Web EDA（要求连接器 V4）、工程和文档；连接异常按 `easyeda-agent` 环境配置处理，不擅自切桌面版。
3. **保留快照与身份核验**：核实真实库身份、完整引脚、网络、NC、几何与规则；未知或 `netAmbiguous:true` 绝不当空或 NC。
4. **源副本设计**：在源副本中明确连接、核心外围归属、单位与约束；复用参数结构时须满足 `easyeda-agent` 原理图数据契约。
5. **Typed 接口串行写入**：以当前 `--help` / `easyeda actions` 核对接口，支持 dry-run 先检查；仅通过 Cobra 子命令、typed action 或 `easyeda apply` 写入，同一窗口严格串行。
6. **回读对账**：回读身份、逐脚连接与真实几何；部分成功、超时或 stale ID 时先回读再修源重算。
7. **强制持久化铁律**：稳定检查点显式保存，最终执行 **`save → doc reload → fresh readback/render`**；**必须返回布尔 `saved:true`**，`saved:false`/缺失/其他类型均为失败，外层 `ok:true` 与 autosave 不替代保存证据。
8. **如实分级交付**：状态按 `source-only` / `offline-verified` / `live-verified` 分级报告，原生 `pcb drc` 的 `passed:false` 即为失败。

---

## 二、执行边界与实战避坑清单

### 2.1 后台无干扰与大工程超时坑
- **严禁抢前台 / 严禁 JS 注入**：禁止 GUI 键鼠自动化编辑或用 `debug.exec_js` 绕过缺失接口；嘉立创标签页在后台（`pageVisibility: hidden`）时 MCP/CLI 照常工作，禁止要求用户切前台或恢复最小化（`doc switch` 仅切编辑器内部文档）。
- **`DISPATCH_FAILED` 超时不重发**：大工程写入超时后宿主可能数分钟后才落地，**绝不盲目重发**，改用轮询回读确认；超时配置建议保持 `tool_timeout_sec ≥ 600s`（如 `easyeda-agent-timeouts` 包装层）。
- **后台截图受拒兜底**：隐藏标签页拒绝 `pcb snapshot` 时，改用 `pcb dump --include-copper` + `pcb.poured.list` 离线渲染真实焊盘与圆弧铜皮（严禁用 bbox 冒充本体，并明标“回读渲染”），或直接导出真实 Gerber 铜图对比；切忌一次性连抓上百网数百张截图拖垮流程。
- **大体积 STEP 与 Gerber 导出**：导出数十 MB 整板 3D STEP 需确保桥接 WebSocket 帧上限足够（Fork `v1.15.1-gerber.3` 已扩展至 `192 MiB` 并补齐无头 `export-gerber` 与铜皮改网动作）。

### 2.2 原理图与网络陷阱
- **坐标系与单位**：原理图用 raw 单位（10 mil）、**Y 轴向上**、5 raw 网格；PCB 命令通常用 mil。画模块框 `sch_PrimitiveRectangle.create(topLeftX, topLeftY, w, h)` 时 `topLeftY` 是上边沿（更大 Y 值）、高度向下延伸，算错会上下镜像；矩形背景需显式填 `fillColor: "none"`（`null` 可能带默认填充遮挡器件）。
- **红色显示网络名 ≠ 电气连接**：部分版本 `net_label` 创建接口存在缺陷，仅留红色显示文字会导致导线电气悬空；必须明确核验真实 `netport`/`net_label` 电气连通及 `peripheral-not-direct` 严格门禁（外围器件须按规范直连）。
- **弃用自动排版重画复杂板**：`lib-layout/compose` 自动排版对复杂多页主控板布局松散且易触发 `pagePrimitives.pins`（10 vs 11）类守卫报错，复杂工程切回手工分区规划或 Altium。
- **Bridge 原理图扇出关键避坑**（来自 `easyeda-enhanced-schematic-skill`）：
  1. `otherProperty` 键名必须用英文（如 `"Supplier Part"`、`"Manufacturer"`），中文键会抛异常；
  2. `ESCH_PrimitiveTextAlignMode` 枚举在 Bridge 上下文中未注入，须直接传数值（`1`=LEFT_TOP、`2`=LEFT_MIDDLE、`4`=CENTER_TOP、`5`=CENTER、`6`=CENTER_BOTTOM、`8`=RIGHT_MIDDLE）；
  3. `sch_PrimitiveComponent.getAll()` 会把网络标签/端口也作为 `designator === null` 的对象返回，统计真实器件须过滤 `getState_Designator() != null`；
  4. 导线对象读取坐标用 `.line`（`[x1,y1,x2,y2]`），不存在 `getState_Coordinates()`；
  5. **删器件不会自动删其扇出的网络标签与导线**，修改原理图前必须按坐标邻域先定位删除旧标签和旧导线，否则残留孤立网络标签；
  6. 四脚轻触开关（如 TS-1187A）内部 `1=2`、`3=4` 同极导通，绝不可给同极两脚赋不同网络；
  7. Windows 下大 JSON Payload 写入 `tempfile.gettempdir()` 后用 `curl -d @file` 发送，禁止内联 bash 转义或硬编码 `/tmp/`。

### 2.3 PCB 布局、铺铜与离线解析
- **两轮自检进布线**：PCB 布局按布局规范过连续两轮自检（第二轮含保存重载新回读）并获用户确认后再进整板布线；确认前仅允许规则内局部电源连接。
- **先关 GND 铺铜逐组布线**：复杂板修改阶段可先关闭 GND 铺铜、保留电源铜，按信号组逐组挪件布线，避免铺铜干扰视图与重灌耗时。
- **离线直读 `.epro2` 工程包**：无需启动嘉立创即可解压 `.epro2` JSON 核查 `PAD_NET` 真实硬件引脚连接（例如核实硬件 LED 接在 `ADBUS` 而非 `CBUS` 避免无效改 EEPROM）。

---

## 三、上游参考与标准模块

完整的 EasyEDA Pro CLI 子文档、数据契约与标准拓扑模块库（`library/modules/*.topology.json`）请直接参阅上游 MIT 仓库 [zhoushoujianwork/easyeda-agent](https://github.com/zhoushoujianwork/easyeda-agent)，命令参数以运行时 `easyeda --help` 与 `easyeda actions` 为准。
