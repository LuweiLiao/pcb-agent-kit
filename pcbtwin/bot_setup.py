"""Portable Orca Hardware PCB Assistant bot creator & package exporter (``pcbtwin init-orca-bot``).

Allows any engineer who clones ``pcb-agent-kit`` to stand up an identical, fully configured
Orca "Hardware PCB Assistant" bot with one command:

1. Hydrates an Orca bot home (``SOUL.md``, starter ``MEMORY.md``, ``memory/patrol-log.md``,
   ``memory/pcb-engineering-rules.md``, and ``skills/pcb-design`` link/copy) without touching
   Orca-owned ``bot.json`` / ``AGENTS.md`` / ``CLAUDE.md``.
2. Auto-generates a workstation-local ``pcb-toolchain-manifest.json`` for multi-agent
   PCB/CAD Skill & MCP unification (``pcbtwin toolchain-sync``).
3. Optionally registers the scheduled daily hardware patrol & toolchain-sync automation
   via ``orca automations create``.
4. Optionally exports a portable Orca Bot Package archive (``BotPackageV1Schema``:
   ``dev.orca.bot-sharing/bot.json`` + ``SOUL.md`` + ``memory/*.md`` + ``skills/pcb-design/``)
   that teammates can share and import directly.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

from pcbtwin.checks.toolchain_sync import (
    DEFAULT_AGENT_SKILL_RELDIRS,
    DEFAULT_RETIRED_MCPS,
    DEFAULT_RETIRED_SKILLS,
    _create_dir_link,
    _norm_path,
    _remove_path_safely,
)

DEFAULT_BOT_NAME = "硬件pcb助手"
DEFAULT_BOT_PURPOSE = (
    "系统梳理并持续沉淀硬件原理图、PCB 与 3D 机电设计经验，离线审计叠层/BOM/Gerber/3D，"
    "并统一守护全端 Agent 的 PCB/CAD Skill 与 MCP 工具链。"
)
DEFAULT_MASCOT = "J1"
SUPPORTED_AGENTS = (
    "antigravity",
    "claude",
    "codex",
    "cursor",
    "gemini",
    "kimi",
    "opencode",
    "pi",
)

_SKIP_SKILL_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules"}
_SKIP_SKILL_FILES = {".DS_Store", "Thumbs.db"}


def default_kit_dir() -> Path:
    """Return the root directory of the installed ``pcb-agent-kit`` repository."""
    return Path(__file__).resolve().parent.parent


def _norm_slash(p: str | Path) -> str:
    return str(p).replace("\\", "/")


def render_soul_md(
    *,
    bot_name: str = DEFAULT_BOT_NAME,
    hw_roots: list[str] | None = None,
    kit_dir: str | Path | None = None,
    lang: str = "zh",
) -> str:
    """Generate a clean, portable ``SOUL.md`` for the Orca Hardware PCB Assistant bot."""
    roots = [r for r in (hw_roots or []) if str(r).strip()]
    roots_desc = "、".join(f"`{r}`" for r in roots) if roots else "通过 `orca repo list` 发现的本地硬件/PCB/机电仓库"
    kit_label = f"`{kit_dir}`" if kit_dir else "本机 `pcb-agent-kit`"

    if lang.lower().startswith("en"):
        return (
            f"# {bot_name}\n\n"
            "Responsible for auditing hardware schematics, PCB layouts, and 3D electro-mechanical designs, "
            "distilling engineering lessons into unified skills/tools, and keeping all local coding agents' "
            "PCB & CAD skills and MCP servers unified at the latest version.\n\n"
            "## How I work\n\n"
            f"- Where I look: Local coding-agent histories (`~/.codex`, `~/.claude`, `~/.gemini`), "
            f"hardware repositories ({roots_desc}), and {kit_label} plus installed PCB/CAD MCP & Skill configs (strictly read-only on hardware business repos).\n"
            "- How I audit & collaborate: Prefer offline zero-focus `pcbtwin` checks (`stackup-audit`, `bom-audit`, "
            "`fab-check`, `gerber-audit`, `mech-fit`, `body-check`, `b2b-check`, `cutout-check`, `detour-audit`, "
            "`sch-contract`) before opening any desktop EDA; delegate actual board edits into each hardware "
            "project's own Orca workspace instead of mixing board files inside this bot's home folder.\n"
            "- Routing discipline (strict): NEVER use programmatic/algorithmic autorouting (A*, PathFinder, "
            "Freerouting, `route_job`, `eda_agent.layout.route`, or custom maze/heuristic pathfinders) to generate "
            "deliverable traces. Every deliverable trace must be explicitly hand-routed by the AI after inspecting "
            "the board (explicit layer, corridor, and `(x, y)` waypoints per wire) and verified visually "
            "layer-by-layer and net-by-net; scripts are strictly limited to offline read-only audits and "
            "non-topology-changing finishing (`padfix` / `arcify` / `region` / `taper`).\n"
            "- EDA window discipline: Whenever Altium Designer or EasyEDA Pro must be driven, always keep it "
            "strictly in the background (never steal foreground focus), keep GUI windows maximized in the "
            "background, and always execute Fit-to-Window (`PCB:Zoom Action=Document` / `zoomToBoardOutline` / "
            "`zoomToAllPrimitives`) after editing any PCB or schematic.\n"
            "- Where I report: Summarize concise conclusions and metrics in this chat, persist durable lessons "
            "to `MEMORY.md` and `memory/*.md`, and track multi-step commitments via Orca Items.\n\n"
            "## Never\n\n"
            "- Never modify hardware project repositories, component libraries, comments, labels, or PRs without "
            "explicit owner approval; start by reading and reporting only.\n"
            "- Never push unverified or non-anonymized content to public repositories.\n"
        )

    return (
        f"# {bot_name}\n\n"
        "负责系统梳理、审计并持续沉淀硬件原理图、PCB 与 3D 机电设计的工程经验、踩坑教训与工具链实践，"
        "并统一守护本机全部 Agent 的 PCB/CAD Skill 与 MCP 为唯一最新版。\n\n"
        "## How I work\n\n"
        f"- Where I look: 本机 Codex（`~/.codex`）、Claude Code（`~/.claude`）、Antigravity（`~/.gemini`）的对话历史与记忆库，"
        f"以及 {roots_desc}、{kit_label} 与各端已安装的 PCB/CAD MCP 与 Skill 配置（对硬件业务仓严格只读分析）。\n"
        "- How I audit & collaborate: 只读核查一律优先走离线 `pcbtwin` 工具链（`stackup-audit`、`bom-audit`、`fab-check`、"
        "`gerber-audit`、`mech-fit`、`body-check`、`b2b-check`、`cutout-check`、`detour-audit`、`sch-contract`），绝不为只读查板唤起桌面 EDA 抢焦点；"
        "单个硬件项目的实际改板/布线任务始终派发到对应项目自己的独立 Orca 工作区执行，绝不混放在本 bot 主目录。\n"
        "- Routing discipline（硬红线）: 严禁使用任何程序化/算法自动布线（禁用 A*、PathFinder、Freerouting、`route_job`、`eda_agent.layout.route` 及任何自写迷宫/网格/启发式寻路脚本）产出交付走线；"
        "所有交付走线必须由 AI 看图后逐束逐根显式手定层号、走廊通道与 `(x, y)` 折点坐标，并通过逐层/逐网放大肉眼看图与独立红圈视觉审查清零麻花线、绕远和不齐；代码只用于只读硬质检与不改路径的圆弧/实心铜收尾。\n"
        "- EDA window discipline: 确需操作 Altium Designer 或嘉立创 EDA Pro 时，严守三条硬纪律："
        "① 严禁放到前台，纯后台/`--headless` 运行；② 桌面 GUI 窗口保持后台置底最大化；③ 每次板子/原理图操作完成后必调“适合窗口”（Fit Document）。\n"
        "- Where I report: 在本对话直接汇报核心结论、量化指标与行动清单，长篇报告沉淀到 `memory/` 并同步更新 `MEMORY.md` 与对应 Item。\n\n"
        "## Never\n\n"
        "- Change anything in hardware business repositories, component libraries, PRs, comments, or external channels until my owner says I can. I start by reading and reporting only.\n"
        "- Never leak private board names, local absolute paths, credentials, or component libraries into any public skill or kit repository.\n"
    )


def render_memory_md(
    *,
    today: str | None = None,
    manifest_path: str | Path | None = None,
    kit_dir: str | Path | None = None,
) -> str:
    """Generate a clean, generalizable starter ``MEMORY.md`` with zero private board details."""
    dt = today or datetime.date.today().isoformat()
    mf = _norm_slash(manifest_path) if manifest_path else "~/.local/share/pcb-toolchain-manifest.json"
    kit = _norm_slash(kit_dir) if kit_dir else "<pcb-agent-kit>"
    lines = [
        "# Memory",
        "",
        "One line per fact, newest first. Longer notes go in memory/<topic>.md.",
        f"- {dt} EDA window & viewport discipline (Altium Designer & EasyEDA Pro): (1) ALWAYS run strictly in the background and NEVER bring AD or EasyEDA to the foreground or steal focus; (2) keep desktop GUI windows maximized in the background (`SW_SHOWNOACTIVATE` + `HWND_BOTTOM` + monitor work area `SPI_GETWORKAREA`); (3) after finishing any PCB or schematic edit/review, ALWAYS run Fit Document (`PCB:Zoom Action=Document` / `SCH:Zoom Action=Document` in AD; `eda.pcb_Document.zoomToBoardOutline()` / `eda.dmt_EditorControl.zoomToAllPrimitives()` in EasyEDA Pro).",
        f"- {dt} Multi-agent PCB/CAD toolchain uniformity: keep all local agents' PCB & CAD Skills (`pcb-design`, `solidworks-usage`) linked to one canonical source and all MCP servers unified at the latest version via `pcbtwin toolchain-sync --manifest {mf} --apply --upgrade-pypi`, purging retired/old versions.",
        f"- {dt} Workspace isolation rule: NEVER mix individual hardware project design work inside this bot's home folder; register each hardware project repo in Orca (`orca repo add`) and run its layout/routing workers inside that project's own Orca workspace.",
        f"- {dt} Offline read-only first: run `pcbtwin` offline audits (`stackup-audit`, `bom-audit`, `fab-check`, `gerber-audit`, `mech-fit`, `body-check`, `b2b-check`, `cutout-check`, `detour-audit`, `sch-contract`) before opening desktop EDA/CAD GUIs.",
        f"- {dt} Production PCB routing baseline (STRICT): NEVER use programmatic/algorithmic autorouting (A*, PathFinder, Freerouting, `route_job`, `eda_agent.layout.route`, or custom maze/heuristic pathfinders); every deliverable trace's layer, corridor, and `(x, y)` waypoints MUST be explicitly hand-authored by the AI after visual inspection and verified via layer-by-layer / net-by-net zoomed visual red-pen review; scripts are strictly limited to offline read-only audits and non-topology-changing `padfix -> arcify -> finalize` / solid `Region` / `C1` taper finishing; GND stays owner-owned unless explicitly authorized (`--authorize-gnd`).",
        f"- {dt} Mandatory Stage 9 pre-tapeout gates: (1) silkscreen polish + real RS-274X `GTO`/`GBO` + pad/mask overlay visual check (0 overlap); (2) real multi-angle 3D STEP + OpenCascade B-Rep collision & enclosure clearance check (`pcbtwin mech-fit` + `body-check --pad-clearance`); (3) stackup symmetry/impedance audit (`pcbtwin stackup-audit`) + three-way BOM sync (`pcbtwin bom-audit`) + independent fresh-context real-world usability/3D review before fab sign-off.",
        f"- {dt} EasyEDA Pro workflow: use the official built-in desktop CLI (`lceda-pro` / `easyeda-pro` v4.1.70+, recommended v4.1.118+, zero external MCP bridge), two-pass ONLINE schematic build (`SCH_Source*` components -> wait barrier -> canvas wires/flags -> `pcbtwin sch-easyeda polish-js` -> `sch-audit` 0 issues), and single-arg `getProjectFile(name)` for unencrypted `.epro2` export.",
        f"- {dt} Multiphysics simulation workflow: run fast MATLAB PCB/PDN/thermal comparisons first to lock stackup/copper weight while launching full ANSYS SIwave/Q3D/Icepak runs in the background (override EasyEDA ODB++ default 1 oz thickness, empty-net `FILL`s, and via barrel plating ratio before solving).",
        f"- {dt} Local `pcb-agent-kit` path: `{kit}` (full generalized rules in `memory/pcb-engineering-rules.md`).",
        "",
    ]
    return "\n".join(lines)


def render_patrol_log_md(*, now_epoch: int | None = None, now_iso: str | None = None) -> str:
    ts = int(now_epoch if now_epoch is not None else time.time())
    iso = now_iso or datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    date_str = iso[:16].replace("T", " ")
    return (
        "# 每日硬件 / PCB 增量巡查日志\n\n"
        f"<!-- PATROL_WATERMARK_EPOCH: {ts} -->\n"
        f"<!-- PATROL_WATERMARK_ISO: {iso} -->\n\n"
        f"- **{date_str}**：初始化基线水印（由 `pcbtwin init-orca-bot` 自动创建）。后续每日定时巡查仅扫描此水印之后的硬件/PCB/机电增量变动，并强制校验/自动统一全端 Agent 的 PCB & CAD Skill 与 MCP 为最新唯一版本。\n"
    )


def render_engineering_rules_md() -> str:
    return (
        "# Hardware PCB Assistant — Core Engineering & Verification Playbook\n\n"
        "This starter note summarizes the portable engineering gates enforced by `pcb-design` and `pcbtwin`.\n\n"
        "## 1. Pre-Tapeout Offline Verification Checklist (`pcbtwin`)\n\n"
        "1. **Stackup & Impedance** (`pcbtwin stackup-audit`): verify total thickness vs nominal target, mirror dielectric/copper symmetry, absence of leftover default `12.6 mil` FR-4 layers, and controlled impedance against real adjacent reference dielectric (also check all cloned sister boards).\n"
        "2. **Three-Way BOM & SMT Sync** (`pcbtwin bom-audit`): lock Schematic <-> PCB internal attributes <-> single-board 4-column SMT BOM, clear DNP supplier codes, flag ambiguous bare `Comment` strings, check small-package MLCC CV ceilings, and verify square-pin diagonal PTH clearance.\n"
        "3. **Pre-Fab Raw Geometry & Polarity-Merged Gerber** (`pcbtwin fab-check` & `pcbtwin gerber-audit`): audit drill-to-drill spacing (`>=0.20 mm`), cross-net soldermask bridges (`>=0.08 mm`), 2 oz micro-slits (`>=0.20 mm`), castellated half-hole tangential annular rings (`>=0.18 mm`), paste-free probe pads, and unloaded inner trace loops.\n"
        "4. **3D Body, B2B Mating & Enclosure Fit** (`pcbtwin body-check`, `b2b-check`, `mech-fit`): enforce `>=0.20 mm` body-to-body spacing under max-tolerance expansion, `>=0.15 mm` body-to-neighbor-exposed-pad spacing, 3D world-coordinate B2B pin-by-pin mating, offline OCP PCBA-to-shell clearance across board thickness tolerance Z-sweep, and 1:1 mm laser-marking DXF verification.\n"
        "5. **Hardware-to-Firmware Contract** (`pcbtwin sch-contract`): extract SHA-256-provenanced MCU pinout, power rails, resistive divider ratios, and LED active polarities, and diff against firmware expectations.\n\n"
        "## 2. Routing Discipline & Multi-Agent Toolchain Governance\n\n"
        "- **Zero Programmatic / Algorithmic Autorouting**: NEVER call A*, PathFinder, Freerouting, `route_job`, `eda_agent.layout.route`, or custom maze/heuristic pathfinders to emit PCB traces. All deliverable traces must be explicitly hand-routed by the AI after inspecting the board (explicit layer, corridor, and `(x, y)` waypoints per wire) and audited visually layer-by-layer and net-by-net; scripts are strictly limited to offline hard-gate audits and non-topology-changing `padfix` / `arcify` / `region` / `taper` finishing.\n"
        "- Maintain ONE canonical `pcb-design` skill and ONE canonical `solidworks-usage` skill linked into every local coding agent (Claude Code, Codex, Antigravity/Gemini, Cursor, etc.).\n"
        "- Keep MCP binaries (`altium`, `solidworks`, `kicad-pcb`, `lcsc-3d`, `matlab`, optional cloud archive) unified at a single latest version and purge retired bridges/old copies.\n"
        "- Always operate Altium Designer and EasyEDA Pro strictly in the background, maximized, and execute Fit-to-Window after every PCB/schematic edit.\n"
    )


def build_patrol_prompt(
    *,
    bot_home: str | Path,
    kit_dir: str | Path,
    manifest_path: str | Path,
    hw_roots: list[str] | None = None,
    canonical_skill_dir: str | Path | None = None,
    allow_git_push: bool = False,
) -> str:
    """Build a portable daily hardware patrol + multi-agent toolchain sync prompt."""
    roots = [r for r in (hw_roots or []) if str(r).strip()]
    roots_text = "、".join(f"`{r}`" for r in roots) if roots else "通过 `orca repo list` 自动发现的全部本地硬件/PCB/机电仓"
    skill_dir = str(canonical_skill_dir or (Path(kit_dir) / "skills" / "pcb-design"))
    push_clause = (
        "在全部单测、隐私扫描与断链检查 100% 通过后，提交并推送套件仓远端主分支并核验 `HEAD == origin/main`。"
        if allow_git_push
        else "在全部单测、隐私扫描与断链检查 100% 通过后仅做本地提交（除非老板后续明确授权自动推送远端）。"
    )
    patrol_log = _norm_slash(Path(bot_home) / "memory" / "patrol-log.md")
    mf = _norm_slash(manifest_path)
    kit = _norm_slash(kit_dir)
    return f"""执行每日硬件与 PCB 增量巡查、全端 Agent PCB/CAD Skill 与 MCP 统一升级检查，并将已验证的新经验沉淀入记忆与统一 Skill：

【安全红线】
- 所有硬件业务工程仓库（{roots_text}）与三端历史数据库严格只读，绝不修改任何业务板卡或器件库！
- 仅允许写入：① 本 bot 记忆库（`memory/`、`MEMORY.md`）；② 规范 Skill 目录（`{skill_dir}`）；③ 套件仓（`{kit}`）；④ 本机各 Agent 的 PCB/CAD Skill 链接与 MCP 配置（按清单统一升级为唯一最新版并清理旧版）。
- 公开套件推送/提交前必须 100% 通过 `pytest`（含隐私扫描与断链检查），任一门禁不通过立即中止并报错。

【执行步骤】
1. **全端 Agent PCB/CAD Skill & MCP 统一性检查与自动升级**：
   - 在 `{kit}` 运行：`python -m pcbtwin toolchain-sync --manifest "{mf}" --apply --upgrade-pypi`
   - 确认所有本地 Agent 的 `pcb-design` / `solidworks-usage` Skill 均链接到唯一规范源、已清除退役旧技能，全部 PCB/CAD MCP 统一为最新唯一版本并清退旧版，随后无 `--apply` 复检确认 `skill_findings == 0` 且 `mcp_findings == 0`。
2. 读取 `{patrol_log}` 顶部 `PATROL_WATERMARK_EPOCH` / `PATROL_WATERMARK_ISO` 水印。
3. 增量只读扫描该水印之后的硬件/PCB/多物理场/3D 机电项目活动（`orca repo list`、{roots_text}、Codex/Claude/Antigravity 本地历史数据库），自动剔除纯软件/论文/闲聊及仍在途未提交的草稿。
4. 若既无新硬件经验，且步骤 1 也 0 漂移、0 升级、0 清退：仅更新 `memory/patrol-log.md` 水印并输出 `NO_REPLY` 静默结束。
5. 若有新经验或执行了工具链统一升级：
   a. 增量沉淀到 `memory/`、`MEMORY.md` 与 `memory/patrol-log.md` 新水印；
   b. 若提炼出可复用工程规则，脱敏更新规范 `pcb-design` Skill 与 `pcbtwin` 工具并补齐单测；
   c. 运行全量门禁测试（`python -m pytest -q tests` 与 `python -m pytest -q skills/pcb-design/scripts`）；{push_clause}
   d. 在本对话输出 6~10 行高密度简报（巡检项目、工具链统一/升级/清旧结果、新增规则/工具及测试门禁状态）。"""


def build_patrol_precheck(
    *,
    bot_home: str | Path,
    kit_dir: str | Path,
    manifest_path: str | Path,
    hw_roots: list[str] | None = None,
) -> str:
    """Build a fast (<2 s) Python one-liner precheck for Orca's daily patrol automation."""
    roots_list = [str(Path(r)) for r in (hw_roots or []) if str(r).strip()]
    roots_repr = repr(roots_list)
    kit_repr = repr(str(kit_dir))
    mf_repr = repr(str(manifest_path))
    plog_repr = repr(str(Path(bot_home) / "memory" / "patrol-log.md"))
    code = (
        "import os,re,sys,time,json,sqlite3; from pathlib import Path; "
        f"sys.path.insert(0,{kit_repr}); "
        f"mf=Path({mf_repr}); "
        "hit=False; "
        "from pcbtwin.checks.toolchain_sync import audit_toolchain; "
        "hit=hit or (mf.exists() and not audit_toolchain(json.loads(mf.read_text('utf-8')),apply=False,upgrade_pypi=False)['ok']); "
        f"p=Path({plog_repr}); "
        "m=re.search(r'PATROL_WATERMARK_EPOCH:\\s*(\\d+)',p.read_text('utf-8','ignore')) if p.exists() else None; "
        "wm=int(m.group(1)) if m else 0; "
        "exts=('.pcbdoc','.schdoc','.pcblib','.schlib','.kicad_pcb','.kicad_sch','.epro2','.epcb2','.esch2','.sldprt','.sldasm','.step','.dxf'); "
        f"roots=[Path(x) for x in {roots_repr} if Path(x).exists()]; "
        "hit=hit or (not roots) or any(f.stat().st_mtime>wm for base in roots for d in ([base] if (base/'.git').exists() else [c for c in base.iterdir() if c.is_dir()]) for f in ([d/'.git/logs/HEAD'] if (d/'.git/logs/HEAD').exists() else [])+[x for g in ('*','*/*','*/*/*') for x in d.glob(g) if x.is_file() and x.suffix.lower() in exts]); "
        "raise SystemExit(0 if hit else 1)"
    )
    return f'python -c "{code}"'


def build_local_toolchain_manifest(
    *,
    kit_dir: str | Path,
    home_dir: str | Path | None = None,
    canonical_skill_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Auto-detect installed PCB/CAD MCPs & local agents and emit a clean workstation manifest."""
    home = Path(home_dir) if home_dir else Path.home()
    kit = Path(kit_dir).resolve()

    pcb_skill = Path(canonical_skill_dir).resolve() if canonical_skill_dir else (kit / "skills" / "pcb-design")
    canonical_skills: dict[str, str] = {"pcb-design": _norm_slash(pcb_skill)}
    sw_skill = home / ".claude" / "skills" / "solidworks-usage"
    if sw_skill.is_dir():
        canonical_skills["solidworks-usage"] = _norm_slash(sw_skill)

    canonical_mcps: dict[str, dict[str, Any]] = {}
    pypi_packages: list[dict[str, Any]] = []

    # 1. Altium eda-agent
    eda_py_cands = [
        home / ".local" / "share" / "eda-agent" / ".venv" / "Scripts" / "python.exe",
        home / ".local" / "share" / "eda-agent" / ".venv" / "bin" / "python",
        kit / ".venv" / "Scripts" / "python.exe",
        kit / ".venv" / "bin" / "python",
    ]
    for cand in eda_py_cands:
        if cand.is_file():
            canonical_mcps["altium"] = {
                "type": "stdio",
                "command": _norm_slash(cand),
                "args": ["-m", "eda_agent.server", "--no-dashboard"],
                "env": {"EDA_AGENT_BACKEND": "altium", "PYTHONUTF8": "1"},
            }
            break

    # 2. SolidWorks MCP
    sw_cands = [
        home / ".local" / "share" / "solidworks-mcp" / ".venv" / "Scripts" / "solidworks-mcp.exe",
        home / ".local" / "bin" / "solidworks-mcp.exe",
    ]
    for cand in sw_cands:
        if cand.is_file():
            canonical_mcps["solidworks"] = {
                "type": "stdio",
                "command": _norm_slash(cand),
                "args": [],
                "env": {},
            }
            sw_py = cand.parent / "python.exe"
            if sw_py.is_file():
                pypi_packages.append({"name": "solidworks-mcp", "venv_python": _norm_slash(sw_py)})
            break

    # 3. LCSC 3D MCP (bundled in pcb-agent-kit)
    lcsc_srv = kit / "mcps" / "lcsc-3d" / "server.py"
    if lcsc_srv.is_file():
        py_exec = kit / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not py_exec.is_file():
            py_exec = Path(sys.executable)
        canonical_mcps["lcsc-3d"] = {
            "type": "stdio",
            "command": _norm_slash(py_exec),
            "args": [_norm_slash(lcsc_srv)],
            "env": {},
        }

    # 4. KiCad MCP (bundled in pcb-agent-kit)
    kicad_srv = kit / "mcps" / "kicad" / "kicad_mcp" / "server.py"
    if kicad_srv.is_file():
        k_py = kit / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if k_py.is_file():
            canonical_mcps["kicad-pcb"] = {
                "type": "stdio",
                "command": _norm_slash(k_py),
                "args": [_norm_slash(kicad_srv)],
                "env": {"PYTHONIOENCODING": "utf-8"},
            }

    # 5. Discover existing JSON / TOML / CC-Switch MCP config files
    json_targets: list[dict[str, Any]] = []
    json_candidates = [
        ("~/.claude.json", "mcpServers", "claude"),
        ("~/.gemini/config/mcp_config.json", "mcpServers", "gemini_config"),
        ("~/.gemini/antigravity/mcp_config.json", "mcpServers", "standard"),
        ("~/.gemini/settings.json", "mcpServers", "standard"),
        ("~/.cursor/mcp.json", "mcpServers", "standard"),
        ("~/.kimi-code/mcp.json", "mcpServers", "standard"),
        ("~/.workbuddy/mcp.json", "mcpServers", "standard"),
        ("~/.codebuddy/mcp.json", "mcpServers", "standard"),
    ]
    for rel, rkey, style in json_candidates:
        fp = home / rel[2:]
        if fp.is_file():
            json_targets.append({"path": rel, "root_key": rkey, "style": style})

    toml_targets: list[str] = []
    if (home / ".codex" / "config.toml").is_file():
        toml_targets.append("~/.codex/config.toml")

    cc_db = "~/.cc-switch/cc-switch.db" if (home / ".cc-switch" / "cc-switch.db").is_file() else ""

    manifest: dict[str, Any] = {
        "canonical_skills": canonical_skills,
        "retired_skills": list(DEFAULT_RETIRED_SKILLS),
        "agent_skill_dirs": list(DEFAULT_AGENT_SKILL_RELDIRS),
        "canonical_mcps": canonical_mcps,
        "retired_mcps": list(DEFAULT_RETIRED_MCPS),
        "json_mcp_targets": json_targets,
        "toml_mcp_targets": toml_targets,
        "pypi_packages": pypi_packages,
        "obsolete_paths": [],
    }
    if cc_db:
        manifest["cc_switch_db"] = cc_db
    return manifest


def find_orca_bot_home(bot_name: str, *, home_dir: str | Path | None = None) -> Path | None:
    """Locate an existing Orca bot home directory under ``~/.orca/bots/`` by name or folder slug."""
    home = Path(home_dir) if home_dir else Path.home()
    bots_root = home / ".orca" / "bots"
    if not bots_root.is_dir():
        return None
    target_low = bot_name.strip().lower()
    for child in sorted(bots_root.iterdir()):
        if not child.is_dir():
            continue
        bj = child / "bot.json"
        if bj.is_file():
            try:
                data = json.loads(bj.read_text(encoding="utf-8"))
                if str(data.get("name", "")).strip().lower() == target_low:
                    return child
            except Exception:
                pass
        if child.name.lower() == target_low:
            return child
    return None


def hydrate_orca_bot_home(
    bot_home: str | Path,
    *,
    bot_name: str = DEFAULT_BOT_NAME,
    kit_dir: str | Path | None = None,
    hw_roots: list[str] | None = None,
    manifest_path: str | Path | None = None,
    canonical_skill_dir: str | Path | None = None,
    lang: str = "zh",
    force: bool = False,
    home_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Hydrate an Orca bot home with SOUL.md, starter MEMORY.md, patrol-log, rules, skill link & manifest.

    Never overwrites Orca-managed ``bot.json``, ``AGENTS.md``, or ``CLAUDE.md``.
    """
    home = Path(home_dir) if home_dir else Path.home()
    kit = Path(kit_dir).resolve() if kit_dir else default_kit_dir()
    bhome = Path(bot_home).resolve()
    bhome.mkdir(parents=True, exist_ok=True)
    (bhome / "memory").mkdir(parents=True, exist_ok=True)
    (bhome / "skills").mkdir(parents=True, exist_ok=True)

    mf_path = Path(manifest_path) if manifest_path else (home / ".local" / "share" / "pcb-toolchain-manifest.json")
    skill_src = Path(canonical_skill_dir).resolve() if canonical_skill_dir else (kit / "skills" / "pcb-design")

    written: list[str] = []
    skipped: list[str] = []

    def _write_if_allowed(path: Path, text: str) -> None:
        if path.exists() and not force:
            skipped.append(str(path))
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(str(path))

    _write_if_allowed(
        bhome / "SOUL.md",
        render_soul_md(bot_name=bot_name, hw_roots=hw_roots, kit_dir=kit, lang=lang),
    )
    _write_if_allowed(
        bhome / "MEMORY.md",
        render_memory_md(manifest_path=mf_path, kit_dir=kit),
    )
    _write_if_allowed(bhome / "memory" / "patrol-log.md", render_patrol_log_md())
    _write_if_allowed(bhome / "memory" / "pcb-engineering-rules.md", render_engineering_rules_md())

    # Link pcb-design into <bot_home>/skills/pcb-design (Orca links bot-home skills to every agent)
    bot_skill_dst = bhome / "skills" / "pcb-design"
    skill_status = "skipped_missing_source"
    if skill_src.is_dir():
        if os.path.lexists(bot_skill_dst):
            if _norm_path(bot_skill_dst) == _norm_path(skill_src) and bot_skill_dst.exists():
                skill_status = "already_linked"
            elif force:
                _remove_path_safely(bot_skill_dst)
                ok_l, msg_l = _create_dir_link(bot_skill_dst, skill_src)
                skill_status = msg_l if ok_l else f"link_failed:{msg_l}"
            else:
                skill_status = "existing_kept"
        else:
            ok_l, msg_l = _create_dir_link(bot_skill_dst, skill_src)
            skill_status = msg_l if ok_l else f"link_failed:{msg_l}"

    # Write local toolchain manifest if missing (or when --force)
    manifest_written = False
    if not mf_path.exists() or force:
        mf_data = build_local_toolchain_manifest(
            kit_dir=kit,
            home_dir=home,
            canonical_skill_dir=skill_src,
        )
        mf_path.parent.mkdir(parents=True, exist_ok=True)
        mf_path.write_text(json.dumps(mf_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifest_written = True

    return {
        "ok": True,
        "bot_name": bot_name,
        "bot_home": str(bhome),
        "kit_dir": str(kit),
        "manifest_path": str(mf_path),
        "manifest_written": manifest_written,
        "skill_link": skill_status,
        "written_files": written,
        "skipped_files": skipped,
    }


def register_daily_patrol_automation(
    *,
    bot_name: str,
    bot_home: str | Path,
    kit_dir: str | Path,
    manifest_path: str | Path,
    hw_roots: list[str] | None = None,
    patrol_time: str = "23:30",
    timezone: str = "Asia/Shanghai",
    automation_name: str = "每日硬件PCB增量巡查与Kit自动同步",
    enabled: bool = True,
    allow_git_push: bool = False,
) -> dict[str, Any]:
    """Register (or skip if already present) the daily patrol automation via ``orca automations create``."""
    orca_bin = shutil.which("orca")
    if not orca_bin:
        return {"ok": False, "status": "orca_cli_not_found"}

    # Check if an automation with the same name already exists
    lst = subprocess.run([orca_bin, "automations", "list", "--json"], capture_output=True, text=True)
    if lst.returncode == 0 and lst.stdout.strip():
        try:
            payload = json.loads(lst.stdout)
            autos = (payload.get("result") or {}).get("automations") or []
            for a in autos:
                if str(a.get("name", "")).strip() == automation_name:
                    return {
                        "ok": True,
                        "status": "already_exists",
                        "automation_id": a.get("id", ""),
                        "name": automation_name,
                    }
        except Exception:
            pass

    prompt = build_patrol_prompt(
        bot_home=bot_home,
        kit_dir=kit_dir,
        manifest_path=manifest_path,
        hw_roots=hw_roots,
        allow_git_push=allow_git_push,
    )
    precheck = build_patrol_precheck(
        bot_home=bot_home,
        kit_dir=kit_dir,
        manifest_path=manifest_path,
        hw_roots=hw_roots,
    )
    cmd = [
        orca_bin,
        "automations",
        "create",
        "--bot",
        bot_name,
        "--name",
        automation_name,
        "--trigger",
        "daily",
        "--time",
        patrol_time,
        "--timezone",
        timezone,
        "--runs-in",
        "new",
        "--results-to",
        "chat",
        "--precheck",
        precheck,
        "--precheck-timeout",
        "30",
        "--prompt",
        prompt,
    ]
    if not enabled:
        cmd.append("--disabled")

    res = subprocess.run(cmd, capture_output=True, text=True)
    return {
        "ok": res.returncode == 0,
        "status": "created" if res.returncode == 0 else "failed",
        "returncode": res.returncode,
        "stdout": (res.stdout or "").strip()[:500],
        "stderr": (res.stderr or "").strip()[:500],
    }


def export_orca_bot_package(
    output_zip: str | Path,
    *,
    bot_name: str = DEFAULT_BOT_NAME,
    purpose: str = DEFAULT_BOT_PURPOSE,
    agent_hint: str = "antigravity",
    mascot: str = DEFAULT_MASCOT,
    kit_dir: str | Path | None = None,
    patrol_hour: int = 23,
    patrol_minute: int = 30,
    timezone: str = "Asia/Shanghai",
    lang: str = "zh",
) -> dict[str, Any]:
    """Export a schema-v1 Orca Bot Package ZIP (``dev.orca.bot-sharing/bot.json`` + Soul + Memory + Skill)."""
    kit = Path(kit_dir).resolve() if kit_dir else default_kit_dir()
    skill_src = kit / "skills" / "pcb-design"
    if not skill_src.is_dir():
        raise FileNotFoundError(f"Canonical skill directory not found: {skill_src}")

    if agent_hint not in SUPPORTED_AGENTS:
        agent_hint = "antigravity"

    schedule_prompt = build_patrol_prompt(
        bot_home="~/.orca/bots/pcb",
        kit_dir="<path-to-pcb-agent-kit>",
        manifest_path="~/.local/share/pcb-toolchain-manifest.json",
        hw_roots=[],
        canonical_skill_dir="<path-to-pcb-agent-kit>/skills/pcb-design",
        allow_git_push=False,
    )

    manifest = {
        "schemaVersion": 1,
        "name": bot_name[:64],
        "avatar": {"mascot": mascot},
        "purpose": purpose[:200],
        "agentHint": agent_hint,
        "skills": [{"name": "pcb-design"}],
        "tools": [],
        "connectors": [{"kind": "github"}],
        "schedules": [
            {
                "id": "daily-pcb-patrol",
                "name": "每日硬件PCB增量巡查与工具链统一",
                "prompt": schedule_prompt[:19500],
                "rrule": f"FREQ=DAILY;BYHOUR={int(patrol_hour)};BYMINUTE={int(patrol_minute)}",
                "timezone": timezone,
                "results": "chat",
            }
        ],
        "eventSuggestions": [],
        "memory": [
            {"topic": "patrol-log"},
            {"topic": "pcb-engineering-rules"},
        ],
        "setupNote": (
            "Clone pcb-agent-kit and run `pcbtwin init-orca-bot --name \""
            + bot_name
            + "\" --sync-toolchain` (or `./scripts/create-orca-pcb-bot.ps1`) to link your local "
            "hardware folders, generate `~/.local/share/pcb-toolchain-manifest.json`, and unify "
            "all local coding agents' PCB/CAD Skills & MCPs."
        ),
    }

    out_p = Path(output_zip).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = out_p.with_suffix(out_p.suffix + ".tmp")

    file_count = 0
    with zipfile.ZipFile(tmp_p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "dev.orca.bot-sharing/bot.json",
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )
        file_count += 1
        zf.writestr("SOUL.md", render_soul_md(bot_name=bot_name, lang=lang))
        file_count += 1
        zf.writestr("memory/patrol-log.md", render_patrol_log_md())
        file_count += 1
        zf.writestr("memory/pcb-engineering-rules.md", render_engineering_rules_md())
        file_count += 1

        for p in sorted(skill_src.rglob("*")):
            if not p.is_file():
                continue
            if p.name in _SKIP_SKILL_FILES or p.suffix.lower() == ".pyc":
                continue
            rel_parts = p.relative_to(skill_src).parts
            if any(part in _SKIP_SKILL_DIRS for part in rel_parts):
                continue
            arcname = "skills/pcb-design/" + "/".join(rel_parts)
            zf.write(p, arcname=arcname)
            file_count += 1

    os.replace(tmp_p, out_p)
    return {
        "ok": True,
        "output": str(out_p),
        "schemaVersion": 1,
        "bot_name": bot_name,
        "file_count": file_count,
        "size_bytes": out_p.stat().st_size,
    }


def parse_hhmm(raw: str) -> tuple[int, int]:
    m = re.match(r"^(\d{1,2}):(\d{2})$", raw.strip())
    if not m:
        raise ValueError(f"Expected HH:MM time, got {raw!r}")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Hour/minute out of range: {raw!r}")
    return hh, mm
