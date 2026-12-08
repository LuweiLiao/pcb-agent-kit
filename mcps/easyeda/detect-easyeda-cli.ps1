<#
.SYNOPSIS
    Read-only cross-edition detector for the built-in EasyEDA Pro / JLCEDA Pro desktop CLI.

.DESCRIPTION
    Detects installed mainland (`lceda-pro.exe`) and international (`easyeda-pro.exe`)
    EasyEDA Pro desktop clients without launching or closing the GUI editor.
    Safely captures `--help` output via Start-Process stdout redirection (avoiding the
    known Windows PowerShell empty-stdout issue on GUI-subsystem executables), parses
    version/build metadata, and evaluates Source API / barrier version gates.

.EXAMPLE
    .\mcps\easyeda\detect-easyeda-cli.ps1
    .\mcps\easyeda\detect-easyeda-cli.ps1 -Doctor
#>
param(
    [switch]$Doctor
)

$ErrorActionPreference = "Stop"

function Compare-SemVer {
    param([string]$Current, [string]$Required)
    if (-not $Current) { return $false }
    try {
        return ([version]$Current -ge [version]$Required)
    } catch {
        return $false
    }
}

function Invoke-CliCapture {
    param(
        [string]$ExePath,
        [string[]]$Arguments,
        [int]$TimeoutMs = 8000
    )
    $tmpOut = [System.IO.Path]::GetTempFileName()
    $tmpErr = [System.IO.Path]::GetTempFileName()
    try {
        $p = Start-Process -FilePath $ExePath -ArgumentList $Arguments `
            -NoNewWindow -PassThru `
            -RedirectStandardOutput $tmpOut `
            -RedirectStandardError $tmpErr
        $finished = $p.WaitForExit($TimeoutMs)
        if (-not $finished) {
            try { $p.Kill() } catch {}
            return @{ ok = $false; timed_out = $true; stdout = ""; stderr = "" }
        }
        $stdout = if (Test-Path $tmpOut) { Get-Content $tmpOut -Raw -Encoding UTF8 -ErrorAction SilentlyContinue } else { "" }
        $stderr = if (Test-Path $tmpErr) { Get-Content $tmpErr -Raw -Encoding UTF8 -ErrorAction SilentlyContinue } else { "" }
        return @{
            ok        = $true
            timed_out = $false
            exit_code = $p.ExitCode
            stdout    = [string]$stdout
            stderr    = [string]$stderr
        }
    } finally {
        Remove-Item $tmpOut, $tmpErr -Force -ErrorAction SilentlyContinue
    }
}

$editions = @(
    @{ edition = "mainland";      exe = "lceda-pro.exe";   cmd = "lceda-pro";   dir = "lceda-pro" },
    @{ edition = "international"; exe = "easyeda-pro.exe"; cmd = "easyeda-pro"; dir = "easyeda-pro" }
)

$searchRoots = @(
    $env:ProgramFiles,
    ${env:ProgramFiles(x86)},
    (Join-Path $env:LOCALAPPDATA "Programs"),
    "D:\Program Files"
) | Where-Object { $_ -and (Test-Path $_) }

$found = @()
$seenPaths = @{}

foreach ($ed in $editions) {
    $candidates = @()
    $inPath = $false
    $cmdInfo = Get-Command $ed.cmd -ErrorAction SilentlyContinue
    if ($cmdInfo -and $cmdInfo.Source -and (Test-Path $cmdInfo.Source)) {
        $inPath = $true
        $candidates += $cmdInfo.Source
    }
    foreach ($root in $searchRoots) {
        $p = Join-Path (Join-Path $root $ed.dir) $ed.exe
        if (Test-Path $p) { $candidates += $p }
    }

    foreach ($exePath in $candidates) {
        $norm = (Resolve-Path $exePath).Path
        $key = $norm.ToLowerInvariant()
        if ($seenPaths.ContainsKey($key)) { continue }
        $seenPaths[$key] = $true

        $fileVer = ""
        try {
            $vi = (Get-Item $norm).VersionInfo
            if ($vi.ProductVersion) { $fileVer = ($vi.ProductVersion -split '[^\d\.]')[0] }
            elseif ($vi.FileVersion) { $fileVer = ($vi.FileVersion -split '[^\d\.]')[0] }
        } catch {}

        $helpRes = Invoke-CliCapture -ExePath $norm -Arguments @("--help")
        $headerLine = ""
        $cliVer = $fileVer
        $buildId = ""
        $hasBuiltinMcp = $false

        if ($helpRes.ok -and $helpRes.stdout) {
            foreach ($ln in ($helpRes.stdout -split "`r?`n")) {
                $t = $ln.Trim()
                if ($t) { $headerLine = $t; break }
            }
            if ($headerLine -match '(\d+\.\d+\.\d+)(?:\.([0-9a-fA-F]+))?') {
                $cliVer = $Matches[1]
                if ($Matches[2]) { $buildId = $Matches[2] }
            }
            if ($helpRes.stdout -match '--mcp') {
                $hasBuiltinMcp = $true
            }
        }

        $cliSupported = (Compare-SemVer $cliVer "4.1.70") -and (-not $helpRes.timed_out)
        $gates = [ordered]@{
            cli_supported      = $cliSupported
            wait_for_ready     = Compare-SemVer $cliVer "4.1.79"
            source_api         = Compare-SemVer $cliVer "4.1.83"
            pin_geometry       = Compare-SemVer $cliVer "4.1.91"
            persist_barrier    = Compare-SemVer $cliVer "4.1.106"
            consistent_barrier = Compare-SemVer $cliVer "4.1.118"
            builtin_mcp        = $hasBuiltinMcp
        }

        $docRes = $null
        if ($Doctor -and $cliSupported) {
            $dr = Invoke-CliCapture -ExePath $norm -Arguments @("doctor") -TimeoutMs 8000
            $docRes = [ordered]@{
                ok        = $dr.ok
                timed_out = $dr.timed_out
                output    = ($dr.stdout.Trim())
            }
        }

        $rec = [ordered]@{
            edition         = $ed.edition
            command         = $ed.cmd
            executable      = $norm
            install_dir     = Split-Path $norm -Parent
            on_path         = $inPath
            version         = $cliVer
            build_id        = $buildId
            header          = $headerLine
            recommended_min = "4.1.118"
            upgrade_advised = -not $gates.consistent_barrier
            gates           = $gates
        }
        if ($Doctor) { $rec["doctor"] = $docRes }
        $found += $rec
    }
}

$result = [ordered]@{
    ok            = ($found.Count -gt 0)
    count         = $found.Count
    installations = $found
    note          = if ($found.Count -eq 0) {
        "No EasyEDA Pro / JLCEDA Pro desktop client found. Install v4.1.118+ from https://lceda.cn/page/download or https://easyeda.com/page/download."
    } elseif ($found.Count -gt 1) {
        "Multiple editions detected; ask the user which edition to drive and never mix sessions."
    } elseif ($found[0].upgrade_advised) {
        "CLI detected, but version $($found[0].version) is below recommended 4.1.118 (missing full Source API / consistency barriers). Upgrading the desktop client is recommended."
    } else {
        "Built-in EasyEDA Pro CLI ready (zero external MCP required)."
    }
}

$result | ConvertTo-Json -Depth 6
