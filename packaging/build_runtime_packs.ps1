param(
    [Parameter(Mandatory = $true)]
    [string]$UvExe,

    [Parameter(Mandatory = $true)]
    [string]$BaseUrl,

    [Parameter(Mandatory = $true)]
    [string]$MirrorBaseUrl,

    [string]$PackVersion = "3.0.0-r1",
    [string]$PythonVersion = "3.11.15",
    [string]$TorchCpuVersion = "2.11.0+cpu",
    [string]$TorchCudaVersion = "2.11.0+cu128",
    [string]$MinimumCudaDriver = "570.65",
    [string]$OutputDir = "",
    [Parameter(Mandatory = $true)]
    [string]$SigningKey,
    [Parameter(Mandatory = $true)]
    [string]$SigningKeyId,
    [Parameter(Mandatory = $true)]
    [string]$TrustedKeys
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$Root = Split-Path -Parent $PSScriptRoot
if (-not $OutputDir) {
    $OutputDir = Join-Path $Root "build\runtime-packs\$PackVersion"
}
$OutputDir = [System.IO.Path]::GetFullPath($OutputDir)
$Staging = Join-Path $OutputDir "staging"
$Entries = Join-Path $OutputDir "entries"
$Manifest = Join-Path $OutputDir "runtime_pack_manifest.json"
$Builder = Join-Path $Root "tools\build_runtime_pack.py"
$Signer = Join-Path $Root "tools\sign_runtime_manifest.py"
$Verifier = Join-Path $Root "tools\verify_runtime_pack_release.py"
$Requirements = Join-Path $Root "sidecar\requirements-local-subtitle-runtime.txt"
$Wheelhouse = Join-Path $Root "sidecar\runtime-wheels"
$Python = Join-Path $Root "sidecar\.venv\Scripts\python.exe"

foreach ($url in @($BaseUrl, $MirrorBaseUrl)) {
    if (-not $url.StartsWith("https://", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Runtime pack release URLs must use HTTPS: $url"
    }
}
foreach ($path in @(
    $UvExe,
    $Builder,
    $Signer,
    $Verifier,
    $Requirements,
    $Python,
    $SigningKey,
    $TrustedKeys
)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Required runtime pack build input is missing: $path"
    }
}

New-Item -ItemType Directory -Path $Staging, $Entries -Force | Out-Null

function Invoke-Checked {
    param([string]$Label, [string[]]$Command)
    Write-Host "[$Label] $($Command -join ' ')"
    & $Command[0] $Command[1..($Command.Length - 1)] | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "$Label failed with exit code $LASTEXITCODE"
    }
}

function New-RelocatableRuntime {
    param(
        [string]$Name,
        [string]$TorchVersion,
        [string]$TorchAudioVersion,
        [string]$TorchIndex
    )
    $Runtime = Join-Path $Staging $Name
    if (Test-Path -LiteralPath $Runtime) {
        Remove-Item -LiteralPath $Runtime -Recurse -Force
    }
    New-Item -ItemType Directory -Path $Runtime -Force | Out-Null
    $Venv = Join-Path $Runtime "python_env"
    Invoke-Checked "Create $Name relocatable runtime" @(
        $UvExe, "venv", "--python", $PythonVersion,
        "--python-preference", "only-managed", "--relocatable", $Venv
    )
    $RuntimePython = Join-Path $Venv "Scripts\python.exe"
    Invoke-Checked "Install $Name torch" @(
        $UvExe, "pip", "install", "--python", $RuntimePython,
        "--no-deps", "torch==$TorchVersion", "torchaudio==$TorchAudioVersion",
        "--index-url", $TorchIndex
    )
    $StableWheel = Get-ChildItem -LiteralPath $Wheelhouse -Filter "stable_ts-2.19.1-*.whl"
    $WhisperWheel = Get-ChildItem -LiteralPath $Wheelhouse -Filter "openai_whisper-20250625-*.whl"
    if ($StableWheel.Count -ne 1 -or $WhisperWheel.Count -ne 1) {
        throw "Pinned internal stable-ts/openai-whisper wheels are missing or ambiguous."
    }
    Invoke-Checked "Install $Name internal aligner wheels" @(
        $UvExe, "pip", "install", "--python", $RuntimePython, "--no-deps",
        $StableWheel[0].FullName, $WhisperWheel[0].FullName
    )
    Invoke-Checked "Install $Name fixed dependencies" @(
        $UvExe, "pip", "install", "--python", $RuntimePython,
        "-r", $Requirements, "setuptools<82", "wheel", "packaging",
        "--only-binary", ":all:"
    )
    return $Runtime
}

function New-PackEntry {
    param(
        [string]$Profile,
        [string]$Runtime,
        [string]$Backend,
        [string]$TorchVersion,
        [bool]$Cuda,
        [string]$MinCapability,
        [string]$MaxCapability
    )
    $ArchiveName = "supeiyin-runtime-$Profile-$PackVersion.zip"
    $Archive = Join-Path $OutputDir $ArchiveName
    $Entry = Join-Path $Entries "$Profile.json"
    $Arguments = @(
        $Python, $Builder, "pack",
        "--runtime-dir", $Runtime,
        "--archive", $Archive,
        "--entry", $Entry,
        "--profile", $Profile,
        "--version", $PackVersion,
        "--backend", $Backend,
        "--download-url", "$($BaseUrl.TrimEnd('/'))/$ArchiveName",
        "--mirror", "$($MirrorBaseUrl.TrimEnd('/'))/$ArchiveName",
        "--python-version", $PythonVersion,
        "--torch-version", $TorchVersion
    )
    if ($Cuda) {
        $Arguments += @(
            "--cuda",
            "--minimum-driver-version", $MinimumCudaDriver,
            "--min-compute-capability", $MinCapability,
            "--max-compute-capability", $MaxCapability
        )
    }
    Invoke-Checked "Package $Profile" $Arguments
    return $Entry
}

$CpuRuntime = New-RelocatableRuntime `
    -Name "cpu" `
    -TorchVersion $TorchCpuVersion `
    -TorchAudioVersion $TorchCpuVersion `
    -TorchIndex "https://download.pytorch.org/whl/cpu"
$CudaRuntime = New-RelocatableRuntime `
    -Name "cuda128" `
    -TorchVersion $TorchCudaVersion `
    -TorchAudioVersion $TorchCudaVersion `
    -TorchIndex "https://download.pytorch.org/whl/cu128"

$EntryFiles = @(
    (New-PackEntry "cpu_optimized" $CpuRuntime "stable_ts_cpu" $TorchCpuVersion $false "" ""),
    (New-PackEntry "modern_cuda" $CudaRuntime "stable_ts_cuda" $TorchCudaVersion $true "7.5" "8.8"),
    (New-PackEntry "cuda_ada" $CudaRuntime "stable_ts_cuda" $TorchCudaVersion $true "8.9" "11.x"),
    (New-PackEntry "cuda_blackwell" $CudaRuntime "stable_ts_cuda" $TorchCudaVersion $true "12.0" "12.x")
)
Invoke-Checked "Write runtime manifest" @(
    $Python, $Builder, "manifest", "--output", $Manifest,
    "--entry", $EntryFiles[0], "--entry", $EntryFiles[1],
    "--entry", $EntryFiles[2], "--entry", $EntryFiles[3]
)

Invoke-Checked "Sign runtime manifest" @(
    $Python, $Signer,
    "--manifest", $Manifest,
    "--private-key", $SigningKey,
    "--key-id", $SigningKeyId,
    "--signature", "$Manifest.sig",
    "--signature-only"
)

$OutputTrustedKeys = Join-Path $OutputDir "runtime_manifest_keys.json"
Copy-Item -LiteralPath $TrustedKeys -Destination $OutputTrustedKeys -Force

Invoke-Checked "Verify signed runtime pack set" @(
    $Python, $Verifier,
    "--manifest", $Manifest,
    "--signature", "$Manifest.sig",
    "--trusted-keys", $OutputTrustedKeys,
    "--archives-dir", $OutputDir,
    "--output", (Join-Path $OutputDir "runtime-pack-verification.json")
)

Write-Host "RUNTIME_PACK_SET_READY output=$OutputDir manifest=$Manifest"
