param(
    [string]$Configuration = "release"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Sidecar = Join-Path $Root "sidecar"
$LocalVenv = Join-Path $Sidecar ".venv-local"
$Python = Join-Path $LocalVenv "Scripts\python.exe"
$PyInstaller = Join-Path $LocalVenv "Scripts\pyinstaller.exe"
$Spec = Join-Path $PSScriptRoot "supeiyin-sidecar.spec"
$OutputRoot = Join-Path $Root "packaging\sidecar"
$Requirements = Join-Path $PSScriptRoot "requirements-sidecar-build.txt"
$BuildIdentityPath = Join-Path $PSScriptRoot "build-identity.json"

function Get-Sha256Hex {
    param([string]$Path)
    $Stream = [System.IO.File]::OpenRead($Path)
    try {
        $Sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            $Bytes = $Sha.ComputeHash($Stream)
        }
        finally {
            $Sha.Dispose()
        }
    }
    finally {
        $Stream.Dispose()
    }
    return ([System.BitConverter]::ToString($Bytes) -replace "-", "").ToLowerInvariant()
}

Get-Process -Name "supeiyin-sidecar" -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($Root, [System.StringComparison]::OrdinalIgnoreCase) } |
    Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500

$Uv = Get-Command "uv.exe" -ErrorAction SilentlyContinue
if (!(Test-Path -LiteralPath $Python)) {
    if (!$Uv) {
        throw "Python build environment is missing and uv.exe is unavailable: $Python"
    }
    & $Uv.Source venv $LocalVenv --python 3.11
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create sidecar build environment (exit $LASTEXITCODE)"
    }
}
if ($Uv) {
    & $Uv.Source pip install `
        --python $Python `
        --requirement $Requirements `
        --editable $Sidecar
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to prepare sidecar build dependencies (exit $LASTEXITCODE)"
    }
}
elseif (!(Test-Path -LiteralPath $PyInstaller)) {
    & $Python -m ensurepip --upgrade
    & $Python -m pip install --no-cache-dir -r $Requirements -e $Sidecar
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to prepare sidecar build dependencies (exit $LASTEXITCODE)"
    }
}
if (!(Test-Path -LiteralPath $PyInstaller)) {
    throw "PyInstaller is unavailable after environment preparation: $PyInstaller"
}

$versionManifest = Get-Content -LiteralPath (Join-Path $Root "version.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$version = [string]$versionManifest.version
$gitCommit = (& git -C $Root rev-parse HEAD 2>$null | Select-Object -First 1)
if ($gitCommit) { $gitCommit = [string]$gitCommit.Trim() }
$gitStatus = (& git -C $Root status --porcelain 2>$null) -join "`n"
$dirty = [bool]$gitStatus
$buildTime = (Get-Date).ToUniversalTime().ToString("o")
$buildStamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssfffZ")
$shortCommit = if ($gitCommit) { $gitCommit.Substring(0, [Math]::Min(12, $gitCommit.Length)) } else { "nogit" }
$channel = if ($env:SUPEIYIN_BUILD_CHANNEL) { $env:SUPEIYIN_BUILD_CHANNEL } else { "internal" }
[ordered]@{
    product_version = $version
    build_id = "$version-$shortCommit-$buildStamp"
    git_commit = $gitCommit
    dirty = $dirty
    build_channel = $channel
    build_time = $buildTime
} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $BuildIdentityPath -Encoding UTF8
Write-Host "BUILD_IDENTITY $BuildIdentityPath"

if (Test-Path -LiteralPath $OutputRoot) {
    $ExpectedOutput = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "sidecar"))
    $Existing = Get-Item -LiteralPath $OutputRoot -Force
    if ($Existing.FullName -ne $ExpectedOutput -or ($Existing.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected sidecar output directory."
    }
    foreach ($File in @("supeiyin-sidecar.exe", "supeiyin-sidecar.sha256.json")) {
        $Prior = Join-Path $OutputRoot $File
        if (Test-Path -LiteralPath $Prior -PathType Leaf) {
            Remove-Item -LiteralPath $Prior -Force
        }
    }
}
New-Item -ItemType Directory -Force -Path $OutputRoot | Out-Null

Push-Location $Root
try {
    & $PyInstaller `
        --noconfirm `
        --clean `
        --distpath $OutputRoot `
        --workpath (Join-Path $Root "build\pyinstaller") `
        $Spec
}
finally {
    Pop-Location
}

$Exe = Join-Path $OutputRoot "supeiyin-sidecar.exe"
if (!(Test-Path -LiteralPath $Exe)) {
    throw "sidecar exe was not built: $Exe"
}

[ordered]@{
    Algorithm = "SHA256"
    Hash = Get-Sha256Hex -Path $Exe
    Path = $Exe
} |
    ConvertTo-Json -Depth 3 |
    Set-Content -LiteralPath (Join-Path $OutputRoot "supeiyin-sidecar.sha256.json") -Encoding UTF8

Write-Host "SIDECAR_BUILD_OK $Exe"
