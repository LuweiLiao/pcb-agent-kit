<#
.SYNOPSIS
    One-click creator & packager for an identical Orca "Hardware PCB Assistant" bot.

.DESCRIPTION
    Sets up a local Orca Hardware PCB Assistant bot with:
      - Portable SOUL.md, starter MEMORY.md, memory/patrol-log.md, memory/pcb-engineering-rules.md
      - Linked canonical skills/pcb-design inside <bot_home>/skills/pcb-design
      - Workstation-local ~/.local/share/pcb-toolchain-manifest.json
      - Optional multi-agent PCB/CAD Skill & MCP unification (-SyncToolchain)
      - Optional daily hardware patrol & toolchain-sync Orca automation (-EnablePatrol)
    Or exports a shareable Orca Bot Package v1 ZIP (-ExportPackage) without touching any local bot.

.EXAMPLE
    # Hydrate your Orca bot + unify all agents' PCB/CAD Skills & MCPs + register daily patrol:
    .\scripts\create-orca-pcb-bot.ps1 -EnablePatrol -SyncToolchain -HwRoots D:\hw\projects

    # Export a portable Orca Bot Package v1 ZIP to share with teammates:
    .\scripts\create-orca-pcb-bot.ps1 -ExportPackage .\hardware-pcb-assistant.orcabot.zip
#>
param(
    [string]$Name = "硬件pcb助手",
    [ValidateSet("antigravity", "claude", "codex", "cursor", "gemini", "kimi", "opencode", "pi")]
    [string]$Agent = "antigravity",
    [ValidateSet("zh", "en")]
    [string]$Lang = "zh",
    [string[]]$HwRoots = @(),
    [string]$PatrolTime = "23:30",
    [string]$Timezone = "Asia/Shanghai",
    [switch]$EnablePatrol,
    [switch]$PatrolDisabled,
    [switch]$SyncToolchain,
    [switch]$UpgradePyPI,
    [switch]$AllowGitPush,
    [string]$ExportPackage = "",
    [string]$BotDir = "",
    [switch]$Force,
    [switch]$NonInteractive,
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

function Resolve-KitPython {
    param([string]$Requested)
    if ($Requested) { return $Requested }
    $venvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) { return $venvPy }
    return "python"
}

function Find-OrcaBotDir {
    param([string]$TargetName)
    $botsRoot = Join-Path $env:USERPROFILE ".orca\bots"
    if (-not (Test-Path $botsRoot)) { return "" }
    $targetLow = $TargetName.Trim().ToLowerInvariant()
    foreach ($dir in (Get-ChildItem -Path $botsRoot -Directory | Sort-Object Name)) {
        $bj = Join-Path $dir.FullName "bot.json"
        if (Test-Path $bj) {
            try {
                $obj = Get-Content -Path $bj -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($obj.name -and $obj.name.ToString().Trim().ToLowerInvariant() -eq $targetLow) {
                    return $dir.FullName
                }
            } catch { }
        }
        if ($dir.Name.ToLowerInvariant() -eq $targetLow) {
            return $dir.FullName
        }
    }
    return ""
}

$Py = Resolve-KitPython -Requested $PythonExe
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = $RepoRoot

Write-Host "=== Orca Hardware PCB Assistant Setup ===" -ForegroundColor Cyan
Write-Host "Kit:   $RepoRoot"
Write-Host "Bot:   $Name (agent: $Agent, lang: $Lang)"

if ($ExportPackage) {
    Write-Host "`nExporting portable Orca Bot Package v1 ZIP -> $ExportPackage ..." -ForegroundColor Cyan
    & $Py -m pcbtwin init-orca-bot `
        --name $Name `
        --agent $Agent `
        --lang $Lang `
        --kit-dir $RepoRoot `
        --patrol-time $PatrolTime `
        --timezone $Timezone `
        --export-package $ExportPackage
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Write-Host "`nExported successfully! Share this .zip with teammates (contains zero private boards or credentials)." -ForegroundColor Green
    exit 0
}

if (-not $BotDir) {
    $BotDir = Find-OrcaBotDir -TargetName $Name
}

if (-not $BotDir) {
    Write-Host "`nOrca bot '$Name' was not found under $env:USERPROFILE\.orca\bots\" -ForegroundColor Yellow
    Write-Host "Create it in Orca first (takes 5 seconds):" -ForegroundColor White
    Write-Host "  1. Open Orca -> Bots -> '+ New Bot'"
    Write-Host "  2. Name:  $Name"
    Write-Host "  3. Agent: $Agent"
    Write-Host "  (Tip: or export a shareable package anytime with -ExportPackage .\pcb-assistant.orcabot.zip)"

    if (-not $NonInteractive) {
        Read-Host "`nPress Enter once you have created '$Name' in Orca (or Ctrl+C to cancel)"
        $BotDir = Find-OrcaBotDir -TargetName $Name
    }
}

if (-not $BotDir) {
    Write-Error "Could not locate Orca bot '$Name' under $env:USERPROFILE\.orca\bots\. Create it in Orca first, or pass -BotDir <path>."
    exit 2
}

Write-Host "Home:  $BotDir" -ForegroundColor Green

$cliArgs = @(
    "-m", "pcbtwin", "init-orca-bot",
    "--name", $Name,
    "--agent", $Agent,
    "--lang", $Lang,
    "--kit-dir", $RepoRoot,
    "--bot-dir", $BotDir,
    "--patrol-time", $PatrolTime,
    "--timezone", $Timezone
)

if ($HwRoots -and $HwRoots.Count -gt 0) {
    $cliArgs += "--hw-roots"
    $cliArgs += $HwRoots
}
if ($Force) { $cliArgs += "--force" }
if ($SyncToolchain) { $cliArgs += "--sync-toolchain" }
if ($UpgradePyPI) { $cliArgs += "--upgrade-pypi" }
if ($EnablePatrol) { $cliArgs += "--enable-patrol" }
if ($PatrolDisabled) { $cliArgs += "--patrol-disabled" }
if ($AllowGitPush) { $cliArgs += "--allow-git-push" }

& $Py @cliArgs
$code = $LASTEXITCODE
if ($code -ne 0) { exit $code }

Write-Host "`nDone! Your Orca Hardware PCB Assistant ('$Name') is ready." -ForegroundColor Green
Write-Host "  - Open '$Name' in Orca (or start a fresh Home Chat) so it loads SOUL.md & MEMORY.md."
if (-not $SyncToolchain) {
    Write-Host "  - Tip: re-run with -SyncToolchain to unify all local agents' PCB/CAD Skills & MCPs."
}
if (-not $EnablePatrol) {
    Write-Host "  - Tip: re-run with -EnablePatrol to register the daily hardware patrol & toolchain-sync schedule."
}
