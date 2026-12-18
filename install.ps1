<#
.SYNOPSIS
    One-click Windows installer for pcb-agent-kit (Skill + pcbtwin CLI + EDA MCP servers).

.DESCRIPTION
    Sets up a clean Python virtual environment for pcbtwin and selected EDA MCP backends
    (Priority: 1. Altium Designer, 2. EasyEDA Pro, 3. KiCad, plus LCSC 3D STEP fitter),
    symlinks skills/pcb-design into Claude Code / Codex / Antigravity, and writes a
    ready-to-merge MCP configuration JSON file.

.EXAMPLE
    .\install.ps1 -Platform altium
    .\install.ps1 -Platform all -Clients claude,codex,antigravity -WithLcsc3d
    .\install.ps1 -Platform altium -CreateOrcaBot
#>
param(
    [ValidateSet("altium", "easyeda", "kicad", "all")]
    [string]$Platform = "altium",
    [string[]]$Clients = @("claude", "codex", "antigravity"),
    [switch]$WithLcsc3d = $true,
    [switch]$WithDualAltium,
    [switch]$CreateOrcaBot,
    [string]$OrcaBotName = "硬件pcb助手",
    [string]$PythonExe = "python",
    [string]$VenvDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = $PSScriptRoot
if (-not $VenvDir) {
    $VenvDir = Join-Path $RepoRoot ".venv"
}

Write-Host "=== pcb-agent-kit Installer ===" -ForegroundColor Cyan
Write-Host "Repo:     $RepoRoot"
Write-Host "Platform: $Platform"
Write-Host "Clients:  $($Clients -join ', ')"

# 1. Create venv & install pcbtwin
if (-not (Test-Path $VenvDir)) {
    Write-Host "`n[1/4] Creating Python virtual environment at $VenvDir..." -ForegroundColor Cyan
    & $PythonExe -m venv $VenvDir
}
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    throw "Virtual environment python not found at $VenvPy"
}

Write-Host "[2/4] Installing pcbtwin editable package..." -ForegroundColor Cyan
& $VenvPy -m pip install --upgrade pip | Out-Null
& $VenvPy -m pip install -e $RepoRoot

$McpServers = [ordered]@{}

# 2. Platform-specific MCP setup (Priority: Altium -> EasyEDA -> KiCad)
if ($Platform -eq "altium" -or $Platform -eq "all") {
    Write-Host "`n[Altium #1] Installing patched eda-agent 0.7.1 MCP..." -ForegroundColor Green
    $AltiumDir = Join-Path $RepoRoot "mcps\altium"
    & $VenvPy -m pip install -e $AltiumDir

    $DefaultWs = Join-Path $env:USERPROFILE "EDA Agent\workspace"
    New-Item -ItemType Directory -Force -Path $DefaultWs | Out-Null
    $ProgramDataDir = "C:\ProgramData\eda-agent"
    try {
        New-Item -ItemType Directory -Force -Path $ProgramDataDir | Out-Null
        Set-Content -Path (Join-Path $ProgramDataDir "workspace-path.txt") -Value ($DefaultWs + "\") -Encoding UTF8
    } catch {
        Write-Warning "Could not write $ProgramDataDir\workspace-path.txt (non-admin). Set EDA_AGENT_POINTER_FILE in MCP env instead."
    }

    $McpServers["altium"] = [ordered]@{
        command = $VenvPy
        args    = @("-m", "eda_agent.server", "--no-dashboard")
        env     = [ordered]@{
            EDA_AGENT_BACKEND = "altium"
            PYTHONUTF8        = "1"
        }
    }

    if ($WithDualAltium) {
        Write-Host "[Altium #1b] Setting up isolated secondary instance (altium-core)..." -ForegroundColor Green
        & $VenvPy (Join-Path $AltiumDir "helpers\setup_dual_instance.py") --name core --title "EDA Agent CORE"
        $CoreWs = Join-Path $env:USERPROFILE "EDA Agent\workspace-core"
        $McpServers["altium-core"] = [ordered]@{
            command = $VenvPy
            args    = @("-m", "eda_agent.server", "--no-dashboard")
            env     = [ordered]@{
                EDA_AGENT_BACKEND      = "altium"
                PYTHONUTF8             = "1"
                EDA_AGENT_WORKSPACE    = $CoreWs
                EDA_AGENT_POINTER_FILE = (Join-Path $CoreWs "pointer.txt")
                EDA_AGENT_STATUS_TITLE = "EDA Agent CORE"
            }
        }
    }
}

if ($Platform -eq "easyeda" -or $Platform -eq "all") {
    Write-Host "`n[EasyEDA #2] Checking built-in EasyEDA Pro / JLCEDA Pro CLI (zero MCP required)..." -ForegroundColor Green
    $DetectScript = Join-Path $RepoRoot "mcps\easyeda\detect-easyeda-cli.ps1"
    $DetectJson = & $DetectScript | Out-String
    Write-Host $DetectJson.Trim()
    try {
        $DetectObj = $DetectJson | ConvertFrom-Json
        if (-not $DetectObj.ok) {
            Write-Warning "EasyEDA Pro desktop client (>= v4.1.70, recommended v4.1.118+) not found. Install from https://lceda.cn/page/download or https://easyeda.com/page/download."
        } elseif ($DetectObj.installations[0].upgrade_advised) {
            Write-Warning "EasyEDA Pro $($DetectObj.installations[0].version) detected; upgrading to v4.1.118+ is recommended for full Source API & consistency wait barriers."
        }
    } catch {
        Write-Warning "Could not parse EasyEDA CLI detection output."
    }
    Write-Host "  EasyEDA Pro drives directly via built-in CLI (no external MCP server needed)." -ForegroundColor Cyan
}

if ($Platform -eq "kicad" -or $Platform -eq "all") {
    Write-Host "`n[KiCad #3] Installing KiCad MCP dependencies..." -ForegroundColor Green
    & $VenvPy -m pip install -e "$RepoRoot[kicad]"
    $McpServers["kicad-pcb"] = [ordered]@{
        command = $VenvPy
        args    = @((Join-Path $RepoRoot "mcps\kicad\kicad_mcp\server.py"))
        env     = [ordered]@{
            PYTHONIOENCODING = "utf-8"
        }
    }
}

if ($WithLcsc3d) {
    Write-Host "`n[3D Helper] Configuring lcsc-3d MCP..." -ForegroundColor Green
    try {
        & $VenvPy -m pip install "mcp>=1.0.0,<2"
    } catch {
        Write-Warning "Failed to install mcp for lcsc-3d; install manually if needed."
    }
    $McpServers["lcsc-3d"] = [ordered]@{
        command = $VenvPy
        args    = @((Join-Path $RepoRoot "mcps\lcsc-3d\server.py"))
        env     = [ordered]@{}
    }
}

# 3. Symlink skills/pcb-design into AI coding clients
Write-Host "`n[3/4] Linking skills/pcb-design into AI agent clients..." -ForegroundColor Cyan
$SkillSource = Join-Path $RepoRoot "skills\pcb-design"
$ClientMap = @{
    claude      = Join-Path $env:USERPROFILE ".claude\skills\pcb-design"
    codex       = Join-Path $env:USERPROFILE ".codex\skills\pcb-design"
    antigravity = Join-Path $env:USERPROFILE ".gemini\config\skills\pcb-design"
}

foreach ($c in $Clients) {
    $key = $c.Trim().ToLower()
    if (-not $ClientMap.ContainsKey($key)) {
        Write-Warning "Unknown client '$c' (supported: claude, codex, antigravity)"
        continue
    }
    $Target = $ClientMap[$key]
    New-Item -ItemType Directory -Force -Path (Split-Path $Target -Parent) | Out-Null
    if (Test-Path $Target) {
        Write-Host "  [$key] Already exists: $Target (skipped; remove manually to relink)" -ForegroundColor Yellow
        continue
    }
    try {
        New-Item -ItemType SymbolicLink -Path $Target -Target $SkillSource | Out-Null
        Write-Host "  [$key] Symlinked -> $Target" -ForegroundColor Green
    } catch {
        # Fallback to NTFS directory junction (requires no admin privilege on Windows)
        cmd /c mklink /J "`"$Target`"" "`"$SkillSource`"" | Out-Null
        Write-Host "  [$key] Junction linked -> $Target" -ForegroundColor Green
    }
}

# 4. Write ready-to-merge MCP config snippet
Write-Host "`n[4/4] Generating mcp-config.generated.json..." -ForegroundColor Cyan
$OutCfg = Join-Path $RepoRoot "mcp-config.generated.json"
$Payload = [ordered]@{ mcpServers = $McpServers }
$Payload | ConvertTo-Json -Depth 6 | Set-Content -Path $OutCfg -Encoding UTF8

Write-Host "`nDone! Next steps:" -ForegroundColor Green
Write-Host "  1. Merge $OutCfg into your AI client MCP config (Claude / Codex / Antigravity)."
Write-Host "  2. Test CLI: `"$VenvPy`" -m pcbtwin --help"
Write-Host "  3. For Altium Designer 26, attach: mcps\altium\scripts\altium\Altium_API.PrjScr (see docs\setup-altium.md)."

if ($CreateOrcaBot) {
    Write-Host "`n[Bonus] Setting up Orca Hardware PCB Assistant ('$OrcaBotName')..." -ForegroundColor Cyan
    $BotScript = Join-Path $RepoRoot "scripts\create-orca-pcb-bot.ps1"
    & $BotScript -Name $OrcaBotName -PythonExe $VenvPy -SyncToolchain
} else {
    Write-Host "  4. Optional: spin up an identical Orca PCB Assistant bot via .\scripts\create-orca-pcb-bot.ps1 (see docs\setup-orca-bot.md)."
}
