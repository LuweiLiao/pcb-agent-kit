# KiCad 布局布线落地指南（`kicad-pcb` MCP 阶段门与警告账本）

> 本文件整合原 `kicad-pcb` 技能及 KiCad 10.99 源码定制实践。工程判断完全沿用 [SKILL.md](../SKILL.md) 与 [走线规范](routing.md#走线规范硬性来自用户多次返工)，本页规定在 KiCad 下用哪些工具、按什么顺序以及工具如何硬执法。两边冲突时，KiCad 下以本页为准（见“地孔”一节）。

---

## 一、为什么在 KiCad 下要用工具当执法者

2026-11-13 `板M` 盲测教训：规矩只写在文档里时，子代理容易各顾各区、占掉他人通道、让隔离线跨上逻辑地、看出“先到脚后到电容”只写报告不回头改。因此 `kicad-pcb` MCP 把约束写进了服务代码：
- 每次写操作（`route` / `add_vias` / `add_zone` / `delete_items`）完成后，服务自动清理 `<10 µm` 碎线、对齐微米级线头、跑检查，并把新问题记入**警告账本**；警告未清零或未获用户批准 `waive`，阶段门物理上过不去。
- 阶段、意图、规划、警告与日志持久化在板子目录 `.kicad_agent/`，换会话或换子代理都从 `status()` 无缝接续，不依赖对话记忆。

---

## 二、开工与双模调用

0. **工具调用方式**：有 `mcp__kicad-pcb__*` 工具直接调用；子代理或未加载 MCP 时用同内核命令行 `kcli.py`（效果与状态完全一致）：
   `<python> <kicad_mcp>/kcli.py --pcb <板子> --socket <套接字> <工具名> '<JSON参数>'`（复杂参数写 json 文件用 `@文件路径`，`--list` 查全量工具）。
1. `open_project(pcb, socket)`：`gui` 连接用户开启 IPC API 的 KiCad，`headless` 起无界面服务。
2. `status()`：查看当前阶段、允许的写操作、出口自查、未处理警告与最近日志。**每次开工或不确定下一步时先调它。**
3. 接手器件已摆好的板子时，阶段 2/5/6 不能擅自跳过，须问用户后按用户原话调 `stage_inherit(stage, 理由, 用户原话)`。
4. **核心芯片手册前置**：电源、充电、开关稳压、高速接口、射频等关键芯片的数据手册必须先放入工程 `docs/`，读完 Layout Guidelines 与引脚定义再摆件布线（教训：`板T` 未带 `BQ25887` 手册导致 `PMID` 与自举电容摆远被退回）。

---

## 三、阶段门与工具映射表

| 阶段 | 核心工作 | 工具 | 过门要求 |
|---|---|---|---|
| 2 叠层与规则 | 叠层、阻抗、线宽线距孔、层用途与主走方向 | `rules_set`、`intent_set("stackup"/"layers"/"impedance")` | 叠层有板厂依据；阻抗网有反算线宽 |
| — 设计意图 | 电源（电压/电流/主干层）、地与隔离域、差分对、总线、射频、去耦配对、模块 | `intent_draft` → 逐节核对 → `intent_set` | 用户确认整份意图（`intent_set("confirmed", …, 用户原话)`） |
| 5 分区与通道 | 跨模块总线与长线用层与通道、电源主干层与走向、大芯片扇出方向 | `plan_draft`（出图）→ 改 → `plan_set(channels)` | 通道图交用户确认 |
| 6 布局 | 按模块摆件（已定板子沿用） | `place`、`place_check` | 每模块一次；`place_check` 板外 0、重叠越界为 0 或说明 |
| 7 布线 | 按模块逐网布、跨区总线按通道布、大芯片扇出、电源主干 | `fanout`、`route`、`find_path`（仅出候选，≤30×30 mm，2 分钟超时）、`add_vias`、`power_trunk`、`delete_items` | 本阶段警告清零或获批 |
| 8 覆铜与回流 | 连接器/隔离侧/大电流铜皮、地孔批打、关键信号参考平面核查 | `add_zone`、`zone_settings`、`gnd_stitch`、`ref_plane`、`todo` | 浮铜、孤岛为 0 或逐处说明 |
| 9 验证与制造 | 整板 DRC、逐网追踪、对照意图与基线网表、出制造文件 | `check`、`todo`、`warnings`、`evaluate`、`ref_plane`、`fab.sh` | 发板门，用户确认 |

过门流程：`gate_check` 填实测值 → `gate_submit(stage, 总结)` → 交材料和 `view` 图给用户 → **拿到用户同意原话后再调 `gate_confirm(stage, 用户原话)`**。无用户原话严禁调 `gate_confirm`、严禁 `waive` 成已批准、严禁 `stage_inherit`。

---

## 四、布局与布线操作细则

### 4.1 布局（第 6 阶段）
- 先锁定机械固定件（接插件、开关、安装孔，`place` 不会自动禁移，自己别动）。
- 按第 5 阶段分区逐模块摆放：先锚定 IC/功率管/电感，再去耦电容（同面 1~2 mm 内）与反馈/采样电阻，压缩大电流回路面积；总线两头脚序对齐、阻容排成同向行列。
- 先用 `place(moves, commit=False)` 试摆，看铜冲突、重叠越界与飞线总长变化；落位后看 `view(ratsnest=True)`，每模块跑 `place_check`。注：`place` 目前仅支持正面摆件。

### 4.2 布线（第 7 阶段）
- **顺序按约束紧度**：大芯片扇出与跨区总线 → 差分对/时钟/射频 → 电源分支与接入孔 → 低速小网。
- **防相邻信号层宽边叠走**：相邻信号层主方向正交，或同向时横向错开半线距以上（`check` 的 `stacked` 警告专门查此项）。
- **差分对**：先用 `impedance(layer, zdiff, gap)` 按真实板厂叠层反算线宽；再用 `route(..., diff_pair=True, mode="walk")` 布线，查 `impedance`（偏差 ≤10%）与 `skew`。注意 KiCad 仅自动识别 `+/-`、`_P/_N`、`P/N` 后缀；`USB-DP/DM` 等需用 `mark` 模式按中线偏移精确各画一根。
- **电源载流与主干**：在意图写清 `current_a`（主干）与 `branch_a`（单负载），按 IPC-2152 查 `current` 警告，用 `set_width(ids, 宽度, why)` 加宽（先 `commit=False` 试）。分支换层双孔并排（心距 0.8~0.95 mm），打完用 `pair_fix` 补齐两层短线防 `via_dangling`；各区孔位打齐后用 `power_trunk(net)` 在主干层连成树；先到去耦再到脚（`decap_order` 警告）；连接器双排电源/大电流直接 `add_zone` 画整块铜皮。
- **扇出与回改**：大芯片成排换层用 `fanout(ref, nets, to_layer, one_column=True)` 先试再落；挡路信号线可拆重布（**先 `route(commit=False)` 试通新线再 `delete_items` 删旧线，不要合在一条命令里**；新旧线重叠先删旧再落新；保孔用 `keep_orphan_vias=True` 并立即接线）。
- **隔离域**：隔离侧线铜严禁越出本域铺铜（`isolation` 警告），铺铜够不到先 `add_zone` 补本域铜。
- **盘中孔**：看 `intent_get("process").via_in_pad`，`null` 时不擅用，需用先问用户。

### 4.3 地孔与回流（第 8 阶段，KiCad 专属覆写）
在 KiCad 路线下，本节**代替**首页的“GND 由用户完成”：
- 第 7 阶段不拉 GND 线，仅在铺铜被信号切出孤岛致某个 GND 焊盘断开（`todo` 出现 GND 或 `Zone -- Zone`）时就近补 1 个地孔并简记。
- 第 8 阶段用 `gnd_stitch(box)` 先 `commit=False` 预览数量再落孔（自动在 IC 地脚/去耦地 1 mm、信号换层孔 1 mm、铺铜 2.5 mm 网格自动避障补齐地孔）；第 7 阶段收尾或后续改线后须重跑 `gnd_stitch` 与 `todo` 至 GND 0 未连接。
- 用 `ref_plane` 检查关键信号下方参考面裂口（单处 >2 mm 多为一列孔反焊盘连成缝，调整铺铜间距或错开孔列）；热焊盘辐条不足（`starved_thermal`）用 `thermal_fix` 补辐条；两电源主干之间的狭缝地铜须至少一端连通大片地防成孤岛被删。

### 4.4 第 9 阶段收尾与多子代理串行规则
- 用 `sh tools/fab.sh <板子> <输出目录>` 一键产出 Gerber、钻孔、坐标、BOM、IPC-356、叠层、各层图与 DRC，并跑 `kicad_mcp/ana/netlist_diff.py` 逐焊盘核对基线网表。
- **按模块派子代理**：第 2、5 阶段必须由主代理过门后再派；1 个子代理包干 1 个完整模块，且**同一时刻只允许 1 个子代理写板**（共享同一 KiCad Socket）；交回后主代理必用 `warnings()` 与 `view` 亲自复核。

---

## 五、KiCad 定制源码与常见避坑备忘
- **AD 导入 KiCad 差异**：AD 负片内电层导入后可能丢失，需在 KiCad 显式补正片 GND `Zone`；AD 导出孪生再导入时注意核查 UDFN 自定义铜皮焊盘（`GetPadShapeAsPolygon` 可保真）与底面件镜像旋转角。
- **双孔换层防删线**：PNS 引擎若开启 `remove_redundant_tracks` 会在双孔换层闭环时悄悄删掉前一层走线（定制版 `api_handler_pcb_route.cpp` 已在 API 入口关闭该行为）。
- **防偷偷改网为 GND**：落孔压入未让位的 GND 铺铜或删线留孤孔时，KiCad 可能把过孔网名偷偷改成 `GND`——写后必回读网名与局部 DRC，删线同步清理无连接孤孔。
- **无头 PNS 单例坑**：源码扩展严禁直接复用 GUI 全局 `PNS::ROUTER` 单例（析构会置空界面指针），应通过 `PNS_KICAD_IFACE_BASE` 隔离运行。
- **Windows 编译缓存**：vcpkg 依赖 ABI 对 PowerShell 版本敏感，固定便携版 `pwsh` 路径可避免系统商店升级导致 158 个依赖包缓存全部失效。
