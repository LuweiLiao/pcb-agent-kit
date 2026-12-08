<#
.SYNOPSIS
    Install EasyEDA Pro MCP bridge dependencies and fetch/build the easyeda CLI binary.
#>
param(
    [string]$CliDir = "$env:LOCALAPPDATA\pcb-agent-kit\easyeda-agent",
    [string]$RepoUrl = "https://github.com/LuweiLiao/easyeda-agent.git",
    [switch]$SkipCliBuild
)

$ErrorActionPreference = "Stop"
$McpDir = Join-Path $PSScriptRoot "mcp"

Write-Host "[1/2] Installing Node dependencies for EasyEDA MCP bridge..." -ForegroundColor Cyan
Push-Location $McpDir
try {
    if (Test-Path "package-lock.json") {
        npm ci
    } else {
        npm install
    }
} finally {
    Pop-Location
}

if (-not $SkipCliBuild) {
    Write-Host "[2/2] Preparing easyeda CLI from $RepoUrl..." -ForegroundColor Cyan
    if (-not (Test-Path $CliDir)) {
        New-Item -ItemType Directory -Force -Path (Split-Path $CliDir -Parent) | Out-Null
        git clone --depth 1 $RepoUrl $CliDir
    } else {
        git -C $CliDir pull --ff-only
    }
    $BinExe = Join-Path $CliDir "bin\easyeda.exe"
    if (-not (Test-Path $BinExe)) {
        if (Get-Command go -ErrorAction SilentlyContinue) {
            New-Item -ItemType Directory -Force -Path (Join-Path $CliDir "bin") | Out-Null
            Push-Location $CliDir
            try {
                go build -o $BinExe ./cmd/easyeda
            } finally {
                Pop-Location
            }
        } else {
            Write-Warning "Go toolchain not found. Download prebuilt easyeda.exe from $RepoUrl releases and place it at $BinExe."
        }
    }
    Write-Host "EASYEDA_BIN=$BinExe" -ForegroundColor Green
}

Write-Host "EasyEDA MCP setup complete." -ForegroundColor Green
