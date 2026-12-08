# Setup Guide #2: EasyEDA Pro / JLCEDA Pro (Secondary Backend — Native CLI, Zero MCP)

EasyEDA Pro (嘉立创 EDA 专业版) is the secondary EDA backend in `pcb-agent-kit`, ideal for 2–6 layer boards, rapid schematics, and native JLCPCB/LCSC manufacturing workflows.

Starting from desktop client **v4.1.70+** (recommended **v4.1.118+**), EasyEDA Pro drives directly through its **built-in native CLI** (`lceda-pro` / `easyeda-pro`) — **no external MCP server, no Node.js runtime, no Go daemon, and no connector plugin required**.

## Prerequisites

- EasyEDA Pro desktop client installed:
  - Mainland China (`lceda-pro`): https://lceda.cn/page/download
  - International (`easyeda-pro`): https://easyeda.com/page/download
- Version **v4.1.70+** required for CLI; **v4.1.118+ recommended** for full fast async Source APIs and persistence/consistency wait barriers:

| Minimum Version | Unlocked Capability |
|---|---|
| `4.1.70` | Built-in CLI (`doctor`, `open`, `session`, `invoke`, `functions`, `doc`, `--search`, built-in `--mcp`) |
| `4.1.79` | `DMT_Project.waitForReady`, `DMT_EditorControl.waitForDocumentReady` |
| `4.1.83` | Fast async Schematic Source APIs (`SCH_Source*`) |
| `4.1.91` | `SCH_SourcePin.getGeometry` |
| `4.1.106` | `SCH_SourceDocument.waitForPersistReady` (disk barrier for `.eprj3` two-way sync) |
| `4.1.118` *(recommended)* | `SCH_Document.waitForAllDocsConsistent` (netlist/DRC/canvas consistency barrier) |

## 1. Setup & Detection

```powershell
# Links unified skills/pcb-design and runs read-only EasyEDA Pro CLI detection
.\install.ps1 -Platform easyeda -Clients claude,codex,antigravity
```

Or run the cross-platform detector directly:

```powershell
# Windows PowerShell
.\mcps\easyeda\detect-easyeda-cli.ps1 -Doctor

# Git Bash / macOS / Linux
bash ./mcps/easyeda/detect-easyeda-cli.sh --doctor
```

No `mcpServers` entry is needed — AI agents with shell access invoke `lceda-pro` / `easyeda-pro` directly following [`skills/pcb-design/references/eda-easyeda-pro.md`](../skills/pcb-design/references/eda-easyeda-pro.md).

## 2. Critical Operating Rules

1. **Discover commands at runtime**: Always check `<exe> --help` and `<exe> --search <keyword>` on the installed build rather than relying on memorized flags.
2. **Progressive `doc` queries only**: Use `doc api --search <kw>` → `--class-name <Class>` → `--method-name <method>` (and `doc format --search` → `--class-name`). Never run bare `doc api` or `doc format`, which dumps hundreds of types into context.
3. **Await the right Source API barrier**:
   - After `SCH_Source*` writes, check inner `res.ok`.
   - Await `SCH_SourceDocument.waitForPersistReady({ projectId })` before reading `.eprj3` files from disk or handing off.
   - Await `SCH_Document.waitForAllDocsConsistent({ timeoutMs: 60000 })` before netlist, DRC, or screenshot queries.
   - PCB Source APIs remain alpha — continue using stable `PCB_Primitive*` canvas APIs for PCB edits.
4. **Windows PowerShell stdout caveat**: Never capture output with `$x = & lceda-pro ...` or `> out.txt` (returns empty on GUI-subsystem binaries). Use Git Bash, Python `subprocess`, PowerShell `| Out-String`, or `Start-Process -RedirectStandardOutput`.
5. **Clean session hygiene**: Always close CLI-created sessions via `session close --session <id> --destroy`; never kill `origin:user` windows or call `stop` / `session abort` / `activate` without explicit user permission.

## 3. Optional Built-In MCP & Legacy V4.1.60 Fallback

- **Built-in MCP (if a client cannot run shell commands)**: Modern desktop clients expose `lceda-pro --mcp stdio` (or `--mcp http --port 3030`) directly; confirm syntax with `lceda-pro --mcp --help`.
- **Legacy V4.1.60 / browser clients (pre-CLI)**: Use [`zhoushoujianwork/easyeda-agent`](https://github.com/zhoushoujianwork/easyeda-agent) or the timeout/headless fork [`LuweiLiao/easyeda-agent`](https://github.com/LuweiLiao/easyeda-agent).
- **Official reference cases**: [`easyeda/easyeda-cli-skill`](https://github.com/easyeda/easyeda-cli-skill) and [`easyeda/using-easyeda-cli-to-design-pcb-with-ai`](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai).
