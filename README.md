# pcb-design：给 AI 编程助手用的完整 PCB 硬件设计技能

[中文](#中文) · [English](#english)

## 中文

这是一份给 AI 编程助手（Claude Code、Codex、Antigravity 等支持 Agent Skills 的工具）用的**唯一完整 PCB 硬件设计技能**。它让 AI 像资深硬件工程师那样工作：先弄清电路用途、芯片手册与电气/机械约束，再做层预算与分区布局，再逐束参数化手画布线、实心铜皮精修与逐网显微镜级视觉复核，而不是"连上了、DRC 为 0 就算完成"。

覆盖从需求、选型、原理图、器件库治理、布局、数字孪生协同布线（`pcbtwin`）、实心铜皮工艺、逐网复核、机电 3D/减震/CNC 到整板签核和制造交付的全过程。不绑定芯片、板型、电脑路径或 EDA 软件，统一整合了 **Altium Designer、KiCad（阶段门与警告账本）、嘉立创 EDA Pro（EasyEDA Pro）与离线数字孪生** 的实战做法和避坑清单。

### 里面有什么

| 目录 | 内容 |
|---|---|
| `SKILL.md` | 总入口：核心硬规则（单脑写铜禁按层切片、禁自动寻路出交付铜、实心 `Region` 电源换层与 `C1` 渐变、逐步写入回读、逐网看图、GND 默认归用户……）与按任务路由表 |
| `references/` | 全流程工程方法与跨 EDA 落地指南：全项目十阶段工作流、原理图与网表排雷、布局与真 3D 实体/减震防撞、布线与实心铜皮、十年工程师根因治理、六级证据分层与多板签核、传感器方向核对、**历史演进脉络与全量踩坑档案（`history-and-pitfalls.md`）**，以及 **`eda-altium.md` / `eda-pcbtwin.md` / `eda-kicad.md` / `eda-easyeda-pro.md`** 四大平台避坑手册 |
| `playbook/` | 实证经验手册：S0–S12 流程、电路识别、**22 张电路卡片**（MCU、降压、LDO、USB、以太网、CAN/485、晶振、板对板/细间距扇出、**高压隔离、旋变解码、差分线缆驱动**……）、布局 / 走线（含 `RT-17`~`RT-19`）/ 并排线 / 层与过孔（含 `LV-14`~`LV-16`）模式表、**31 条反例清单（`AP-01`~`AP-31`）** 与读板学习记录 |
| `scripts/` | 辅助检查脚本：阶段清单、布局检查、走线风格筛查、网表 / 走线差异对比、复查记录对账（只做线索，合格与否靠看图） |
| `templates/` | 项目档案和阶段清单模板 |
| `agents/` | Codex 界面配置 |

经验手册里每条经验带编号（如 `BUS-03`、`RT-17`、`LV-14`、`AP-24`、`C-HV-01`），写明条件、做法、理由、例外、证据和状态（用户硬规则 / 已确认 / 候选）。证据来自多代真实板卡：作者自己设计并打样/实飞的板（已匿名为"板A、板B……"）、质量好的公开板与开源广场下载的板，按可信度分级计数。

### 安装

把整个目录放到你的 AI 工具的技能目录里，目录名用 `pcb-design`（多端共用建议只留一份实体，其余用软链指向同一目录避免重复）：

```bash
# Claude Code（实体源）
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.claude/skills/pcb-design

# Codex（或软链到 ~/.claude/skills/pcb-design）
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.codex/skills/pcb-design

# Antigravity（或软链到 ~/.claude/skills/pcb-design）
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.gemini/config/skills/pcb-design
```

装好后，对话里提到原理图审查、PCB 布局、数字孪生布线、Altium/KiCad/EasyEDA 操作或发板前签核时会自动启用；也可以直接说"用 pcb-design 技能……"。

检查脚本需要 Python 3.10+，自带测试：

```bash
cd ~/.claude/skills/pcb-design
python -m pytest -q scripts
```

### 使用时要知道的

- 正文是中文。AI 用别的语言回答时同样能读。
- 本技能给的是方法和经验，不是某块板的参数。线宽、间距、过孔、叠层、工艺都按你当前项目和板厂定；手册里出现的数字是证据，不是默认值。
- 技能里的硬规则有明确立场：单脑统筹写铜（禁按层切片并行）、禁自动寻路出交付铜皮、逐步写入并回读、GND 默认留给用户（KiCad 第 8 阶段 `gnd_stitch` 或明确授权收官例外）、用户没要求不跑 DRC、"ERC/DRC 0 + 飞线 0 + 脚本 0"都不算完成。不同意的地方可以按你的流程改。
- AI 做出的设计仍然要由人检查。本技能不保证任何 PCB 的电气、热、EMI、制造或认证结果。

### 许可和致谢

MIT 许可，见 [`LICENSE`](LICENSE)。

本技能从 [daishuge/pcb-skill](https://github.com/daishuge/pcb-skill)（MIT）改编而来，保留其原版权声明；嘉立创 EDA Pro 章节参考了 [zhoushoujianwork/easyeda-agent](https://github.com/zhoushoujianwork/easyeda-agent)（MIT）。其他参考资料见 [`references/sources.md`](references/sources.md)，各自保留原许可。

欢迎提 issue 和 PR：发现某条经验不对、缺了某类电路的卡片、或者有好板子可以作为证据，都可以补进来。

---

## English

**pcb-design** is a unified, all-in-one **PCB hardware engineering skill** for AI coding agents (Claude Code, Codex, Antigravity, and other Agent Skills-compatible tools). It guides the agent to work like a senior hardware engineer: verify datasheets, circuits and constraints first, establish layer budgets and floorplans, route bundles parametrically by hand with solid copper transitions, and judge results visually net-by-net — never mistaking "connected and DRC = 0" for "done".

It spans requirements, part selection, schematic & netlist audit, library hygiene, placement, 3D/mechanical clearance, digital-twin interactive routing (`pcbtwin`), solid-region power craft, multi-board sign-off and manufacturing hand-off. It unifies practical guides and pitfall playbooks for **Altium Designer, KiCad (stage gates & warning ledger), EasyEDA Pro, and offline digital twins** inside one single skill with zero duplication.

### Contents

| Path | What it is |
|---|---|
| `SKILL.md` | Entry point: core hard rules (single-brain copper routing, no grid auto-router copper, solid `Region` power transitions + `C1` tapers, small writes with readback, net-by-net visual review, GND reserved for the user by default, …) and task routing table |
| `references/` | Methods & cross-EDA guides: 10-stage workflow, schematic/netlist audit, placement & true-3D/vibration/CNC clearance, routing & solid copper craft, root-cause review, 6-tier evidence & multi-board sign-off, sensor orientation check, **evolution timeline & full pitfall archive (`history-and-pitfalls.md`)**, plus **`eda-altium.md` / `eda-pcbtwin.md` / `eda-kicad.md` / `eda-easyeda-pro.md`** |
| `playbook/` | Evidence-backed handbook: S0–S12 flow, circuit recognition, **22 circuit cards** (MCU, buck, LDO, USB, Ethernet, CAN/485, crystal, B2B/fine-pitch fan-out, **high-voltage isolation, resolver decoding, RS-422 differential cable drivers**, …), placement / routing (`RT-01`–`RT-19`) / parallel-bus / layer-and-via (`LV-01`–`LV-16`) tables, **31 anti-patterns (`AP-01`–`AP-31`)**, and board-reading records |
| `scripts/` | Helper checks: stage checklist, placement check, routing-style screening, netlist / routing diff, review-record reconciliation (hints only; pass/fail is decided visually) |
| `templates/` | Project profile and stage checklist templates |
| `agents/` | Codex UI config |

Every handbook entry carries an ID (e.g. `BUS-03`, `RT-17`, `LV-14`, `AP-24`, `C-HV-01`) with condition, action, reason, exceptions, evidence and status (user hard rule / confirmed / candidate). Evidence comes from real fabricated boards (anonymised as "板A, 板B, …"), quality public designs, and open-hardware boards, weighted by credibility.

### Install

Clone into your agent's skills directory as `pcb-design` (if using multiple clients, keep one canonical copy and symlink the others to avoid duplicates):

```bash
# Claude Code (canonical source)
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.claude/skills/pcb-design

# Codex (or symlink to ~/.claude/skills/pcb-design)
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.codex/skills/pcb-design

# Antigravity (or symlink to ~/.claude/skills/pcb-design)
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.gemini/config/skills/pcb-design
```

The helper scripts require Python 3.10+ and include unit tests:

```bash
cd ~/.claude/skills/pcb-design
python -m pytest -q scripts
```

### License and credits

MIT, see [`LICENSE`](LICENSE).

Adapted from [daishuge/pcb-skill](https://github.com/daishuge/pcb-skill) (MIT); the EasyEDA Pro guide references [zhoushoujianwork/easyeda-agent](https://github.com/zhoushoujianwork/easyeda-agent) (MIT). Other references are listed in [`references/sources.md`](references/sources.md) and keep their own licenses.

Issues and PRs are welcome.
