[CmdletBinding()]
param(
    [string]$AppDir,
    [switch]$InstallVCRedist,
    [switch]$CpuOnly
)

$ErrorActionPreference = "Stop"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

function Find-AppDirectory {
    param([string]$ExplicitDirectory)

    $roots = [System.Collections.Generic.List[string]]::new()
    if ($ExplicitDirectory) {
        $roots.Add((Resolve-Path -LiteralPath $ExplicitDirectory).Path)
    }
    $roots.Add((Get-Location).Path)
    if ($PSScriptRoot) {
        $roots.Add($PSScriptRoot)
    }
    foreach ($root in @(
        (Join-Path $env:LOCALAPPDATA "Programs"),
        (Join-Path $env:LOCALAPPDATA "SuPeiYin")
    )) {
        if (Test-Path -LiteralPath $root) {
            $roots.Add($root)
        }
    }

    $seen = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::OrdinalIgnoreCase
    )
    foreach ($root in $roots) {
        if (-not $seen.Add($root) -or -not (Test-Path -LiteralPath $root)) {
            continue
        }
        $directSidecar = Join-Path $root "supeiyin-sidecar.exe"
        $directFfmpeg = Join-Path $root "resources\bin\ffmpeg.exe"
        if ((Test-Path -LiteralPath $directSidecar) -and (Test-Path -LiteralPath $directFfmpeg)) {
            return (Resolve-Path -LiteralPath $root).Path
        }
        if ($ExplicitDirectory) {
            continue
        }
        $matches = Get-ChildItem -LiteralPath $root -Filter "supeiyin-sidecar.exe" -File -Recurse `
            -ErrorAction SilentlyContinue
        foreach ($match in $matches) {
            $candidate = $match.Directory.FullName
            $candidateFfmpeg = Join-Path $candidate "resources\bin\ffmpeg.exe"
            if (Test-Path -LiteralPath $candidateFfmpeg) {
                return $candidate
            }
        }
    }
    throw "SuPeiYin install directory was not found. Run this script from the install directory or pass -AppDir."
}

function Get-VcRedistStatus {
    $key = "HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64"
    $item = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
    [pscustomobject]@{
        Installed = [int]($item.Installed)
        Version = [string]$item.Version
    }
}

function Install-VcRedist {
    $installer = Join-Path $env:TEMP "vc_redist.x64.exe"
    Write-Host "Downloading Microsoft Visual C++ x64 runtime..."
    Invoke-WebRequest `
        -Uri "https://aka.ms/vc14/vc_redist.x64.exe" `
        -OutFile $installer `
        -UseBasicParsing
    $process = Start-Process `
        -FilePath $installer `
        -ArgumentList @("/install", "/passive", "/norestart") `
        -Wait `
        -PassThru `
        -Verb RunAs
    if ($process.ExitCode -notin @(0, 3010)) {
        throw "VC++ runtime installation failed with exit code $($process.ExitCode)."
    }
    if ($process.ExitCode -eq 3010) {
        throw "VC++ x64 runtime was updated and Windows must restart. Restart Windows, then run this script again without -InstallVCRedist."
    }
    Write-Host "VC++ x64 runtime installation completed."
}

try {
    $appDirectory = Find-AppDirectory -ExplicitDirectory $AppDir
    $sidecar = Join-Path $appDirectory "supeiyin-sidecar.exe"
    $ffmpeg = Join-Path $appDirectory "resources\bin\ffmpeg.exe"
    $runtime = Join-Path $env:LOCALAPPDATA "InkForgeSubtitleAligner\runtime"
    $desktop = [Environment]::GetFolderPath("Desktop")
    if (-not (Test-Path -LiteralPath $desktop)) {
        $desktop = $env:TEMP
    }
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $repairLog = Join-Path $desktop "supeiyin-runtime-repair-$stamp.log"
    $healthLog = Join-Path $desktop "supeiyin-runtime-health-$stamp.log"

    $appPrefix = ([System.IO.Path]::GetFullPath($appDirectory)).TrimEnd('\') + '\'
    $running = Get-Process -Name "SuPeiYin", "supeiyin", "supeiyin-sidecar" `
        -ErrorAction SilentlyContinue | Where-Object {
            try {
                $path = $_.Path
                $path -and ([System.IO.Path]::GetFullPath($path)).StartsWith(
                    $appPrefix,
                    [System.StringComparison]::OrdinalIgnoreCase
                )
            }
            catch {
                $false
            }
        }
    if ($running) {
        $names = ($running | Select-Object -ExpandProperty ProcessName -Unique) -join ", "
        throw "Close SuPeiYin before running this script. Running process: $names"
    }

    $freeBytes = [System.IO.DriveInfo]::new(
        [System.IO.Path]::GetPathRoot($runtime)
    ).AvailableFreeSpace
    $freeGb = [math]::Round($freeBytes / 1GB, 1)
    Write-Host "Install directory: $appDirectory"
    Write-Host "Subtitle runtime: $runtime"
    Write-Host "Available disk space: $freeGb GB"
    if ($freeBytes -lt 12GB) {
        throw "Less than 12 GB free on the runtime drive ($freeGb GB available)."
    }

    $vc = Get-VcRedistStatus
    Write-Host "VC++ x64: Installed=$($vc.Installed) Version=$($vc.Version)"
    if ($InstallVCRedist) {
        Write-Host "VC++ x64 update was requested."
        Install-VcRedist
        $vc = Get-VcRedistStatus
        Write-Host "VC++ x64 after update: Installed=$($vc.Installed) Version=$($vc.Version)"
    }
    elseif ($vc.Installed -ne 1) {
        Write-Warning "VC++ x64 runtime was not detected. Re-run with -InstallVCRedist if needed."
    }

    # Keep uv's managed CPython outside the staging directory. The sidecar
    # moves python_env out of staging and removes staging after activation.
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $runtime "managed-python"
    $env:UV_CACHE_DIR = Join-Path $runtime "uv-cache"
    if ($CpuOnly) {
        $env:INKFORGE_SUBTITLE_ENABLE_CUDA = "0"
        Write-Host "Mode: CPU (skip CUDA Torch install)"
    } else {
        Remove-Item Env:INKFORGE_SUBTITLE_ENABLE_CUDA -ErrorAction SilentlyContinue
        Write-Host "Mode: automatic CUDA/CPU selection"
    }

    Write-Host "Repairing subtitle runtime. Log: $repairLog"
    Write-Host "Keep this window open. Large downloads can take a long time."
    $bootstrapOutput = [System.Collections.Generic.List[string]]::new()
    $savedErrorActionPreference = $ErrorActionPreference
    try {
        # Windows PowerShell 5.1 wraps native stderr lines as ErrorRecord
        # objects. Keep them as diagnostic output instead of aborting on the
        # first traceback line.
        $ErrorActionPreference = "Continue"
        & $sidecar `
            --bootstrap-runtime `
            --runtime-dir $runtime `
            --ffmpeg-path $ffmpeg `
            --model base `
            2>&1 | Tee-Object -FilePath $repairLog -ErrorAction Stop | ForEach-Object {
                $line = [string]$_
                $bootstrapOutput.Add($line)
                Write-Host $line
            }
        $bootstrapExit = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $savedErrorActionPreference
    }
    $ready = $bootstrapOutput -match "BOOTSTRAP_READY"
    if ($bootstrapExit -ne 0 -or -not $ready) {
        Write-Host "Subtitle runtime repair failed: exit=$bootstrapExit, BOOTSTRAP_READY=$ready" -ForegroundColor Red
        Write-Host "Send this file to support:"
        Write-Host "  $repairLog"
        throw "Subtitle runtime did not reach BOOTSTRAP_READY."
    }

    $runtimePython = Join-Path $runtime "python_env\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $runtimePython)) {
        throw "Bootstrap reported success but runtime Python was not found: $runtimePython"
    }
    $healthCode = @"
import sys
import torch
import stable_whisper
import docx
print("python=" + sys.version.split()[0])
print("torch=" + torch.__version__)
print("cuda=" + str(torch.cuda.is_available()))
print("cuda_usable=" + str(bool(torch.cuda.is_available() and torch.ones((2,2), device="cuda:0").sum().item() > 0)))
print("gpu=" + (torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"))
"@
    Write-Host "Checking runtime Python. Log: $healthLog"
    $healthOutput = [System.Collections.Generic.List[string]]::new()
    try {
        $ErrorActionPreference = "Continue"
        $healthCode | & $runtimePython - 2>&1 |
            Tee-Object -FilePath $healthLog -ErrorAction Stop |
            ForEach-Object {
                $line = [string]$_
                $healthOutput.Add($line)
                Write-Host "  $line"
            }
        $healthExit = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $savedErrorActionPreference
    }
    if ($healthExit -ne 0) {
        Write-Host "Runtime health check failed: exit=$healthExit" -ForegroundColor Red
        throw "Send $repairLog and $healthLog to support."
    }

    Write-Host "Subtitle runtime repair succeeded." -ForegroundColor Green
    Write-Host "BOOTSTRAP_READY confirmed. Runtime health check passed."
    Write-Host "Repair log: $repairLog"
    Write-Host "Next: reopen SuPeiYin, refresh Diagnostics, then use subtitle-only matching."
    exit 0
}
catch {
    Write-Host "`nRepair incomplete: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
