param(
    [Parameter(Mandatory = $true)]
    [string]$CandidateDir,

    [Parameter(Mandatory = $true)]
    [string]$QualificationDir,

    [string]$OutputDir = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$Root = Split-Path -Parent $PSScriptRoot
$Candidate = [System.IO.Path]::GetFullPath($CandidateDir)
$Qualification = [System.IO.Path]::GetFullPath($QualificationDir)
$CandidateManifest = Join-Path $Candidate "candidate-manifest.json"
$CandidateSignature = Join-Path $Candidate "candidate-manifest.json.sig"
$StableConfig = Join-Path $Candidate "tauri.stable.conf.json"

function Get-Sha256Hex {
    param([Parameter(Mandatory = $true)][string]$Path)
    $Stream = [System.IO.File]::OpenRead($Path)
    try {
        $Hasher = [System.Security.Cryptography.SHA256]::Create()
        try {
            return ([System.BitConverter]::ToString($Hasher.ComputeHash($Stream))).Replace("-", "").ToLowerInvariant()
        }
        finally {
            $Hasher.Dispose()
        }
    }
    finally {
        $Stream.Dispose()
    }
}

foreach ($RequiredFile in @($CandidateManifest, $CandidateSignature, $StableConfig)) {
    if (-not (Test-Path -LiteralPath $RequiredFile -PathType Leaf)) {
        throw "Release candidate evidence is missing: $RequiredFile"
    }
}
if (-not (Test-Path -LiteralPath $Qualification -PathType Container)) {
    throw "Qualification evidence directory is missing: $Qualification"
}

$StablePayload = Get-Content -LiteralPath $StableConfig -Raw -Encoding UTF8 |
    ConvertFrom-Json
$UpdaterPublicKey = [string]$StablePayload.plugins.updater.pubkey
if (-not $UpdaterPublicKey) {
    throw "Release candidate does not contain an updater public key."
}

Push-Location $Root
try {
    uv run --project sidecar python `
        (Join-Path $Root "tools\release_candidate_manifest.py") `
        --candidate-dir $Candidate `
        --verify `
        --signature $CandidateSignature `
        --public-key $UpdaterPublicKey
    if ($LASTEXITCODE -ne 0) {
        throw "Release candidate signature or file identity is invalid."
    }

    $ManifestPayload = Get-Content -LiteralPath $CandidateManifest -Raw -Encoding UTF8 |
        ConvertFrom-Json
    $Identity = $ManifestPayload.build_identity
    if (
        -not $Identity -or
        $Identity.dirty -or
        [string]$Identity.build_channel -ne "stable" -or
        -not $Identity.build_id -or
        -not $Identity.git_commit
    ) {
        throw "Release candidate identity is not a clean stable identity."
    }
    $Version = [string]$Identity.product_version
    $BuildId = [string]$Identity.build_id
    $GitCommit = [string]$Identity.git_commit
    $CandidateManifestSha256 = Get-Sha256Hex -Path $CandidateManifest

    $StagingRoot = Join-Path $Root "build\release-promotion-staging"
    $FinalOutput = if ($OutputDir) {
        [System.IO.Path]::GetFullPath($OutputDir)
    } else {
        Join-Path $Root "build\release\$Version\$BuildId"
    }
    if (Test-Path -LiteralPath $FinalOutput) {
        throw "Stable release output already exists and will not be overwritten: $FinalOutput"
    }
    $StagingOutput = Join-Path $StagingRoot "$BuildId-$PID"
    if (Test-Path -LiteralPath $StagingOutput) {
        throw "Stable promotion staging output already exists: $StagingOutput"
    }
    New-Item -ItemType Directory -Path $StagingOutput -Force | Out-Null

    $QualificationReport = Join-Path $StagingOutput "qualification-report.json"
    uv run --project sidecar python `
        (Join-Path $Root "tools\verify_release_qualification.py") `
        --evidence-dir $Qualification `
        --expected-build-id $BuildId `
        --expected-git-commit $GitCommit `
        --expected-candidate-manifest-sha256 $CandidateManifestSha256 `
        --output $QualificationReport
    if ($LASTEXITCODE -ne 0) {
        throw "Release candidate field qualification is incomplete or invalid."
    }

    $CandidateCopy = Join-Path $StagingOutput "candidate"
    Copy-Item -LiteralPath $Candidate -Destination $CandidateCopy -Recurse
    uv run --project sidecar python `
        (Join-Path $Root "tools\release_candidate_manifest.py") `
        --candidate-dir $CandidateCopy `
        --verify `
        --signature (Join-Path $CandidateCopy "candidate-manifest.json.sig") `
        --public-key $UpdaterPublicKey
    if ($LASTEXITCODE -ne 0) {
        throw "Copied release candidate no longer matches its signed manifest."
    }

    $QualificationCopy = Join-Path $StagingOutput "qualification"
    Copy-Item -LiteralPath $Qualification -Destination $QualificationCopy -Recurse
    $PromotionPayload = [ordered]@{
        schema_version = 1
        promoted_at = [DateTimeOffset]::UtcNow.ToString("O")
        build_identity = $Identity
        candidate_manifest_sha256 = $CandidateManifestSha256
        qualification_report_sha256 = Get-Sha256Hex -Path $QualificationReport
    }
    $PromotionPayload | ConvertTo-Json -Depth 8 |
        Set-Content -LiteralPath (Join-Path $StagingOutput "promotion.json") -Encoding UTF8

    New-Item -ItemType Directory -Path (Split-Path -Parent $FinalOutput) -Force |
        Out-Null
    Move-Item -LiteralPath $StagingOutput -Destination $FinalOutput
    Write-Host (
        "STABLE_RELEASE_READY output=$FinalOutput " +
        "build_id=$BuildId commit=$GitCommit"
    )
}
finally {
    Pop-Location
}
