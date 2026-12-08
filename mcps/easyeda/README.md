# EasyEDA Pro / JLCEDA Pro — Native Built-In CLI (Zero MCP Required)

Secondary EDA backend (**Priority #2**, after Altium Designer) for EasyEDA Pro (嘉立创 EDA 专业版).

Starting from desktop client **v4.1.70+** (recommended **v4.1.118+**), EasyEDA Pro ships a **built-in native CLI** (`lceda-pro` for mainland China, `easyeda-pro` for international) directly inside the desktop application — **no external Node.js MCP server, no Go daemon, and no connector extension is required**.

## Included Here

- **`detect-easyeda-cli.ps1`**: Read-only Windows PowerShell detector (finds `lceda-pro.exe` / `easyeda-pro.exe`, safely captures `--help` stdout via `Start-Process -RedirectStandardOutput`, checks `4.1.70` / `4.1.83` / `4.1.106` / `4.1.118` capability gates, optionally runs `-Doctor`).
- **`detect-easyeda-cli.sh`**: Cross-platform Bash detector (macOS, Linux, Git Bash, WSL) outputting the same JSON schema.

## Quick Verification

```powershell
# Windows PowerShell
.\mcps\easyeda\detect-easyeda-cli.ps1

# Git Bash / macOS / Linux
bash ./mcps/easyeda/detect-easyeda-cli.sh --doctor
```

## Key Native CLI Commands

```bash
lceda-pro --help                                   # authoritative command list & exact version
lceda-pro --search gerber                          # fuzzy-search commands (English keywords)
lceda-pro doctor                                   # check local bridge identity
lceda-pro open --path MyBoard.eprj3 [--headless]   # open project (two-way sync for .eprj3)
lceda-pro session list                             # inspect cli/user windows
lceda-pro invoke --session <id> --code "..."       # run async eda.* / SCH_Source* JS
lceda-pro doc api --search createBoard             # progressive API docs (never bare `doc api`)
lceda-pro session close --session <id> --destroy   # always clean up CLI-created windows
```

> **Windows PowerShell caveat**: Do not run `$x = & lceda-pro ...` or `> out.txt` directly (stdout returns empty on GUI-subsystem executables). Use Git Bash, Python `subprocess`, PowerShell piping (`| Out-String`), or `Start-Process -RedirectStandardOutput`.

> **Optional Built-in MCP**: If a specific client requires MCP protocol, modern desktop clients also include native `lceda-pro --mcp stdio` / `--mcp http --port 3030` directly (check `lceda-pro --mcp --help`).

> **Legacy V4.1.60 / Pre-CLI Compatibility**: For older V4.1.60 or browser-based sessions without built-in CLI, see [`zhoushoujianwork/easyeda-agent`](https://github.com/zhoushoujianwork/easyeda-agent) (or timeout/headless fork [`LuweiLiao/easyeda-agent`](https://github.com/LuweiLiao/easyeda-agent)).

Full workflow and Source API wait-barrier rules live in [skills/pcb-design/references/eda-easyeda-pro.md](../../skills/pcb-design/references/eda-easyeda-pro.md) and [docs/setup-easyeda.md](../../docs/setup-easyeda.md).
