# pcb-design：给 AI 编程助手用的 PCB 设计技能

[中文](#中文) · [English](#english)

## 中文

这是一份给 AI 编程助手（Claude Code、Codex 等支持 Agent Skills 的工具）用的 **PCB 硬件设计技能**。它让 AI 像硬件工程师那样做事：先弄清电路用途和约束，再布局、布线，最后用实际设计数据和图去判断结果，而不是"连上了、DRC 为 0 就算完成"。

覆盖从需求、选型、原理图，到布局、布线、逐网复核、覆铜、整板签核和制造交付的全过程。不绑定芯片、板型、电脑路径或 EDA 软件；Altium Designer、KiCad、嘉立创 EDA 等都可以用，具体操作走当前环境里实际可用的接口。

### 里面有什么

| 目录 | 内容 |
|---|---|
| `SKILL.md` | 入口：硬规则（逐步写入、每步回读、看图复查、工程取舍自己做……）和按任务读哪份参考 |
| `references/` | 工作方法：全项目阶段工作流、原理图、布局、布线、按资深工程师方式找根因、验证与收尾签核、传感器方向核对、EDA 工具使用（含 Altium 脚本接口的坑） |
| `playbook/` | 经验手册：S0–S12 流程、电路识别、19 张电路卡片（MCU、降压、LDO、USB、以太网、CAN/485、晶振、板对板连接器扇出、细间距芯片扇出……）、布局 / 走线 / 并排线 / 层与过孔模式表、反例清单、读板学习记录 |
| `scripts/` | 辅助检查脚本：阶段清单、布局检查、走线风格筛查、网表 / 走线差异对比、复查记录对账（只做线索，合格与否靠看图） |
| `templates/` | 项目档案和阶段清单模板 |
| `agents/` | Codex 界面配置 |

经验手册里每条经验带编号（如 `BUS-03`、`C-MCU-05`），写明条件、做法、理由、例外、证据和状态（用户硬规则 / 已确认 / 候选）。证据来自实际板子：作者自己设计并打过样的板（已匿名为"板A、板B……"）、质量好的公开板、开源广场下载的板，按可信度分级计数。

### 安装

把整个目录放到你的 AI 工具的技能目录里，目录名用 `pcb-design`：

```bash
# Claude Code（个人技能）
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.claude/skills/pcb-design

# Codex
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.codex/skills/pcb-design
```

装好后，对话里提到 PCB 布局、布线、原理图审查、发板前检查等任务时会自动用上；也可以直接说"用 pcb-design 技能……"。

检查脚本需要 Python 3.10+，自带测试：

```bash
cd ~/.claude/skills/pcb-design
python -m pytest -q scripts
```

### 使用时要知道的

- 正文是中文。AI 用别的语言回答时同样能读。
- 本技能给的是方法和经验，不是某块板的参数。线宽、间距、过孔、叠层、工艺都按你当前项目和板厂定；手册里出现的数字是证据，不是默认值。
- 技能里的硬规则有明确立场：逐步写入并回读、不一次性灌入整板、GND 默认留给用户、用户没要求不跑 DRC、"连通 + DRC 0 + 脚本 0"都不算完成。不同意的地方可以按你的流程改。
- AI 做出的设计仍然要由人检查。本技能不保证任何 PCB 的电气、热、EMI、制造或认证结果。

### 许可和致谢

MIT 许可，见 [`LICENSE`](LICENSE)。

本技能从 [daishuge/pcb-skill](https://github.com/daishuge/pcb-skill)（MIT）改编而来，保留其原版权声明。其他参考资料见 [`references/sources.md`](references/sources.md)，各自保留原许可。

欢迎提 issue 和 PR：发现某条经验不对、缺了某类电路的卡片、或者有好板子可以作为证据，都可以补进来。

---

## English

**pcb-design** is a skill for AI coding agents (Claude Code, Codex, and other tools that support Agent Skills) that do **PCB hardware design**. It makes the agent work like a hardware engineer: understand what the circuit is for and its constraints first, then place and route, and judge the result from the actual design data and images, not from "it connects and DRC is 0".

It covers the whole flow: requirements, part selection, schematic, placement, routing, net-by-net review, copper pours, board sign-off and manufacturing hand-off. It is not tied to any chip, board, machine path or EDA tool; Altium Designer, KiCad, EasyEDA and others work through whatever interface is available in your environment.

### Contents

| Path | What it is |
|---|---|
| `SKILL.md` | Entry point: hard rules (small writes with readback, visual review, make engineering trade-offs yourself, …) and which reference to read for each task |
| `references/` | Methods: project stage workflow, schematic, placement, routing, root-cause review, verification and sign-off, sensor orientation check, EDA tool usage (including Altium scripting pitfalls) |
| `playbook/` | Experience handbook: S0–S12 flow, circuit recognition, 19 circuit cards (MCU, buck, LDO, USB, Ethernet, CAN/485, crystal, board-to-board connector fan-out, fine-pitch fan-out, …), placement / routing / parallel-bus / layer-and-via pattern tables, anti-patterns, board-reading records |
| `scripts/` | Helper checks: stage checklist, placement check, routing-style screening, netlist / routing diff, review-record reconciliation (hints only; pass/fail is decided by looking at the board) |
| `templates/` | Project profile and stage checklist templates |
| `agents/` | Codex UI config |

Every handbook entry has an ID (e.g. `BUS-03`, `C-MCU-05`) with condition, action, reason, exceptions, evidence and status (user hard rule / confirmed / candidate). Evidence comes from real boards: the author's own fabricated boards (anonymised as "板A, 板B, …"), good public designs, and downloaded open-hardware boards, weighted by credibility.

### Install

Put the whole folder into your agent's skills directory, named `pcb-design`:

```bash
# Claude Code (personal skills)
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.claude/skills/pcb-design

# Codex
git clone https://github.com/LuweiLiao/pcb-design-skill.git ~/.codex/skills/pcb-design
```

The agent picks it up for PCB layout, routing, schematic review or pre-fab checks; you can also ask for it by name ("use the pcb-design skill to …").

The helper scripts need Python 3.10+ and come with tests:

```bash
cd ~/.claude/skills/pcb-design
python -m pytest -q scripts
```

### Notes

- The text is in Chinese. Agents answering in other languages can still read and apply it.
- It provides methods and experience, not parameters for a specific board. Track width, clearance, vias, stack-up and process come from your project and fab; numbers in the handbook are evidence, not defaults.
- The hard rules are opinionated: write in small steps and read back, never dump a whole board at once, leave GND to the user by default, do not run DRC unless asked, and "connected + DRC 0 + script 0" is not "done". Adapt them to your own flow.
- A human still has to review the design. This skill does not guarantee the electrical, thermal, EMI, manufacturing or certification result of any PCB.

### License and credits

MIT, see [`LICENSE`](LICENSE).

Adapted from [daishuge/pcb-skill](https://github.com/daishuge/pcb-skill) (MIT); the original copyright notice is kept. Other references are listed in [`references/sources.md`](references/sources.md) and keep their own licenses.

Issues and PRs are welcome: wrong rules, missing circuit cards, or good boards that can serve as evidence.
