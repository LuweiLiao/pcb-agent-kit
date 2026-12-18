# Creating an Identical Orca Hardware PCB Assistant Bot / 一键复刻 Orca「硬件pcb助手」

Anyone who clones `pcb-agent-kit` can spin up an identical **Orca Hardware PCB Assistant (`硬件pcb助手`)** bot in under 2 minutes — complete with its engineering `SOUL.md`, anonymized starter `MEMORY.md`, `memory/pcb-engineering-rules.md`, watermarked `memory/patrol-log.md`, linked canonical `skills/pcb-design`, workstation-local `pcb-toolchain-manifest.json`, multi-agent PCB/CAD Skill & MCP unification, and optional daily hardware patrol automation.

任何人拿到 `pcb-agent-kit` 后，都可以通过以下 **3 种方式** 快速创建一个一模一样、且 **0 私有板卡泄露 / 0 凭证残留** 的 Orca「硬件pcb助手」：

---

## Option 1 — One-Click Script (Recommended) / 一键脚本（推荐）

### Windows (PowerShell)

```powershell
git clone https://github.com/LuweiLiao/pcb-agent-kit.git
cd pcb-agent-kit

# 1. Install pcbtwin + unified pcb-design skill + EDA MCPs, and immediately set up the Orca bot:
.\install.ps1 -Platform altium -CreateOrcaBot

# Or run the Orca bot creator standalone (with daily patrol + multi-agent toolchain unification):
.\scripts\create-orca-pcb-bot.ps1 `
  -Name "硬件pcb助手" `
  -Agent antigravity `
  -HwRoots "D:\my-hw-repos" `
  -SyncToolchain `
  -EnablePatrol
```

### macOS / Linux / Git Bash

```bash
git clone https://github.com/LuweiLiao/pcb-agent-kit.git
cd pcb-agent-kit
python3 -m venv .venv && .venv/bin/pip install -e .

./scripts/create-orca-pcb-bot.sh \
  --name "硬件pcb助手" \
  --agent antigravity \
  --hw-root "$HOME/hw-repos" \
  --sync-toolchain \
  --enable-patrol
```

> **How first-time Orca registration works**: Orca stores bot registrations inside its app database and manages `bot.json`, `AGENTS.md`, and `CLAUDE.md` itself. If the bot does not exist under `~/.orca/bots/` yet, the script pauses and guides you to create an empty bot with the same name in Orca (**Bots → + New Bot**, 2 clicks), then immediately hydrates `SOUL.md`, `MEMORY.md`, `memory/*.md`, `skills/pcb-design`, your local toolchain manifest, and the daily patrol schedule without ever overwriting Orca-managed files.

---

## Option 2 — Direct `pcbtwin init-orca-bot` CLI / 直接命令行

```bash
# Hydrate an existing Orca bot (auto-detected under ~/.orca/bots/)
pcbtwin init-orca-bot \
  --name "硬件pcb助手" \
  --agent antigravity \
  --lang zh \
  --hw-roots /path/to/hardware_projects \
  --sync-toolchain \
  --enable-patrol \
  --patrol-time 23:30 \
  --timezone Asia/Shanghai
```

Key flags:

| Flag | Default | Purpose |
|---|---|---|
| `--name` | `硬件pcb助手` | Orca bot display name (matches `~/.orca/bots/*/bot.json`) |
| `--agent` | `antigravity` | Preferred Orca agent (`antigravity`, `claude`, `codex`, `cursor`, `gemini`, `kimi`, `opencode`, `pi`) |
| `--lang` | `zh` | Language for generated `SOUL.md` (`zh` or `en`) |
| `--hw-roots` | `[]` | One or more local hardware project parent folders for read-only patrol |
| `--sync-toolchain` | off | Run `pcbtwin toolchain-sync --apply` to unify all local agents' PCB/CAD Skills & MCPs |
| `--upgrade-pypi` | off | Also upgrade canonical MCP PyPI packages (e.g., `solidworks-mcp`) during `--sync-toolchain` |
| `--enable-patrol` | off | Register the daily hardware patrol & toolchain-sync Orca automation (`orca automations create`) |
| `--patrol-disabled` | off | Create the daily patrol automation paused so you can review it before enabling |
| `--allow-git-push` | off | Allow the daily patrol prompt to push verified kit updates to git remote |
| `--force` | off | Overwrite existing `SOUL.md`, `MEMORY.md`, and `pcb-toolchain-manifest.json` |
| `--export-package` | `""` | Export a shareable Orca Bot Package v1 ZIP instead of touching any local bot |

---

## Option 3 — Export a Shareable Orca Bot Package v1 ZIP / 导出可分享的 Orca Bot 压缩包

Need to send the bot directly to a teammate as a single `.zip` file conforming to Orca's native **Bot Package v1 (`dev.orca.bot-sharing/bot.json`)** schema?

```bash
pcbtwin init-orca-bot \
  --name "硬件pcb助手" \
  --agent antigravity \
  --export-package ./hardware-pcb-assistant.orcabot.zip
```

Or on Windows:

```powershell
.\scripts\create-orca-pcb-bot.ps1 -ExportPackage .\hardware-pcb-assistant.orcabot.zip
```

### What Is Inside the Exported Bot Package

- `dev.orca.bot-sharing/bot.json` — Orca `schemaVersion: 1` manifest (name, mascot `J1`, purpose, `agentHint`, `skills: ["pcb-design"]`, `connectors: ["github"]`, daily patrol schedule template, memory topics, and `setupNote`).
- `SOUL.md` — Portable Hardware PCB Assistant identity, read-only audit boundaries, workspace isolation, and background/maximized/Fit-to-Window EDA discipline.
- `memory/patrol-log.md` — Fresh baseline watermark ready for incremental patrols.
- `memory/pcb-engineering-rules.md` — Core pre-tapeout verification & multi-agent toolchain governance summary.
- `skills/pcb-design/**` — Complete anonymized unified `pcb-design` skill (methodology, playbooks, EDA references, audit scripts; `.git` / `__pycache__` excluded).

### What Is Explicitly Excluded (Privacy & Safety)

- **Zero private boards, internal codenames, local paths, or chat histories**
- **Zero credentials, tokens, or local MCP binaries**
- **Zero component libraries** (users bring their own schematic/footprint libraries)

---

## What the Created Bot Does Out of the Box

1. **Offline Zero-Focus PCB Audits**: Runs `pcbtwin` checks (`stackup-audit`, `bom-audit`, `fab-check`, `gerber-audit`, `mech-fit`, `body-check`, `b2b-check`, `cutout-check`, `detour-audit`, `sch-contract`, `portfolio-check`) without disturbing your desktop focus.
2. **Strict EDA Window Discipline**: Keeps Altium Designer & EasyEDA Pro strictly in the background, maximized in background, and executes Fit-to-Window after every PCB/schematic edit.
3. **Multi-Agent Toolchain Governance**: Auto-generates `~/.local/share/pcb-toolchain-manifest.json` and uses `pcbtwin toolchain-sync` to link one canonical `pcb-design` skill and unify all PCB/CAD MCPs across Claude Code, Codex, Antigravity/Gemini, Cursor, etc., retiring older duplicates automatically.
4. **Daily Incremental Patrol (Optional)**: Wakes on schedule (default `23:30`) with a fast `<2 s` precheck, verifies toolchain uniformity first, scans read-only hardware progress since the last watermark, and distills verified lessons cleanly into `memory/` and your unified skill.
