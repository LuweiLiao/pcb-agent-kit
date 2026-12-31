# 数字孪生协同布线（`pcbtwin` 网页交互 & 逐束参数化手画管线）

> 本文件整合原 `pcb-twin-route` 技能（含看图清单）与 `full1 / full2` 逐束参数化手画、派生圆弧、增量同步及独立红笔视觉 QA 闭环流程。适用于经逐焊盘核验一致的离线数字孪生工作台。

---

## 一、核心原则：为什么必须用数字孪生解耦 EDA

1. **毫秒级几何裁判与无损回滚**：离线 Python 孪生将复杂的英制偏移 mil 统一归一化为**板中心原点、mm 单位、Y 轴向上**的笛卡尔坐标系；Shapely `STRtree` 在 1~2 秒内完成全板欧氏间距、拓扑单岛、领域安规（如 1000 V `hvchk2`）与 3D 真实本体（`bodycheck`）核验，所有方案均为纯 JSON，随时秒级 diff 与回退。
2. **彻底禁绝程序化/算法自动布线出交付铜皮**：孪生内的每一根走线都必须由 **AI 看图后逐束、逐根显式手定层号、走廊通道与折点 `(x, y)` 坐标**（用 `pt.py tr` 或短坐标清单记录手定折点仅为了精度与可回滚，绝不是写寻路算法替 AI 决定路径），严禁调用 A\* / PathFinder / Freerouting / `route_job` / `eda_agent.layout.route` 或任何自写迷宫/启发式自动布线程序产出成品铜皮；脚本只负责只读硬质检和不改路径的 `padfix → arcify → finalize` / 实心铜收尾。
3. **EDA 只守起止两头**：前期从 `.PcbDoc` 离线二进制解析建底座（补全 IPC-2581 丢失的 `Regions6` 自定义焊盘、椭圆通孔跨全层障碍与 `ISBOARDCUTOUT` 板切口）并从实板读真规则；中间 95% 的设计、审图、返工全部在孪生与网页完成；用户拍板后才按增量双向同步（冻结保留用户手改）写回实板。

---

## 二、模式 A：网页交互选线搭档（原 `/pcb-twin-route` 流程）

当用户说“开孪生布线”“挂着等我选线”“网页布线”或运行 `/pcb-twin-route` 时，按本节执行：

### 2.1 三条首要纪律
1. **网页 = 传话筒**：网页上的每条消息都是用户本人在对你说话。立刻简短回复（`pt.py say`），先回答对方的问题。
2. **让布什么就布什么，要快**：一组 2~4 根线，从收到到交方案控制在 5 分钟内。没让做的不做：不擅自铺铜、不写长报告、不把改动请求擅自改成“只检查不改”。拿不准先 `say` 问一句。
3. **工具齐备时不修工具**：工具真坏了先 `say` 告知“工具出问题，正在修”，再修。

### 2.2 铁律
- **用户没在网页点“接受”，绝不写 AD**；写之前确认没有别的会话在写这块板。
- 线逐段设计，不用寻路/自动布线；不主动跑 DRC；不碰 GND 线和地孔（除非用户明确交给你）；只动请求里的网。
- 方案说明只写看过、量过的事实，没核实的不写。

### 2.3 启动与 `pt.py` 工具速查
```bash
# 在项目孪生目录下启动（已在跑则复用并打印端口）
python -I tools/twin_ctl.py start <board_dir>
```
用 `ego-browser` 打开打印网址（因含 SSE 长连接，`goto` 等 load 会超时，采用不等 load 的打开方式再等 `window.twin.ready === true`），保留该标签页供 `pt.py shot` 复用截图；随后执行 `python tools/pt.py say "已连上，等你选线"` 进入循环。

| 命令 | 用途 |
|---|---|
| `pt.py wait` | 等网页消息（超时设 600000 ms）。退出码 `0` 有消息，`2` 超时（立刻再等不汇报），`3` 已有人在等（停） |
| `pt.py lock status / run / acquire / renew / release` | **全板多 Agent 排队写锁**（同一板目录全部方案共用一把 FIFO 写锁，网页实时显示持锁人与排队数；推荐 `pcbtwin pt lock run worker-A --wait 120 --ttl 60 -- <cmd>` 取锁后再读最新方案、写入并自动续期/释放，整份替换强制校验 `ETag` + `If-Match` 防旧快照覆盖） |
| `pt.py say "…"` | 在网页对话里回话 |
| `pt.py look NET..` | 查该组网的焊盘（层/坐标/尺寸）、AD 现有线孔、周围 2 mm 邻网/器件与分类依据 |
| `pt.py new SC NET..` | 从 `work` 复制方案 `SC`，并把这些网标为“重画”（不再计 AD 原线） |
| `pt.py tr SC NET LAYER W x,y x,y ..` | 画折线（端点 ≤0.05 mm 自动吸附焊盘/孔中心） |
| `pt.py via SC NET x,y` | 打孔（落同网焊盘中心 = 盘中孔；板目录下放 `twin.json` 设 `{"via_d": 0.40, "via_h": 0.30}` 可按板覆盖默认孔径） |
| `pt.py region SC NET LAYER x,y x,y x,y ..` | 画实心铜皮多边形（多脚并联/双孔换层包覆） |
| `pt.py adobj NET..` | 列出原板既有线/弧/孔/铜区及其下标（`t# / a# / v# / r#`），供局部返工甄别保留或拆除 |
| `pt.py drop SC t12 a3 v40 r7 .. [--undo]` | 按对象索引在方案中只拆指定原板旧铜（`drop_ad`），**多点电源网局部返工必用（严禁放进 `replace_nets` 误拆全板电源）** |
| `pt.py rm SC ID..` / `rm SC --net NET` | 删除方案新增的指定对象或整网 |
| `pt.py ls SC [NET..]` | 列出方案里的线和孔 |
| `pt.py meas SC NET..` | 量线长、孔数、层、转角、问题转角、偏心线头、连通与组内长度差 |
| `pt.py shot SC NET.. [--layer L]` | 截全组图 + 每个焊盘放大图（~6 s），打印路径并用 Read 看图 |
| `pt.py prop SC "名字" "说明" [--shot 图]` | 交方案（附全图与指标） |
| `pt.py done` | 不交方案时结束本单 |

### 2.4 一单四步 + 评审处理
1. **确认要求**：`look` 看清现状（未写要求则默认“按规矩重画这组线”），`say` 一两句说明怎么画。
2. **画**：`new` 建方案 `<请求id>-A`，`tr`/`via` 逐段手画（仅在确需对比时给两套方案）。
3. **看**：跑 `meas` + `shot`，用 Read 逐张看全图与焊盘放大图，对照下方 **2.5 看图清单** 逐条过；不过就改到挑不出毛病。
4. **交**：`prop` 写 2~4 句说明（怎么走的、为什么、关键数字）并附全图。
- **收到退回**：按意见改原方案或新开 `-B`，重新看图再交，不原样重交。
- **收到接受**：将方案合入 `work`（重画网先 `rm --net` 再逐条 `tr`/`via`），再按第四节写回 AD（若用户声明“只在孪生试、不写 AD”则只合入 `work`）；意见与按钮矛盾时按意见办并 `say` 确认。

### 2.5 各类线的看图清单（原 `checklists.md`，逐条写“过 / 不过（哪里）”）
- **所有线都要过**：
  - 线头落在焊盘或孔中心；从焊盘边沿长轴垂直引出，不切焊盘角
  - 线段横平竖直，只用 45° 倒角/转角（90° 仅限正交 T 接点），无锐角、无 45° Y 口酸阱、无锯齿和短碎段
  - 不从表层 IC 本体下面穿，不贴着别的引脚排走
  - 同一根线不 `A→B→A` 来回换层；两/三脚短距驱动、自举与模拟传感走线通常 `≤ 2` 孔（禁 `< 0.6 mm` 微距双孔跳线与单相长绕穿越 AFE 下方）；不挡住邻网还没布的出线通道
  - 线宽默认相对工艺下限留安全裕量（常规信号 `≥ 0.127~0.15 mm`，细间距扇出同样不得低于 0.127 mm，非细间距区推荐至少 0.15 mm）
- **晶振**：两根形状镜像、长度差极小、尽量不换层、不缩颈；负载电容紧挨晶振且连线对称；晶振区正下方相邻层不走异网。
- **SPI / SDMMC / 高速总线**：同组并排同层、等间距、少换层；时钟线最短并拉开邻线间距；串阻贴近驱动端；等长组给实测长度差。
- **I2C / UART / GPIO / LED（低速）**：可绕、可多孔，主动给高速线与电源主干让路；上拉电阻贴近 MCU 或总线中点。
- **差分（USB / CAN / ETH / HDMI / MIPI / LVDS）**：三要素协同核查——① 紧耦合线距（按目标阻抗收拢，不照搬宽松原生脚距直通）、② 端到端及分段偏斜（防止前/后段反向误差抵消掩盖单段失配，超预算则紧凑蛇形等长）、③ 对称且克制的换层过孔数（优先同层直达，避免不必要换层与接口端多余桥接孔；确需换层时 P/N 对称换层并配回流地孔）；参考平面连续不跨分割。
- **电源**：布信号前先算主功率轨载流与换层过孔阵（单孔 0.20–0.30 mm 约 0.8–1.2 A，含 `≥2×` 裕量），必要时先让相邻高速束外扩留出中央大电流孔阵与铜皮走廊；主干一层到底，大电流分支用 `45°` 倒角/斜 T 平顺分叉避免 `90°` 硬 T 口；去耦先过电容再到脚；多脚并联与双孔换层用居中 VIPPO + 双层同位实心 `Region`，异宽交接用齐平 T 口 + `C1` 相切渐变（无啃边孔、无圆头鼓包）。

---

## 三、模式 B：整板逐束参数化手画 + 红笔视觉 QA 闭环（`full1 / full2` 旗舰管线）

适用于高密多层板（如 6~8 层 BGA 飞控或 500 器件高压工控板）从零整板或大范围重布：

1. **单脑分 4 批建骨架 + `50–60 min` 上下文换血接力 + 锁孔后按层正交并行精修**：
   - **初始建骨架禁未锁孔按层乱拆，但严控单代理上下文时长**：未锁定共享过孔坐标前禁止多 Worker 同时按层盲抢过孔（`AP-26`）；但单 Worker 连续运行超过 **`50–60 分钟`** 极易因上下文膨胀出现偷传 `miter=0` 留满屏直角或末段横穿旧线（`AP-40`），必须将已达成 `0 DRC` 的批次冻结落盘，立即换全新干净上下文接力剩余批次。
   - **锁定全部共享过孔坐标后，可按不相交层组数学零冲突并行去麻花/精修**：当全板网络与盘中孔/换层孔 `(x, y)` 坐标全部锁定后，不同铜层组完全正交解耦——可同时派全新上下文并行专攻独占层（例如 `Worker 1: TOP + L4 Power`、`Worker 2: L3 Sig-V`、`Worker 3: BOT Sig-H`），不动共享过孔，完工后直接按层求并集 `D1 ∪ D2 ∪ D3` 即得零跨层冲突成品！
   - **监督巡检纪律**：每 10 分钟巡检严禁只看文字进度或只扫 AST；必须**同步渲染实时分层图目视抽检 + 实跑同层交叉数、自由直角数、锐角数、任意斜线数与单枝麻花线计数**。派独立视觉红笔 Worker 时，预先生成好 `400%` 高清切片图并禁止其首轮通读长篇全局记忆文件，防止开局触发上下文压缩。
   - **Batch 1（真·盘中孔扇出 + 关键回路 + 主干高速总线 + 独立纯电源树）**：免费 VIPPO 板优先将 `≥0.35 mm` 焊盘/调试圆盘及 `0.40/0.50 mm` 长脚 QFN 奇偶错位盘中孔（`LV-18`）一次落盘消灭表层狗腿，并在专用电源层先走齐统一线宽主电源树（严禁后置导致电源层被 `>50%` 信号占满）；每束同族信号由 AI 看图逐根手定显式坐标（记入 `g_01..g_NN.py` 纯坐标表，禁止嵌入自动寻路算法），推 `pcbtwin` 网页由用户首审。
   - **Batch 2（中低速信号束与北区/边缘外设）**：按剩余通道顺势排布，主动礼让高速与电源，推网页二审。
   - **Batch 3（分电压电源主干补强 + 实心 `Region` 铜皮精修）**：多排电源针/双孔换层全改居中齐边 VIPPO + 双层同位倒角实心 `Region` 铜皮，异宽线交接配 `C1` 相切渐变铜皮，推网页三审。
   - **Batch 4（全板逐网显微镜自查 + 去麻花拉直 + 派生圆弧 + 写回 EDA）**。
2. **强校验与显微镜级全板自检**：
   - **孪生校验器、板内开槽、制板原始几何、三方物料同步与跨板三维对插必查项**：确认校验器已动态叠加 `placements` 器件位移（防旧坐标盲区）；跑完欧氏间距、连通性后，额外运行**拐角/V 顶/假 90° 帽/短 Z 折/孤立长斜线/跨线段 45° Y-T 交汇角/组并排率**专项扫描，以及板级领域检查器（如**板内机械铣槽截断与内外板边 `≥0.50 mm` 铣刀净空 `pcbtwin cutout-check`**、**穿透旧板宽松规则的制板原始几何与无负载信号闭环预检 `pcbtwin fab-check`**、**原理图/PCB/单板导入 BOM 三方参数一致性与 `Comment` 模糊匹配/高容小封装/方针孔径核查 `pcbtwin bom-audit`**、高压 10 mm 绕槽+内层投影 `hvchk2`、**含最大外形公差外扩与“三维本体—邻件裸焊盘”净距的 `pcbtwin body-check --pad-clearance`**、多板 B2B/邮票孔三维世界坐标逐针网络配对 `pcbtwin b2b-check`）。局部 ECO 写回前，还须按母 `Polygon` 外轮廓扣全部异网固定铜+避让带并做 `RemoveNecks` 开运算预审，杜绝新增信号线、过孔或拉直铺铜边界把原有电源/接地覆铜挤断成孤岛（`AP-41`、`AP-46`、`AP-48~50`、`RT-22`、`RT-25`）。
   - **全板逐网单独高亮拼图**：对全板全部网络逐一生成单网高亮联排拼图，肉眼逐页过筛，先建红/黄圈编号缺陷台账，再回源脚本统一清零并出同坐标绿圈复核图。
   - **收敛后全局绕行比、U 型折返与短距“麻花线”审计（进 `padfix` 前必过门禁，`RT-20` / `RT-21`）**：全网走通后、派生圆弧或写回 EDA/云端前，必须运行 `pcbtwin detour-audit` 同时扫描：① 每网 `actual_length / pad_MST_length ≥ 1.65×` 且 `extra ≥ 6.0 mm` 的长绕行；② 同层高耸 U 型折返；③ **单层度-2 支线连续折返的短距 S 形“麻花线”（`PRETZEL`：`reversals ≥ 2` 且 `cum_turn_deg ≥ 225°`，或短枝 `segs ≥ 6` 且 `cum_turn_deg ≥ 225°`、`L/D ≥ 1.35`）**，将所有绕桩扭结拉直为干净单调平行走廊。
   - **独立 Fresh-Context 红笔视觉 Critic**：复杂整板在自我验收后，可派一个无历史包袱的全新只读 Critic Worker 逐层逐网审 30+ 张高清图册，专门猎杀 `>2×` 绕路、敏感模拟与高速数字长并行（压至 `≤1.5 mm`）、表层屏蔽地铜破碎等 DRC 看不见的病灶；全部 P0 清零后才允许进入派生后处理。
3. **派生后处理三件套（源脚本始终保持纯 `0°/45°/90°` 折线）**：
   - `padfix`：方焊盘沿长轴垂直直出足够直段（避免切角与泪滴空间不足）；
   - `arcify2`：成束 45° 双拐角转为**同心递增半径原生 `Arc` 图元**（`r_k = r_inner + offset`，小错位转双反向大半径缓 S 弯，留足泪滴直段，绝不离散成微米折线弦）；
   - `finalize`：在 BGA 等局部细规则框（`Width_2`）边界精确切段，框内保持防量化擦边的微缩线宽，框外统一扩回板级标准线宽。

---

## 四、写回实板 AD 的双向增量同步契约

写回前必须先确认**孪生已逐项清零且用户已签核**：
1. **物理备份与双向 Diff**：先 `pcb_save_copy_as` 备份实板；先回读实板最新器件坐标、手改走线、地孔和泪滴（特别是用户刚微移的元件），冻结为 `override` 保护组并入孪生，避免覆盖用户心血。
2. **精准校准底面旋转与坐标精度**：底面器件旋转按“原转角 + 增量”计算并回读全部焊盘绝对坐标核对误差 `<0.002 mm`；若实板 API 对坐标整 mil 取整，须把取整后的真实坐标反写回孪生重跑一次间距与安规复验。
3. **安全增量写回与回读**：遵循 [eda-altium.md](eda-altium.md) 增量六步顺序（删受影响旧泪滴 → 改件删旧铜 → 绑网 → 批量写入 Track/Arc/Via/Region → 先正电源后单独重灌 GND → 重加泪滴），回读对象数量、`region_bbox_off = 0`、逐网单岛连通及原生截图；若回写全板，用 `pcbtwin parse` 重建同步后的孪生基线。

---

### 终盘交付文件本体零信任审计门禁

> **强制铁律（`check ≠ DRC`）**：`pcbtwin check` 默认只验证同网连通与飞线（输出 `drc_checked: false`），**绝不检查异网铜箔短路或净距**！严禁仅凭 `pcbtwin check` 的 `err: 0` 或中间态 `scenario.json` 宣布完工。

所有格式导出、坐标舍入或合并生成**最终交付文件本体（如 `final_board.json`）**之后，必须直接在最终文件本体上实跑以下五道门禁并全部归零/通过才算完工：

1. **全层全网（含 `GND` 与通孔穿透）铜箔净距与裕量核验**：运行 `pcbtwin clearance-check <final_board.json> --min-clearance <limit>`（或 `pcbtwin check <final_board.json> --with-clearance`），确认全铜层（`TOP/L2/.../BOT`）异网对象（含 `GND` 及通孔在所有穿经层上的焊环）**`0` 短路**、**`0` `< min_clearance` 违规**；多层高密板收尾**再跑一次 `pcbtwin clearance-check <final_board.json> --min-clearance 0.15`**，清查非瓶颈走廊里不必要贴 `0.10 mm` 底线的拥挤热点。
2. **单文件工艺缺陷审计（默认非 POFV 阻容/IC 禁盘中孔门禁）**：直接运行单文件 `pcbtwin audit <final_board.json>`（默认非 POFV；仅明确指定 POFV/VIPPO 工艺时传 `--allow-pofv` 或 `--pofv-pads`），确认 **`VIA_IN_PAD_NON_POFV = 0`**、**`NIBBLING_VIA = 0`（`HIGH`）**及 `ACUTE_JUNCTION = 0`、`DEGENERATE_SEG = 0`、`TINY_SEG = 0`、`BAD_CORNER = 0`、`ASYMMETRIC_DUAL_VIA = 0`（大面积功率/EP 散热过孔与 BGA 球阵自动豁免，功率边孔单独归为 `POWER_PAD_EDGE_VIA` `INFO`）。
3. **差分对物理偏斜与耦合审计**：存在 USB / Type-C / 以太网 / CAN / HDMI 等差分对时，运行 `pcbtwin diff-check <final_board.json>`，确认 **`CROSS_FACE_USB_LAUNCH = 0`**（严禁 `A6/B7` 交叉发射掩盖同面偏斜）、`DIFF_SKEW`、`DIFF_DECOUPLED` 与 `DIFF_VIA_ASYMMETRY` 均达标。
4. **制板原始几何、原生参考平面与绕行审计**：运行 `pcbtwin fab-check <final_board.json>` 确认**`0` 新增 Error**（钻孔边到边 `≥0.20 mm`、无信号闭环；同器件固定封装孔距违例标记 `same_component: true` 并降为 `warning`），核查连续参考平面为原生带孔洞 `regions`（严禁碎条带与贪心连地脚本），并运行 `pcbtwin detour-audit <final_board.json>` 确认无单线无意义大绕行、U 型折返或麻花线（多脚并联直通电源母线归类为 `parallel_power_bus_info`，紧凑 Type-C A/B 短桥归类为 `typec_ab_bridge_info`）。
5. **分层高清 PNG 肉眼审图**：渲染并逐层打开查看 `TOP/L2/.../BOT/ALL` 高清图，核对参考平面完整、弧束流畅、无视觉瑕疵与隐蔽碰撞。

---

## 五、离线预检与工程治理命令速查（零打开 EDA 窗口）

所有只读检查与发厂前门禁优先使用下列离线 `pcbtwin` 子命令（毫秒~秒级完成，绝不干扰用户桌面焦点）：

| 命令 | 核心用途 | 典型触发时机 |
|---|---|---|
| `pcbtwin clearance-check` | **全层全网（含 `GND` 与通孔穿透）欧氏铜箔短路与最小净距扫描**（覆盖焊盘、线段、圆弧、铜区与通孔全层外径焊环，输出含/不含 `GND` 全局最小净距） | 布线收敛后、导出最终 `board.json` 后、发板前必跑门禁 |
| `pcbtwin audit <board.json> [scenario.json] [--allow-pofv] [--pofv-pads ...]` | 单文件或双文件工艺缺陷扫描（急性角、`DEGENERATE_SEG` 舍入微段、`TINY_SEG`、**跨独立线段裸铜 `90°` 直角（`BAD_CORNER`）与信号线非正交三岔（`NON_ORTHO_TEE`）**、**斜线入矩形焊盘边外露凹角酸阱（`PAD_ACUTE_NOTCH`）**、默认非 POFV `VIA_IN_PAD_NON_POFV`、啃边孔、鼓包、不对称双孔；自动豁免 EP/BGA 与焊盘内部 `padfix` 正交入盘微段；铺铜淹没 `POWER_PAD_EDGE_VIA` 降级仅限真实功率/散热焊盘，`0201/0402/0603` 小阻容压边过孔维持 `HIGH:NIBBLING_VIA`） | `padfix → arcify` 后与**最终交付 `board.json` 本体**必跑门禁 |
| `pcbtwin diff-check <board.json> [scenario.json] [--pair P:N ...] [--return-via-max-mm 1.50]` | 跨板通用差分对审计：端到端物理偏斜、USB Type-C 同面 `A6/A7` 与 `B6/B7` 真实配对与交叉发射拦截、共层耦合边距分布、过孔对称性及多层板换层近距同域回流地孔（`DIFF_RETURN_VIA_MISSING`） | 差分线布完后与**最终交付 `board.json` 本体**必跑门禁 |
| `pcbtwin check <board.json> [scenario.json] [--with-clearance]` | 连通性与飞线检查；默认 `drc_checked: false`（不查短路），加 `--with-clearance` 联动全层铜箔净距 DRC | 逐批连通验证与终盘总检 |
| `pcbtwin stackup-audit` | 离线读 `.PcbDoc`/`.epro2`/`.epcb2`/`board.json`/JSON 叠层，核查总板厚、镜像对称性、`12.6 mil` 默认介质残留、**嘉立创多层板未配物理叠层遗留默认 2 层 `LAYER_PHYS`（`STACKUP_MISSING_ACTIVE_COPPER_LAYERS`）**与实际参考面阻抗（`LV-22` / `AP-51` / `AP-55`） | 扩删层后、导 3D STEP 前、克隆新板、发板前 |
| `pcbtwin bom-audit` | 核查原理图/PCB/单板 BOM（支持 `.csv`/`.json`/UTF-16 `.tsv`、位号区间如 `C1..C4` 自动展开及嘉立创 `.epro2` `DEVICE`+`SCH_PAGE` 属性自动水合）三方参数同步、DNP 清理、`Comment` 模糊匹配风险、MLCC 小封装耐压上限与方针孔径 | 备料与贴片下单前（`AP-48` / `AP-49`） |
| `pcbtwin fab-check` | 穿透宽松 DRC 查原始几何钻孔边距、异网阻焊桥、边缘/开槽焊盘边距与无负载信号闭环 | 制板整改与发板前（`AP-46`） |
| `pcbtwin silk-audit` | 离线直读 `.epro2`/`.epcb2`/`board.json` 位号与自由丝印文本，核查**底层丝印 `mirror=true` 双镜像反字（`SILK_BOTTOM_DOUBLE_MIRROR`）**、正反面错层（`SILK_WRONG_SIDE`）、压焊盘（`SILK_PAD_OVERLAP`）、丝印互撞（`SILK_TEXT_OVERLAP`）、离自身器件超距 `>1.0 mm`（`SILK_TOO_FAR`）、**离邻件比离自身更近的返修归属歧义（`SILK_AMBIGUOUS_OWNER`）**、**多脚连接器引脚功能图例横向偏离插座（`SILK_PIN_LEGEND_OFFSET`）**及**超长位号字符串走廊溢出提示（`SILK_DESIGNATOR_TOO_LONG` `info`）**；零可见位号与零自由文本时显式输出 `silk_checked: false` 与非致命 `info: NO_SILKSCREEN_DATA`（须报 `N/A`） | 丝印精修后、导 Gerber 前离线预检（`AP-55` / `AP-59` / `AP-62` / `RT-49`） |
| `pcbtwin gerber-audit` | 基于 `gerbonara` 对真实 RS-274X Gerber 目录或 `.zip` + DRL 做极性合并（原生支持 Excellon `G85` 金属化胶囊槽、多份 `PTH/Via.DRL` 自动去重、`G36/G37` 微缝愈合、**同多边形内外边界环 `STRtree` 配对检出反焊盘夹窄细铜桥 `COPPER_NARROW_NECK`（`source: "ring_bridge"`，实测精确桥宽 `neck_width_mm`）**、**`SILK_ON_PLUGGED_VIA_HOLE` 丝印擦塞油孔坑预警**、**`VIA_IN_PASTE_VIPPO_NOTICE` 钢网开口内盘中散热/VIPPO 过孔树脂塞孔提醒**、**`--strip-paste-refs` / `--strip-paste-dnp` / `--strip-paste-out` 自动剥离指定 `DNP`/探针盘 `GTP`/`GBP` 锡膏开口并校验外部零变化**，以及**全类别确定性最劣优先排序、未截断真实计数 `untruncated_counts` / `truncated`、`--max-per-kind 0` 全量无截断与 `--roi XMIN,YMIN,XMAX,YMAX` 局部 ECO 窗口审计**），查 2 oz 微缝、全铜层地/电源窄颈、钻孔与槽壁距、邮票半孔切向焊环、阻焊桥与禁膏焊盘 | 导出 Gerber 后、局部 ECO 对比与投板前终审（`AP-42` / `AP-55` / `AP-56` / `AP-60` / `AP-61` / `RT-48`） |
| `pcbtwin body-check` | 查真 3D 器件本体净距（含 `--tolerance-expand` 最大公差外扩、`--pad-clearance` 本体对邻件裸焊盘净距与自动跳过 `DNP`） | 布局定型与移件后（`PL-23` / `AP-50`） |
| `pcbtwin place-check` | **EDA 无关的零信任空板布局多维审计**：硬机械零碰撞（同面 2D/3D、越界与接插件悬出分级、安装孔与紧固件头径包络 `FASTENER_ENVELOPE`［仅在两孔至少一方声明显式/`M*` 规格时检查互叠，免报未标注默认头径自由焊盘/测试点/定位孔互叠，同时保留器件净距、接插件边距与板边伸出检查］、禁布区/开槽）、加权 HPWL 与确定性 Prim-MST 飞线交叉数（平滑校准扣分上限）、预冻结制造净距门禁（圆弧/多边形板边 `PAD_EDGE_CLEARANCE_TIGHT`、安装孔阻焊外环 `MOUNTING_PAD_MASK_OVERLAP` 与通孔焊盘背面贴片焊点净距 `TH_BACKSIDE_PAD_OVERLAP`）、细间距 IC 逃线走廊与背面拥塞预检（`IC_ESCAPE_CONGESTED` / `FINE_PITCH_IC_BOT_CHOKE`）、拓扑驱动电隔离带同层净距审计（`GALVANIC_ISOLATION_MOAT_TIGHT`）、分区工程检查（含 3D 包络感知接插件靠边对齐与 TF/MicroSD 卡座封装识别［`TF-SMD`/`TF-PUSH`/`MicroSD` 归入 `CONNECTOR`］、滤波电感与开关电感精细分离（含 2 脚电感与 `3..28` 脚非 LDO/非模拟稳压器 IC 纯拓扑匿名开关节点推断及外部非 LED 整流二极管异步 Boost 拓扑识别，排除磁珠/双电源滤波/接 `GND` 电感，将多脚 `POWER_SW` IC 输入电源轨纳入 `IC_POWER_PIN_DECAP_FAR` `7.0 mm` 审计，并支持异步 Boost 输出滤波电容就近整流管配对）、`U*` 小信号 `SOT-23/SC-70` MOSFET 豁免（防误标 `POWER_SW` 污染开关噪声距离）、支持 CJK/数字/下划线边界的 `HMI_DISPLAY` 识别、FPC 折弯包络 `DISPLAY_ENVELOPE_OCCLUSION` 与 `>= 3` 定位孔屏体机械包络内非自身通孔焊盘侵入 `DISPLAY_ENVELOPE_TH_INTRUSION`、通用 LDO 识别与双向去耦 `LOCAL_BYPASS_CAP_FAR`/`IC_POWER_PIN_DECAP_FAR`、晶振交叉与负载电容 `XTAL_PAIR_CROSSING`/`XTAL_LOAD_CAP_FAR`、旋转编码器节距与 RC 归簇 `ROTARY_KNOB_*`/`ENCODER_RC_FAR`、边沿 RF/侧插接口外向朝板 `outward_dot ≥ 0.7` 几何回退 `RF_CONNECTOR_INWARD`/`CONNECTOR_MISORIENTED` 及缺 3D 元数据时零扣分 `info` 诊断 `CONNECTOR_ORIENTATION_UNKNOWN`、数模分域桥接 `DOMAIN_BRIDGE_STRANDED`、功率流向、`CONNECTOR_BACKSIDE_SHADOW`、`FIXED_TP_STUB`、`BOARD_BALANCE`）及 DNP 同口径对齐的 `vs_reference` 双口径对照 | 空板自由布局定型、移件返工与进入手工布线前必跑门禁（`PL-29..41`） |
| `pcbtwin verify-freeze <placed.json> <routed.json> [--locked-refs ...]` | **只读阶段冻结零漂移校验器**：逐项核对第二阶段布线板相对第一阶段冻结布局板的全部器件位姿/旋转角/`aoutline`、焊盘几何/网络/层、板框、叠层与 `npth_holes`（含显式锁定器件清单核查），零漂移返回 `0`，篡改/漂移返回 `2` | 端到端两阶段交接与终盘交付审计（`PL-40`） |
| `pcbtwin place-render` | 无头渲染高分辨率暗底分区布局俯视图（单板或左参考/右候选并排对比）、真实规格紧固件头径虚线环、碰撞/阴影/长测试点残桩矢量高亮标注及加权飞线拥塞热力图 PNG（提供参考板时自动输出共享归一化峰值的左参考/右候选并排对比热力图，否则回退为单板热力图） | 布局每轮迭代自检与独立红笔考官肉眼审图 |
| `pcbtwin route-render` | **无头逐层铜图与合成图 PNG 渲染器**（`--out-dir <dir> [--layers TOP,L2,L3,BOT,composite]`、单图 `--layer <layer> --out <file.png>`、区域放大 `--zoom x0,y0,x1,y1`（负坐标用 `--zoom=-x0,y0,x1,y1`）及同比例并排对比 `--compare <other.json> --titles "Left,Right"`）：绘制板框/开槽/NPTH、分层焊盘（SMD 归层、TH 全层）、半透明保留反焊盘孔铜区、真实线宽走线/圆弧与按层跨度过孔 | 布线迭代自检、终盘逐层铜图目视复核与独立红笔并排审图 |
| `pcbtwin mech-fit` | 离线 OpenCascade（`OCP`）查 PCBA STEP 与多件外壳 STEP 精确 B-Rep 干涉/净距/板厚公差 Z 扫查，并校验 1:1 激光镭雕 DXF、Parasolid `.x_t` `SCH_` 内核版本上限、工程图 PDF `#808000` 悬空标注、发厂 `.xlsx` 前导 `=` 伪公式、**二进制/ASCII `.stl` 水密性/非流形边/退化三角面（`--stl`）**及**三维线束出口直出段（`≥3 mm`）/跨点平滑弦长弯曲半径比 `R_min/OD`/禁盲屏蔽自身插座与 `HARN×PLUG` 策略（`--harness-json`）** | 机电联合试装、3D 打印/线束冻结与发 CNC/镭雕前（[mech-cad-release.md](mech-cad-release.md) / `AP-53` / `AP-62` / `C-IO-10`） |
| `pcbtwin sch-contract` | 离线解析 `.SchDoc` 或 `board.json` 提取 MCU 引脚、电源轨、分压比、LED 极性与总线契约 JSON，并与固件预期契约自动比对 | 硬件改版与固件 BSP 对齐（`C-B2B-07`） |
| `pcbtwin b2b-check` / `cutout-check` / `hv-check` / `detour-audit` | 跨板三维焊盘逐针配对与**公母料号互补校验**（`SAME_GENDER_B2B_PAIR`）、板内铣槽截断与边距、IEC 60664-1 高压绕槽爬电、布线后绕行比与短距麻花线检测 | 对应专项审查与发板前门禁（`C-B2B-05/08`） |
| `pcbtwin sync-easyeda` / `region taper` | 生成嘉立创 Pro 增量写回 JS（`plan --js-out` 先执行 `del_*` 删除旧线/弧/孔/铜区再新建）与 V4.1.128 兼容回读脚本（`dump-js` 支持 `getState_Pad`/`getState_Hole`）；PowerShell 传负坐标用 `--pt-a=-x,y` 等号语法 | 离线孪生写回嘉立创 Pro 与异宽相切收尾 |
| `pcbtwin toolchain-sync` / `portfolio-check` | 跨多 Agent 统一校验/升级 PCB & CAD Skill 与 MCP（清退旧版，Windows 遇活跃会话占用 `.exe` 时自动尝试就地改名重试升级或记入 `deferred_locked` 留待下次自动清退），及只读巡检多硬件仓 Git/阶段状态 | 每日巡检与环境治理（`AP-52`） |

## 离线精修复核

- `fab-check --min-trace-width 0.127 --min-via-drill 0.15 --min-annular-ring 0.075 --max-drill-aspect-ratio 8.0` 按 5 mil 线宽、最小贯通过孔钻径、单边孔环 `(dia - drill) / 2` 与**钻孔厚径比 `board_thickness_mm / drill ≤ 8.0`** 独立验收（字典格式过孔统一兼容 `h`/`hole`/`drill` 键名读取真实钻径，避免缺省回退虚高孔环；当板文件无物理 `stackup`/`stackup_layers` 或厚度 `≤ 0` 时厚径比检查自动跳过，`0` 可关闭；含 `2 oz` 内层时另按 `≥0.15 mm` 单独复核该层最小线宽，`RT-30`），复核 `min_trace_width_measured_mm`、`sub_5mil_count`、`min_via_drill_measured_mm`、`min_annular_ring_measured_mm`、`board_thickness_mm`、`max_drill_aspect_ratio_measured` 与 `MIN_VIA_DRILL`/`MIN_ANNULAR_RING`/`DRILL_ASPECT_RATIO`。核对板框、真实挖槽和原生禁布区，检查 `COPPER_IN_KEEPOUT`、`VIA_IN_KEEPOUT`；缺失禁区数据时另查原始定义。对匿名大焊盘热孔缝合环（如未纳入默认电源正则的网名），可显式传 `--power-nets` 豁免 `REDUNDANT_TRACE_LOOP`；工具亦自动豁免完全落入 `≥ 3.0 mm²` 同网大焊盘投影附近且连接 `≥ 2` 颗过孔的紧凑热孔环（传 `--include-power-loops` 可强制检出），同时完整保留全部真实信号闭环与单孔无负载内层闭环告警。当板边净空允许时，外层铺铜采用 `clr_outline ≥ 0.505 mm` 可零告警干净通过 `cutout-check --min-outline 0.50`；同时核查 `0.50 mm` 外扩晶振禁铜框确保内层电源平面完全退出晶振边缘区。
- `audit` 先按默认值运行，再显式传 `--include-gnd`（或空 `--skip-nets ""`）包含地网，并核对输出中的 `gnd_included: true` 与 `skip_nets: []`；手画板追求严格正交 `45°` 几何风格时可叠加 `--strict-45` 一并拦截非 `0°/45°/90°` 歪斜直段（`NON_45_SEGMENT`）与非正交旋转/正交贴片盘斜向出线（`OBLIQUE_PAD_EXIT`，报错文案按焊盘真实 `shape` 如 `oval`/`rect` 动态输出）；物料对账时 `bom-audit` 同步拦截纯数字或未编号 `?` 异常位号（`INVALID_DESIGNATOR_FORMAT`）。对比分组和展开结果。长度 ≤ 0.001 mm 报 `DEGENERATE_SEG`，外露短段在 (0.001, 0.08) mm 报 `TINY_SEG`；`DUPLICATE_SEGMENT` 重叠容差已与退化段清理阈值对齐至 `0.001 mm`，消除 4 位小数坐标舍入产生的亚微米假重叠。核对 `via_contacts`、仅焊盘场景的 `unrouted_pad_findings`、死端孔总数 `dead_end_via_count` 和重复中心线的超计总长 `duplicate_overlap_mm`。开启 `--include-gnd` 时，`DEAD_END_VIA` 同步核查 `GND` 过孔连通层数（正常 `≥ 2` 层缝合孔不误报）；凡任何未跳过网络（含 `GND` 与外露散热焊盘热孔）在未连通层上与 `PROHIBIT COPPER` 禁布区相交导致连通层 `< 2`，均强制取消热孔豁免并报 `DEAD_END_VIA`（附 `keepout_blocked: true` 与 `keepout_ids`）。交付前硬性要求 `DEAD_END_VIA == 0`：每颗缝合、护栏、围栏与电源过孔必须物理连接 `≥ 2` 个铜层（仅含单个内层地平面的四层板必须存在并缝合外层地铺铜，使护栏/围栏/板边过孔真实跨层导通；严禁未经 `≥ 2` 层实铜接触证明即将其辩解为层类型误报）。不改动原始铜。
- `padfix` 固定原孔中心，并校验全部改写候选不得在任意同网同层焊盘（含对端与中间经过焊盘）引入新的 `< 85°` 凹角酸阱（`PAD_ACUTE_NOTCH`），同时按单网改写前后对比阻断新增 `BAD_CORNER`、`END_HOOK`、`FALSE_90_CAP`、`Z_KINK`、`V_SPIKE`、`ACUTE_JUNCTION` 与 `PAD_ACUTE_NOTCH`（含跨线段交汇缺陷；椭圆/跑道焊盘同 `net_audit` 口径跳过尖角判定）。`craft/_geom.py` 的 `region_geom()` 已复用 `checks/_geom.py` 的 `region_polygon()` 完整保留 `route["regions"]` 中的 `holes` 孔洞，防止带孔地平面被膨胀成整板实心铜块误堵 `padfix` 与 `arcify`。`arcify` 在倒圆前自动将同网/同层/同宽且度为 2 的连续 2 点直段（严格排除焊盘、过孔、已有圆弧端点、多点折线端点及 T 口）拼接为多点折线，消除静默 `corners_total = 0`；并在返回统计中额外输出 `stitched_segments`、`sharp_reasons`（严格求和等于 `sharp_kept`）、`skipped_reasons`（区分 `locked_diff` 与 `skip_nets`）及 `top_conflict_obstacles`。所有走线（含锁定差分对）须先按原生 `45°` 预画；最后一次布线编辑后必须刷新精修前快照，先独立跑并对比 `padfix` 后 `audit --include-gnd` 确认零净退步，再用兼容字典与紧凑列表过孔格式的 `arcify --lock-diff-pairs` 保护差分对（另有需保留的网络可显式传 `--skip-nets`）。随后重跑 `diff-check`、`detour-audit`、`audit`（默认及 `--include-gnd`）与三档 `clearance-check`（逐项对比 `BAD_CORNER`/`ACUTE_JUNCTION`/`PAD_ACUTE_NOTCH`/`Z_KINK`、`sharp_kept`、`detour-audit` 以及 `0.12`/`0.15 mm` 裕量计数，残留直角回改源几何），并确认非板边结构铜边到板框净距 `≥ 0.25–0.30 mm`。禁布区复核须采用铜盘/走线半宽包络求交而非圆心包含判定，按 [验收记录](verification.md) 逐项复查。`VIA_IN_PAD_NON_POFV` 豁免口径与 `DEAD_END_VIA` 对齐：对 `QFN`/`DFN`/`SON`/`LGA`/`QFP` 等热焊盘 IC 中心外露焊盘（`min(w, h) >= 1.2 mm` 且脚名为 `EP`/pin `0` 或 `pin_num > 封装外围脚数`）予以豁免，同时严格保留 2 脚阻容与外围信号脚的非 POFV 盘中孔检出。`ASYMMETRIC_DUAL_VIA` 区分 `≥ 0.80 mm` 节距 BGA 独立狗腿扇出孔与共位双孔簇（`< 0.75 mm`），并在 4b 单侧悬挂检测中豁免落入同一连续板级平面（`GND` 平面面积 `≥ 10 mm²` 或 `GND`/电源网共占 `≥ 2` 层同铜区）的独立缝合/热/去耦地孔，同时完整保留 4a 连通缺失及单层非地电源/信号双孔不对称缺陷。`Z_KINK` 对自动识别差分对上干净对称的 `45°` 调长梯形（两段等长反号 `45°` 升/降斜边夹 `≥ 0.80 mm` 平行平顶桥、无急性折返与 `V_SPIKE`）豁免一对梯形拐点误报，严格保留非差分微折、`0.80 mm` 以下短桥及全部 `V_SPIKE` 检出。`detour-audit` 豁免紧凑对称的同器件双排连接器针间桥接、低绕行比（`≤ 1.20` 且总长小）局部被动 RC/分压跳线，以及严格满足等长条件的并行索引总线族（`≥ 4` 根共享字母词干的非电源网、全员长 `≥ 5.0 mm`、总极差 `≤ max(1.0 mm, 5% × max_len)` 且最大 MST 锚点网 `detour_ratio < min_ratio`；仅豁免 `DETOUR_RATIO` 并保留 `matched_parallel_bus_info` 元数据，绝不屏蔽 `U_TURN`、`PRETZEL` 或单根异常绕行网）；输出显式包含 `gnd_vias_excluded`（默认跳过 `GND` 时同时给出 `non_gnd_vias`），避免误将非地过孔总数当作全板过孔总数。
- `diff-check` 自动差分对识别（`auto_detect_diff_pairs`）已扩展支持时钟词干 `A`/`B` 后缀配对（如 `CLKOA/CLKOB`、`CLKA/CLKB`、`CKA/CKB`、`CKOA/CKOB`、`*_CLKOA/*_CLKOB`、`CLK_OUT_A/CLK_OUT_B`，严格限定 `CLK`/`CK` 词干以免误配普通 `PORTA/PORTB` 或 `CH_A/CH_B`，并自动联动 `net_audit` 差分梯形 `Z_KINK` 豁免）、**`_TR_P_RE` 非收发音频/扬声器输出词干守卫**（仅排除含独立词元 `SPK`/`SPEAKER`/`HP`/`HEADPHONE`/`EAR`/`BUZ`/`BEEP`/`AMP`/`LOUDSPK` 的 `[_-][TR]P/N` 误配，完整保留 `MDI_*`/`ETH_*`/`PHY_*`/`SERDES_*` 收发差分对、标准 `_P/_N` 音频/麦克风差分对及显式 `--pair` 手工核查）、**多通道字母后缀差分对配对**（受限正则 `^(.+[_-])([A-D])P(\d*)$` → `\1\2N\3` 且受非信号/电源正则守卫，完整覆盖 `A/B/C/D` 四通道及带可选序号的 `_AP/_AN.._DP/_DN` 与 `-AP/-AN..-DP/-DN` 命名，避免误配 `_SP/_SN`、`_WP/_WN` 或电源轨）、**以太网/EtherCAT 端口字母 `TX`/`RX` 差分对配对**（受限正则 `^(.*(?:^|[_-])(?:TX|RX)\d*)P([A-D])$` → `N\2`，精准覆盖 `TXPA/TXNA`、`RXPA/RXNA`、`TXPB/TXNB`、`RXPB/RXNB` 等 `A–D` 端口后缀，绝不误配 `PA/PB`、`GPIOA/GPIOB` 或跨端口失配）、`AUX` 命名（`AUXP/AUXN`、`*_AUXP/*_AUXN`、`AUX_P/AUX_N`、`AUX+/AUX-`）、DDR `DQS`（`*LDQSP/*LDQSN`、`*UDQSP/*UDQSN`、`*DQSP*/*DQSN*`、`*DQS0P/*DQS0N`）、通用 FPGA/SerDes/LVDS Bank 命名（`*_L<n>P/N`、`IO_L<n>P/N`、`*_TX\d*[PN]`、`*_RX\d*[PN]`）、**`DAT`/`DATA`/`SDAT` 中缀 P/N**（如 `*_DATP0/*_DATN0`、`*DATAP1/*DATAN1`、`*_SDATP0/*_SDATN0` 与 `*_DATA_P0/*_DATA_N0`），以及**通用 2 脚同值/同封装串联无源器件拓扑延续**（跨 AC 耦合电容或串联阻尼电阻自动续接后级差分对，兼容 `0.1uF`/`100nF`、`22R`/`22ohm` 等价单位写法，严格拒绝电源/地/`NC`/并联分流/高扇出/歧义支路；`auto_detect_diff_pairs` 同时兼容旧版网名集合与完整 `board` 字典输入或 `comps=` 关键字参数，同步惠及 `diff-check --auto`、`arcify --lock-diff-pairs` 与差分梯形 `Z_KINK` 豁免）；耦合采样在宽节距端点遮罩将短无源串联对完全吞没为 `0` 采样时，自动回退至缩小后的焊盘本体圆遮罩（`breakout_mask_mode: "shrunk_endpoint"`，仍为空时再回退 `"unmasked_fallback"`），确保真实同层重叠始终输出有效 `sample_count` 与间距分布而非静默 `None`/`ok=True`；新增持续松耦合检测（`max_median_gap_mm` / `--max-median-gap`，默认 `0.80 mm`，`0` 关闭），拦截全程等距过宽、`max/median < 2.5×` 却长期解耦的差分对并按 `mode: "sustained_median"` 报 `DIFF_DECOUPLED`（`> 1.20 mm` 为 `HIGH`，其余 `MEDIUM`；注意默认 `0.80 mm` 面向高速差分严格执法，显式传入宽节距低速收发器如 `SOIC-8`/接插件节距 RS-485/CAN-FD 时可按器件类别通过 `--max-median-gap` 显式标定）；**`diff-check --pair` 已修复为 `nargs="+"` + `action="extend"`**，同时支持重复参数（`--pair A:B --pair C:D`）与单参数多值（`--pair A:B C:D`）累加不覆盖；Python API `check_diff_pairs(..., auto=None)` 在显式传入 `pairs` 且未指定 `auto` 时默认 `auto=False`，与 CLI 语义严格一致。
- `check <starter> <design>` 双位置参数模式已在 `route_check.copper()` 中对称支持规范紧凑列表型（tracks/vias/arcs/regions 为列表）与字典型（含 `segs`）`design` 文件，消除向第二参数传入列表型 `board.json` 时抛出 `TypeError` 的崩溃。
- `arcify` 已修复合并 `45°` 倒角在 `r_use == 0.0`（如 `pad_via_margin`、`tangent_relaxed` 或冲突回退）时未还原原倒角顶点而伪造尖锐 `90°` `BAD_CORNER` 的缺陷：只要合并倒角半径跌落至 `0` 即自动执行 `unmerge` 恢复原始 `45°` 倒角顶点并清理过期诊断索引；精修后仍须重跑 `audit --include-gnd --strict-45` 硬断言未引入 `BAD_CORNER`。
- `stackup-audit` 的 `parse_easyeda_pcb_records_stackup()` 已新增基于物理铜厚/介质厚范围的 `LAYER_PHYS` 单位自动识别（返回 `thickness_unit_detected: "mm" | "mil"`，绝不盲目按 `CANVAS.unit == "mm"` 切换——多数 EasyEDA 工程在 `mm` 画布下仍以 `mil` 存储 `LAYER_PHYS`）；同时 `audit_stackup()` 在未传 `--nominal` 时也无条件运行物理量级理智守卫，对 `>=2` 层板总厚 `< 0.20 mm` 或最小铜厚 `< 0.005 mm` 的异常叠层立即报 `IMPLAUSIBLE_THICKNESS` 错误（提示 `mm`/`mil` `39.37×` 缩放风险）。
- `easyeda` 解析器在 `decode_single_polygon()` 中支持圆角矩形 `["R", x, y, width, height, rot?, cornerRadius?]` 的真实圆角离散（`cornerRadius` 缺失或为 `0` 时保持 4 顶点不变），并支持负片内层 `LAYER_FILL` 铜皮解码（按 `0.1°` 圆弧缩放还原外轮廓、反焊盘孔洞及热桥铜岛写入 `regions`，兼容子项 `layerId` 缺失时回退至记录头 ID，同时在 `layer_info` 保留 `layer_type="PLANE"` 等层类型元数据，消除负片平面虚假 `DEAD_END_VIA` 与空白内层）及常规 `LINE` 零长退化段守卫（与热焊盘辐条一致跳过 `hypot(x2 - x1, y2 - y1) <= 1e-5 mm` 退化圆点，并在 `stats["dropped_zero_len_tracks"]` 与 `warnings` 中透明记录丢弃数；`net_audit.py` 针对直读 `.board.json` 的 `DEGENERATE_SEG` 检查保持完全不变）；另从**封装级与板级** `LAYER_MULTI`（`12`）无网实心圆 `FILL` 中提取 `NPTH` 定位/安装孔至 `board["npth_holes"]`（双侧去重，不污染 `board["cutouts"]` 铣槽口径）；同时在镀通槽孔（`SLOT`）焊盘上保留 `hole_shape: "slot"`、`slot_length`、`slot_width`、`slot_rot` 精确胶囊元数据（保持标量 `hole = max(w, h)` 向后兼容），`fab-check` `DRILL_TO_DRILL` 与网页画布渲染均按真实体育场胶囊包络计算/绘制槽孔，消除横向假过报。`cutout-check` 同步核查 `NPTH_SEVERED`（错误）与 `NPTH_CLEARANCE`（默认 `0.20 mm` 预警）并返回 `npth_holes_checked`。此外，在提取板框时还会纳入已放置且 `footprintPrimitives=true` 器件封装内的第 11 层 `POLY(polyType="BOARD_OUTLINE")` 轮廓/卡边段（按封装 `CANVAS` 原点与顶/底层旋转镜像变换，镜像时同步翻转 `ARC`/`CARC` 扫角方向），并在板级轮廓已闭合且无开放缺口时自动忽略孤立对齐标记线、排除未放置库封装与 `polyType="NORMAL"` 非轮廓图元。
- `diff-check` 新增 `DIFF_SPLIT_LAYER`（`HIGH`）检测，拦截差分对单腿偏离至无伴随腿的另一铜层且未形成短距对称点状 `X` 反序交叉的解耦桥接（支持双层/多层及副面桥接拆分检出）；内部采用收紧的 `<= 1.50 mm` 耦合伴随窗口（不被外层 `2.5 mm` 脱耦采样窗口放宽）、局部切线同向平行判据（`|cos(theta)| >= 0.50`，防止同层垂直终止主干误遮蔽错层桥接）以及基于实际分裂点集的近邻 `X` 交换配对，杜绝远处主干误放行。
- `audit`（默认及 `--include-gnd`）新增 `DEAD_COPPER_ISLAND`（非地网 `HIGH`、地网 `MED`），合并同网同层相连铜区后拦截零焊盘/零过孔/零走线接触的悬浮死铜碎片；对内层非地电源平面存在 `>= 2` 个不相连铜岛的情况同步输出 `POWER_PLANE_FRAGMENTED`（`INFO`）诊断（列出岛数、各岛面积与最小岛间间隙）；**同步新增两项离线几何诊断**：① **`INVALID_REGION_POLYGON`（`LOW`）**，在 `region_polygon()` `.buffer(0)` 修复前校验原始铜区多边形环拓扑（保留下游修复几何零回退），遵循 `skip_nets`/`--include-gnd` 过滤器输出 `validity_reason`；② **`ECCENTRIC_VIA_LANDING`（`INFO`）**，拦截无同网焊盘/铜区覆盖且仅被偏离钻孔半径及线半宽的走线/圆弧外环擦边搭接的过孔（`offset_mm`、`drill_edge_margin_mm`，Python API 支持显式 `eccentric_via_min_mm` 严格居中复核，`0` 可关闭）。
- `stackup-audit` 新增 `MISSING_DK`（`warning`）告警：当任一非阻焊介质层缺失或为零介电常数（`dk` 为空或 `<= 0`）且阻抗计算回退至默认 `Dk=4.2` 时显式提示，不再静默回退。
- `craft/_geom.py` 提供 `normalize_route_primitives()` 与 `normalize_via_drill()`，在 `route`/`scenario` 侧同样统一兼容规范紧凑列表型（`tracks`/`arcs`/`vias`/`regions`）与字典型结构及 `h`/`hole`/`drill` 钻径别名，避免向 `padfix` / `arcify` 直接传入列表型 `board.json` 时抛出 `AttributeError` 或 `ValueError`。
- `easyeda` 与 `cutout-check` 已补充支持 `plated=false` 且带有效孔径（含圆孔与胶囊槽孔）的无网原始 `PAD` 记录提取至 `board["npth_holes"]`（不标记为电气 `th=true` 焊盘，避免污染铜盘净距与丝印判定），并在 `cutout-check` CLI 摘要中直接输出 `npth_holes_checked`、`npth_severed_count` 与 `npth_clearance_count`。
- `audit`、`detour-audit`、`render_net_montage` 与 `route_check` 已统一复用分域地网正则与单一来源电源轨正则（覆盖 `DGND`/`AGND`/`PGND`/`GNDA`/`GNDD`/`GND_EARTH`/`CHS_GND`/`GND_IN`/`GND_REF*`/`HVGND`/`VSS` 等以及域前缀小数电压轨与严格限定电源词干的正极供电轨，统一排除 `*_EN`/`*_SENSE`/`ADC_*`/`*_ADC` 及普通 `+` 差分信号网）：默认跳过全部地平面网并在 `--include-gnd` 或空 `--skip-nets` 下全量纳入审计；`route_check` 同步识别分域地（归入 `rats_gnd`）与常见电源轨（如 `D3.3`、`BAT+`、`LDO_5V` 等）。
- `silk-audit` 的 `SILK_AMBIGUOUS_OWNER` 归属判定现将邻件包围框严格限定在实际贴装于同面的器件（及自有可见丝印落在同面的电镀通孔器件），并忽略 `plated=false` 未电镀定位孔对 `comp_has_th` 与 `SILK_PAD_OVERLAP` 的干扰，同时保留两面真实电镀通孔焊盘的 `SILK_PAD_OVERLAP` 检查。当板上可见位号与可见自由丝印文本同时为 `0`（如剥离丝印的练习板）时，`silk-audit` 显式返回 `silk_checked: false`、`info_count: 1` 并发射非致命 `info` 项 `NO_SILKSCREEN_DATA`（`ok` 保持 `true`、`error_count=0`、`warning_count=0`），防止将空检误报为已完成丝印实检；其他有任意可见位号或自由文本的板均返回 `silk_checked: true`。
- `stackup-audit` 的 `calc_stripline_z0()` 与 `calc_diff_stripline_zdiff()` 已升级为基于谐波等效间距 `h_eff = 2·h₁·h₂/(h₁+h₂)`（`b_eff = 2·h_eff + t`）的 IPC-2141 窄线 + Cohn 有限铜厚宽线模型（介质介电常数按 `1/hᵢ` 电场加权，对称时退化为标准 Cohn/IPC-2141 带状线）；对总厚 `< 1.2 mm`（未传 `--nominal-thickness` 时）或外层半固化片 `< 0.10 mm` 的超薄板输出非致命 `info` 提示 `THIN_STACKUP_IMPEDANCE_NOTICE` 并附 `reference_impedance_guidance`（估算 `50 Ω` 线宽及标准线宽参考阻抗，保持 `ok=true`）。
- `fab-check` 新增非矩形多边形板框越界检测（复用 `cutout-check` 同口径几何判定 `tracks`/`arcs`/`vias` 的 `OUTLINE_PROTRUSION` 错误，并显式返回 `outline_checked: true/false`），同时保留默认 `PROHIBIT ["COPPER"]` 仅查灌铜/填充的语义并显式输出 `keepout_policy`（`strict_keepout` / `copper_prohibit_scope`）；工程治理上应将 EasyEDA `prohibitType: ["COPPER"]` 仅禁铜区上的 `--strict-keepout` 结果视作走廊审查参考（保持区外走线洁净且 `regions` 零侵入），而将显式 `TRACK`/`VIA`/`[]` 禁布区始终作为硬阻断 `error`。需要核查所有铜图元侵入 `COPPER` 禁铜区时可显式传入 `--strict-keepout`：铺铜填充（`regions`）、过孔（`vias`）及无端穿行线/弧均维持 `error` 级阻断；固定初始焊盘本身落在 `COPPER` 禁铜区内时，短引出段（区内长度 `≤ 2.0 mm`）、**同网同层从初始焊盘出发的有界多跳引出链（含单端倒角圆弧延续，累计区内路径长度 `≤ 2.5 mm` 且仅沿严格位于禁布区内的端点传播，严禁出界重入）**，以及连接两条直连引出段的短拐角圆弧（总长与区内长度 `≤ 1.0 mm`）降级标注为 `STARTER_PAD_KEEPOUT_EXIT`（`info`，多跳项附 `chain_used_mm`/`chain_hop`/`exits_ko`）；若单跳直连区内长度超过 `2.0 mm`，仅当该初始焊盘**中心严格位于禁布区内部**、走线/弧**对端明确离开禁布区**、**无出界再重入**且区内长度 `≤ max(2.0, 2.0 × pad_to_boundary_mm)` 时才按几何最小引出预算降级为 `info`（并在结果中输出 `exit_budget_mm` 与 `pad_to_boundary_mm`），其余区外焊盘切入、跨层/异网触碰、滞留区内长走线或超预算迂回均严格维持 `error`（显式 `PROHIBIT TRACK` 禁布区仍保持严格 `error`）。
- `hv-check` 新增两项跨板诊断（保持既有 `ok`、`violations` 与 CLI 参数完全向后兼容）：① 每条违例标注 `same_component: bool`（排除 `_FREE_` 合成自由焊盘组），并汇总 `layout_introduced_count`、`fixed_same_component_count` 与 `min_layout_clearance_mm`，清晰区分版图可整改违规与不可变更的封装固定脚距；② 新增 `hv_architecture` 跨层高压架构审计与独立提示列表 `architecture_findings`，覆盖外层（尤其散热面）高压漫灌与地占比（`OUTER_HV_FLOOD`）、纯低压 IC/控制件投影重叠 HV 铜面（`LV_COMP_OVER_HV_PLANE`），以及基于物理叠层介质厚度的相邻层 `HV ↔ GND` 分布耦合电容汇总与主重叠厚芯板告警（`HV_GND_WEAK_COUPLING` / `adjacent_hv_gnd_capacitance_pf` / `per_net_hv_gnd_coupling`）。③ **性能与内嵌铣槽升级**：改用 `STRtree` 空间预筛、向量化欧氏距离、凸表面快速路径及按表面缓存的凹角可见图全源最短路（APSP），在多槽高顶点板（百余顶点外框、十万级图元对）上将 `hv-check` 耗时从分钟级超时压缩至数秒且保持精确零误差；同时利用形态学闭运算自动识别直接刻在板框 `outline` 中的内嵌窄铣槽（输出 `embedded_outline_slots`、`sub_min_width_slots`、`raw_min_creepage_mm` 与非致命警告 `SUB_MIN_OUTLINE_SLOT`），将宽度 `< min_slot_width_mm`（如 IEC 60664-1 PD2 下 `< 1.0 mm`）的槽口在有效爬电计算中桥接闭合并计入 `ignored_thin_slots`，杜绝静默虚增裸 FR-4 爬电裕量（`>= min_slot_width_mm` 的槽口照常保留有效绕行增益）。④ **隔离地语义分离**：`_is_gnd_net()` 仍严格校验 `_GND_TOKEN_RE`，不会将保护大地/机壳屏蔽网（`PE`/`FG`/`SHIELD`）误判为逻辑信号 `GND`。
- `audit` 收紧 `POWER_PAD_EDGE_VIA`（`INFO`）降级门槛、非 POFV 盘内钻孔判定与热焊盘辐条来源标注：① 只要非豁免 SMD 焊盘内**完整包含过孔钻孔圆**（即便外环有数个百分点探出焊盘边缘，且 `ov_ratio >= 0.85`），一律检出为 `HIGH:VIA_IN_PAD_NON_POFV`（不再因 `buffer(0.015).contains(outer_ring)` 失效而漏报）；② 仅允许真正的大面积功率/散热/汇流焊盘（`pad_area ≥ 2.5 mm²`、`min(w, h) ≥ 2.0 mm`、POFV 豁免的 IC EP/BGA/屏蔽脚，或非分立小无源件且 `pad_area ≥ 2.0 mm²` 浸没同网铺铜的大焊盘）享受 `INFO:POWER_PAD_EDGE_VIA` 降级，严禁 `0201/0402/0603/0805/SOD-123` 等 `< 2.5 mm²` 标准分立两脚无源焊盘把盘内钻孔或啃边孔静默降级为 `INFO`；③ `easyeda` 解码的 `POURED` 热焊盘十字辐条（`fill: false`、`strokeWidth > 0`）保持 7 元组 `board["tracks"]` 兼容并额外记录 `board["thermal_spoke_indices"]`（`apply_drop_ad` 同步重映射索引），`iter_merged_primitives` 标注 `kind: "thermal_spoke"`，使 `net_audit` 在保留其完整电气连通性（不产生虚假 `DEAD_COPPER_ISLAND`/`DEAD_END_VIA`）的同时跳过 `DUPLICATE_SEGMENT`/`WIDTH_BULGE`/`ACUTE_JUNCTION`/`NON_45_SEGMENT`/`TINY_SEG`/`OBLIQUE_PAD_EXIT`/`PAD_ACUTE_NOTCH` 伪缺陷。
- `_geom.py` 的 `POWER_OR_GND_NET_RE` 增补三项跨板修正：① 排除 `ADC` 后缀（如 `*_12V_ADC`、`*_5V_ADC`、`*_VBUS_ADC` 等采样信号返回 `False`，保留 `AGND_ADC` 返回 `True`）并补齐 `HVGND`；② 精确识别保护大地与机壳屏蔽网（`^PE$`、`^FG$` 与含 `SHIELD` 词元的网络，严格排除 `PE\d+` 端口引脚如 `PE2..PE6` 及裸 `PE_` 前缀），避免合法多锚点机壳保护环在 `fab-check` 中误报 `REDUNDANT_TRACE_LOOP` 或霸占 `detour-audit` 排行；③ 合并前缀字符与小数电压分支为 `[ADPM+-]?\d+(?:\.\d+)?V\d*`，准确识别带域前缀的小数电压电源轨（如 `A3.3V`、`D3.3V`、`P3.3V`、`M1.8V` 及域前缀组合）供 `detour-audit --skip-power` 自动跳过，同时完整保留 `*_EN`/`*_PG`/`*_SW`/`*_ADC` 等控制与采样网排除语义。
- `diff-check` 自动差分对识别（`auto_detect_diff_pairs`）增补 RS-485 `A`/`B` 后缀配对正则（支持 `RS485_A/B`、`RS-485-A/B`、`*_485_A/B`、`485A/485B` 及带通道号变体，严格排除普通 `CH_A/CH_B`、`ENC_A/ENC_B`、`UART_A/UART_B`）。
- `diff-check` 自动差分对识别（`auto_detect_diff_pairs`）与持续松耦合判定增补两项跨板修正：① 新增受限中缀 `+/-` 正则（匹配已知差分词干如 `D`/`I`/`TX`/`RX`/`CLK`/`DAT`/`IN`/`OUT`/`AIN`/`CAN`/`LVDS`/`HDMI`/`ETH`/`MDI`/`USB`/`SENSE`/`CH`/`SIG` 的中缀 `+`/`-` 配对，严格保留 `_NON_SIGNAL_NET_RE` 及电压/电源后缀排除，绝不误配 `+3V3/-3V3`、`+5V/-5V`、`+12V/-12V`、`+5V_A/-5V_A`、`V+A/V-A` 或 `VIN` 轨）；② 当 `breakout_mask_mode != "full"` 且 `raw_masked_sample_count == 0`（即 100% 共层路径完全落入不可变宽节距端点扇出走廊内）时，保留全部缩窄/未遮罩耦合间距统计信息供查阅，但不再强制发射虚假 `sustained_median` `DIFF_DECOUPLED`（真实中段外鼓 `localized_excursion` 与全遮罩有效样本 `raw_masked_sample_count > 0` 的持续松耦合检测均保持严格有效）。
- `diff-check` 新增三项跨板通用增强：① **引脚后缀中缀差分与结构化 Type-C 对自动配对**：支持带下划线引脚后缀的唯一词干配对（如 `<STEM>+_<PIN_A> / <STEM>-_<PIN_B>`，同时支持同后缀前导下划线写法，严格限定唯一 1:1 词干且受 `_NON_SIGNAL_NET_RE` 与 `_INFIX_PWR_SFX_RE` 守卫排除电源轨及歧义多对词干），并在 Type-C 插座满足 `A6 == B6` 且 `A7 == B7` 的非电源信号结构时自动识别其 `D+/D-` 配对（严格排除 BGA/IC 封装以免网格脚号误配）；② **无字面 `TYPE-C`/`USB-C` 标识的数字脚号 Type-C 插座结构识别**：封装名含 `USB`、总焊盘数 `≥ 10` 且具备 `≥ 2` 组双脚重复的非电源/非地/非屏蔽/非匿名信号网时，统一视为 Type-C 插座并纳入正反双面偏斜/`CROSS_FACE_USB_LAUNCH` 与 `TYPEC_VIA_IN_SHELL` 检查（不硬编码特定厂商封装名，严格排除 USB-A/Micro-USB 及非 USB IC）；③ **非共享终端支路总铜长失配诊断（`DIFF_UNMATCHED_BRANCH_SKEW`）**：对非 Type-C、非电源差分对额外输出 `total_length_delta_mm`，当共享端点 `end_to_end` 路径看似已对齐（`|e2e_skew| ≤ skew_med_mm`）而存在非共享终端器件支路且 `|total_length_p_mm - total_length_n_mm| > skew_high_mm` 时，按阈值发射 `MEDIUM` / `HIGH`（`> max(2 × skew_high_mm, 1.0 mm)`）级 `DIFF_UNMATCHED_BRANCH_SKEW` 诊断并列示 `unshared_refs_p`/`unshared_refs_n`。
- `diff-check` 自动差分对识别（`auto_detect_diff_pairs`）Pass 3 现已同时支持传统 `A6==B6 & A7==B7` 与经 `_is_typec_receptacle` 结构识别的**数字脚号 Type-C 双排重复对（允许匿名 `$...` 差分网，同时排除电源/地/屏蔽/晶振网、已配对连接器及大跨距外侧重复供电脚 `span > 4.0 mm` / `pair_cost > 3.0 mm`）**，并无缝衔接 `_extend_via_series_passives` 级联识别串阻后侧主控端差分对。交付前还应将 `board["arcs"]` 统一规范化为标准 `list` 元组格式 `[layer, net, cx, cy, r, sa, ea, w]`，并将 `board["regions"]` 统一写为规范 4 元组 `[layer, net, outer, holes]`（字典形式顶点键仅识别 `"pts"`）。
- `diff-check`、`audit` 与 `stackup-audit` 新增三项跨板通用修正：① **电源轨正负后缀排除（`diff_pair._NON_SIGNAL_NET_RE`）**：电源轨正则分支补全末尾 `[+-]?`（及 `^PWR(?:[+-]|_|$)`）并在自动配对首轮与 `_pair_candidates` 统一执行守卫，排除成对电源轨（如 `VIN+/VIN-`、`VOUT+/VOUT-`、`VBAT+/VBAT-`、`VBUS+/VBUS-`、`VCC+/VCC-`、`VDD+/VDD-`、`PWR+/PWR-`）及其经串联无源分压网络级联的误报，同时完整保留全部真实 `±` 差分信号对；② **非并联桥接/发射双孔分离（`net_audit.ASYMMETRIC_DUAL_VIA`）**：第 4b 节仅在两颗近邻同网过孔钻孔跨层完全一致且在每个活跃连接层均处于同一同层连通铜分量时才视为并联冗余双孔簇，避免把双面连接器桥接孔与相邻独立发射孔误判为单侧悬出（不放松第 4a 节断连检查与真实并联双孔检出）；③ **`stackup-audit` 扩展 `90 Ω` 差分与非对称内层带状线参考**：`reference_impedance_guidance` 保持全部旧字段兼容，新增外层 `90 Ω` 差分微带推荐（`outer_diff_90ohm_microstrip`）及各内层 `50 Ω` 单端 / `90 Ω` 差分非对称带状线参考（`inner_layers`，复用 `calc_diff_stripline_zdiff`），并在 `core > 2.5 × prepreg` 的非对称叠层上输出非致命 `info` 提示 `ASYMMETRIC_INNER_REFERENCE_NOTICE`（量化缺失近距外层参考地导致的 `Zdiff` 跳变风险）。
- `audit` 的 `_is_pofv_exempt_pad` 同步修正三项跨板散热焊盘豁免口径：① `_THERMAL_IC_RE`/`_IC_PIN_COUNT_RE` 扩展支持 `USIP`/`SIP`/`SIL`（带词界防护，绝不误配 `SILK`/`SILICON`），且 `_IC_PIN_COUNT_RE` 跳过尺寸前缀封装（如 `DFNxxxx-N`/`PDFNxxxx-N`/`WDFNxxxx-N`/`UDFNxxxx-N`）中的 3–4 位外形尺寸词元以提取真实脚数 `N`，使 `DEAD_END_VIA` 与 `VIA_IN_PAD_NON_POFV` 对齐；② 对热焊盘 IC 封装上显式 `-EP` 或 `pin > pin_count` 的散热焊盘，在保留 `min(w, h) >= 1.2 mm` 兼容性前提下新增 `min(w, h) >= 0.90 mm && area >= 1.50 mm²` 紧凑功率模块散热盘豁免（仍严拦小信号脚与 `< 1.50 mm²` 窄脚）；③ 对多脚模块/IC（唯一脚数 `≥ 5`）上重复同 `(ref, pin)` 的贴片 `GND` 散热子焊盘阵列（`count >= 4` 且总面积 `≥ 4.0 mm²`）予以豁免，并严格排除 `_FREE_*` 合成自由手焊盘、分立无源件与连接器（保持 `R0805`/`0402`/离散 SMD 盘内钻孔与啃边孔全部维持 `HIGH`）。
- `easyeda` 解析器、`detour-audit` CLI 与 `hv-check` 新增三项跨板修正：① **板级 `LAYER_MULTI`（`12`）无网实心非圆 `FILL` 自动解码为铣槽**：`R`（含旋转与圆角）、`POLY` 与 `POLY+ARC` 经 `decode_single_polygon()` 按与 `outline` 一致的圆弧离散精度写入 `board["cutouts"]`（并经 `_dedupe_outline_and_cutouts()` 对外框和第 11 层既有铣槽去重，圆形仍写入 `npth_holes`），使 `cutout-check` 与 `hv-check` 无需手工传 `--slots` 即可自动识别隔离槽；封装级非圆 `LAYER_MULTI` `FILL`（多为沉板接插件开口）暂不盲并入 `board["cutouts"]` 以免对跨边口袋误报焊盘距错；② **`detour-audit` CLI `--skip-nets` 默认改为 `None`**：复用 `net_audit.py` 的 `is_gnd_plane_net()` 自动排除全部独立/分域参考地平面（如 `GND`/`SGND`/`AGND`/`DGND`/`PGND`/`HVGND`/`GND_EARTH` 等），同时完整保留显式 `--skip-nets ...` 覆盖（含空 `--skip-nets` 全量检查），并将 CLI `gnd_vias_excluded` 回退判定同步改为 `is_gnd_plane_net()`；③ **`hv-check` 多地兜底告警、紧凑违例去重与浮地驱动域支持**：未传 `lv_nets` 且存在 `≥ 2` 个地平面网（或含非高压地网且 `max_hv >= 150 V`）时，输出结构化警告 `UNCONFIGURED_LV_NETS_FALLBACK` 提醒显式划分电压域，并默认按 `(sorted(net_a, net_b), layer, kind)` 保留最差违例（附 `pair_violation_count`、`raw_violation_count`、`grouped_violation_count` 与 `violations_deduped`，保留完整精确 `ok`/`min_clearance_mm`/`min_creepage_mm`，支持 `--verbose` 展开全量或 `--dedupe-pairs` 强制分组）；`--hv-config` 另支持可选 `floating_groups`（兼容别名 `same_domain_pairs`），豁免开关参考节点与其自身浮地自举/高边栅驱网之间的同域告警（输出 `suppressed_floating_pair_count`），同时严格保留全部跨电压域真实违例。
- `diff-check` 另新增两项跨板通用加固：① `_NON_SIGNAL_NET_RE` 扩展背光/直流电源词干与正负后缀后的可选通道后缀守卫（排除含 `LED` 及带 `_<BANK>`/`_<NUM>` 后缀的正负直流供电轨自动配对，保留全部显式 `--pair` 与真实高速差分对）；② 多层板（`≥ 4` 层且存在地域过孔）差分换层同域回流地孔邻近距离审计（`return_via_max_mm` / `--return-via-max-mm`，默认 `1.50 mm`，`<= 0` 关闭；仅检查在 `≥ 2` 铜层有实铜连接的换层过孔，超 `1.50 mm` 报 `MEDIUM`、超 `3.00 mm` 报 `HIGH` 级 `DIFF_RETURN_VIA_MISSING`，并在 `thresholds` 与各对报告记录 `return_via_max_dist_mm`/`return_via_missing_count`；回流地网正则 `_RETURN_GND_NET_RE` 同步识别无下划线 `EGND`/`FGND`/`MGND` 隔离/机壳地别名）。
- **自审归因与参数披露纪律**：交付报告中涉及违例位号、网络、图元 ID、坐标与实测净距的每一项归因，必须严格直接取自工具原始 JSON 输出（严禁凭印象归因到相邻器件或旧快照）；凡使用手动 `--pair`（或自定义豁免/`--skip-nets`/`--allow-pofv`）参数的检查结果，必须在自审报告中显式披露所传完整参数，不得与 `--auto` 默认结果混为一谈。
- `stackup-audit --check-trace` 同时支持重复参数（`--check-trace A --check-trace B`）与单参数多值（`--check-trace A B`）累加校验，不再互相覆盖；`clearance-check` 终端摘要在截断前 20 条违例时显式输出 `violations_total` 与 `violations_omitted_count`；`clearance-check` / `detour-audit` / `fab-check` / `audit` 均接受可选空操作 `--json` 兼容标志。`easyeda` 解析器已同步提取器件 `Designator` 属性标签（`comp["designator_label"]`）与顶/底丝印自由文本（`board["silk_texts"]`），配合 `pcbtwin silk-audit` 在导出 Gerber 前即可离线闭环底层双镜像反字、压盘与高密阻容位号归属歧义检查。`is_component_dnp` 与 `gerber-audit --board-json --strip-paste-dnp` 已统一识别 `*_DNP` / `*_DNI` / `*_DNS` / `*_NOFIT` 位号后缀（覆盖 `GTP`/`GBP` 双面剥膏），同时自动比对 `board.json` 过孔与 `.DRL` 电镀钻孔同步性（检出过期快照失步即发 `BOARD_GERBER_DESYNC` 告警，防止旧快照叠新光绘产生伪短路误判）；`pcbtwin mech-fit --fastener-json` 支持离线核验整机刚性主紧固件总账漂移（`FASTENER_TOTAL_DRIFT`）、胶粘泡棉/垫片混入主账（`FASTENER_CONSUMABLE_IN_PRIMARY`）、未建模壳体螺柱幽灵安装耳（`FASTENER_UNMODELED_BOSS`）、公制螺纹有效吃牙圈数（`FASTENER_INSUFFICIENT_ENGAGEMENT`）、尼龙防松螺母露牙（`FASTENER_NYLOC_UNDER_PROTRUSION`）及受限套筒外径碰撞（`FASTENER_TOOL_ENVELOPE_COLLISION`）。考场禁止使用任何寻路或自动接地功能。
