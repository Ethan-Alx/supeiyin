param(
    [Parameter(Mandatory = $true)]
    [string]$UpdaterEndpoint,

    [Parameter(Mandatory = $true)]
    [string]$UpdaterBundleBaseUrl,

    [Parameter(Mandatory = $true)]
    [string]$UpdaterPublicKey,

    [Parameter(Mandatory = $true)]
    [string]$SignToolPath,

    [Parameter(Mandatory = $true)]
    [string]$CertificateThumbprint,

    [Parameter(Mandatory = $true)]
    [string]$TimestampUrl,

    [string]$OutputDir = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$Root = Split-Path -Parent $PSScriptRoot
$Version = (Get-Content -LiteralPath (Join-Path $Root "version.json") -Raw -Encoding UTF8 |
    ConvertFrom-Json).version
if ($Version -notmatch '^\d+\.\d+\.\d+$') {
    throw (
        "Stable release requires a final semantic version (for example 3.0.0); " +
        "the current source is a prerelease: $Version"
    )
}
$RequestedOutputDir = $OutputDir
$FinalOutput = ""
$StagingOutput = ""
$Overlay = ""
$UpdaterManifest = ""
$EvidenceDir = ""
$Guardian = Join-Path $Root "src-tauri\target\release\supeiyin-update-guardian.exe"

function Sign-StableBinary {
    param([Parameter(Mandatory = $true)][string]$Path)
    & $SignToolPath sign /sha1 $CertificateThumbprint /fd sha256 /tr $TimestampUrl /td sha256 $Path
    if ($LASTEXITCODE -ne 0) {
        throw "Authenticode signing failed: $Path"
    }
    & $SignToolPath verify /pa /all $Path
    if ($LASTEXITCODE -ne 0) {
        throw "Authenticode verification failed: $Path"
    }
}

foreach ($url in @($UpdaterEndpoint, $UpdaterBundleBaseUrl, $TimestampUrl)) {
    if (-not $url.StartsWith("https://", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Stable release endpoints and timestamp URL must use HTTPS: $url"
    }
}
if (-not (Test-Path -LiteralPath $SignToolPath -PathType Leaf)) {
    throw "signtool.exe is missing: $SignToolPath"
}
if (-not $env:TAURI_SIGNING_PRIVATE_KEY) {
    throw "TAURI_SIGNING_PRIVATE_KEY is required to sign updater artifacts."
}

Push-Location $Root
try {
    $Dirty = git status --porcelain --untracked-files=all -- .
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to inspect Git worktree."
    }
    if ($Dirty) {
        throw "Stable release must start from a clean Git worktree."
    }
    $SourceCommit = (git rev-parse HEAD).Trim()
    $ExactTag = (git describe --tags --exact-match 2>$null)
    if ($LASTEXITCODE -ne 0 -or $ExactTag.Trim() -ne "v$Version") {
        throw "Stable release commit must have exact tag v$Version."
    }
    $FinalOutput = if ($RequestedOutputDir) {
        [System.IO.Path]::GetFullPath($RequestedOutputDir)
    } else {
        Join-Path $Root "build\release-candidates\$Version\$SourceCommit"
    }
    if (Test-Path -LiteralPath $FinalOutput) {
        throw "Stable release output already exists and will not be overwritten: $FinalOutput"
    }
    $ShortCommit = $SourceCommit.Substring(0, 12)
    $StagingOutput = Join-Path `
        $Root `
        "build\release-staging\$Version-$ShortCommit-$PID"
    if (Test-Path -LiteralPath $StagingOutput) {
        throw "Stable release staging output already exists: $StagingOutput"
    }
    $Overlay = Join-Path $StagingOutput "tauri.stable.conf.json"
    $UpdaterManifest = Join-Path $StagingOutput "latest.json"
    $EvidenceDir = Join-Path $StagingOutput "evidence"
    New-Item -ItemType Directory -Path $StagingOutput, $EvidenceDir -Force | Out-Null
    $OverlayPayload = [ordered]@{
        bundle = [ordered]@{
            createUpdaterArtifacts = $true
            windows = [ordered]@{
                certificateThumbprint = $CertificateThumbprint
                digestAlgorithm = "sha256"
                timestampUrl = $TimestampUrl
            }
        }
        plugins = [ordered]@{
            updater = [ordered]@{
                pubkey = $UpdaterPublicKey
                endpoints = @($UpdaterEndpoint)
                windows = [ordered]@{ installMode = "passive" }
            }
        }
    }
    $OverlayPayload | ConvertTo-Json -Depth 8 |
        Set-Content -LiteralPath $Overlay -Encoding UTF8

    $env:SUPEIYIN_BUILD_CHANNEL = "stable"
    $env:SUPEIYIN_RELEASE_SOURCE_COMMIT = $SourceCommit
    $env:SUPEIYIN_SIGNTOOL_PATH = $SignToolPath
    $env:SUPEIYIN_WINDOWS_CERTIFICATE_THUMBPRINT = $CertificateThumbprint
    $env:SUPEIYIN_WINDOWS_TIMESTAMP_URL = $TimestampUrl
    $env:INKFORGE_RUNTIME_REQUIRE_SIGNATURE = "1"
    if (-not $env:SOURCE_DATE_EPOCH) {
        $env:SOURCE_DATE_EPOCH = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds().ToString()
    }

    cargo build `
        --manifest-path (Join-Path $Root "src-tauri\Cargo.toml") `
        --release `
        --bin supeiyin-update-guardian
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $Guardian -PathType Leaf)) {
        throw "Transactional update guardian build failed."
    }
    Sign-StableBinary -Path $Guardian

    npm run tauri -- build --config $Overlay
    if ($LASTEXITCODE -ne 0) {
        throw "Tauri stable build failed with exit code $LASTEXITCODE"
    }

    $BundleRoot = Join-Path $Root "src-tauri\target\release\bundle\nsis"
    $Installer = Get-ChildItem -LiteralPath $BundleRoot -Filter "*-setup.exe" |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1
    if (-not $Installer) {
        throw "Stable NSIS installer was not generated."
    }
    $GeneratedNsis = Join-Path $Root "src-tauri\target\release\nsis\x64\installer.nsi"
    if (-not (Test-Path -LiteralPath $GeneratedNsis -PathType Leaf)) {
        throw "Generated Tauri NSIS script is missing: $GeneratedNsis"
    }
    uv run --project sidecar python `
        (Join-Path $Root "tools\prepare_transactional_nsis.py") `
        --input $GeneratedNsis `
        --guardian $Guardian
    if ($LASTEXITCODE -ne 0) {
        throw "Transactional NSIS patch failed."
    }
    $MakeNsis = if ($env:SUPEIYIN_MAKENSIS_PATH) {
        $env:SUPEIYIN_MAKENSIS_PATH
    } else {
        Join-Path $env:LOCALAPPDATA "tauri\NSIS\Bin\makensis.exe"
    }
    if (-not (Test-Path -LiteralPath $MakeNsis -PathType Leaf)) {
        throw "makensis.exe is missing: $MakeNsis"
    }
    $RebuiltInstaller = Join-Path (Split-Path -Parent $GeneratedNsis) "nsis-output.exe"
    Remove-Item -LiteralPath $RebuiltInstaller -Force -ErrorAction SilentlyContinue
    Push-Location (Split-Path -Parent $GeneratedNsis)
    try {
        & $MakeNsis /WX (Split-Path -Leaf $GeneratedNsis)
        if ($LASTEXITCODE -ne 0) {
            throw "Transactional NSIS rebuild failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        Pop-Location
    }
    if (-not (Test-Path -LiteralPath $RebuiltInstaller -PathType Leaf)) {
        throw "Transactional NSIS rebuild did not produce an installer: $RebuiltInstaller"
    }
    Copy-Item -LiteralPath $RebuiltInstaller -Destination $Installer.FullName -Force

    # Tauri v2 `createUpdaterArtifacts = true` signs the NSIS installer itself.
    # `.nsis.zip` belongs to the v1Compatible output contract.
    $UpdateBundle = $Installer
    Sign-StableBinary -Path $Installer.FullName
    $UpdateSignature = "$($UpdateBundle.FullName).sig"
    Remove-Item -LiteralPath $UpdateSignature -Force -ErrorAction SilentlyContinue
    npm run tauri -- signer sign $UpdateBundle.FullName
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $UpdateSignature -PathType Leaf)) {
        throw "Tauri updater re-signing failed: $UpdateSignature"
    }

    $UpdateUrl = "$($UpdaterBundleBaseUrl.TrimEnd('/'))/$($UpdateBundle.Name)"
    uv run --project sidecar python `
        (Join-Path $Root "tools\write_tauri_update_manifest.py") `
        --root $Root `
        --version $Version `
        --platform windows-x86_64 `
        --url $UpdateUrl `
        --signature-file $UpdateSignature `
        --bundle $UpdateBundle.FullName `
        --output $UpdaterManifest
    if ($LASTEXITCODE -ne 0) {
        throw "Updater manifest generation failed."
    }

    $Application = Join-Path $Root "src-tauri\target\release\supeiyin.exe"
    $SidecarBinary = Join-Path `
        $Root `
        "src-tauri\binaries\supeiyin-sidecar-x86_64-pc-windows-msvc.exe"
    $ResourceManifest = Join-Path $Root "src-tauri\resources\resource-manifest.json"

    uv run --project sidecar python `
        (Join-Path $Root "tools\write_sbom.py") `
        --output (Join-Path $EvidenceDir "sbom.cdx.json")
    if ($LASTEXITCODE -ne 0) { throw "SBOM generation failed." }
    Copy-Item -LiteralPath (Join-Path $Root "docs\releases\$Version\release-notes.md") `
        -Destination (Join-Path $EvidenceDir "release-notes.md") -Force

    uv run --project sidecar python `
        (Join-Path $Root "tools\verify_release_artifacts.py") `
        --root $Root `
        --installer $Installer.FullName `
        --app $Application `
        --sidecar $SidecarBinary `
        --guardian $Guardian `
        --manifest $ResourceManifest `
        --sbom (Join-Path $EvidenceDir "sbom.cdx.json") `
        --updater-bundle $UpdateBundle.FullName `
        --updater-signature $UpdateSignature `
        --updater-public-key $UpdaterPublicKey `
        --require-signatures
    if ($LASTEXITCODE -ne 0) {
        throw "Authoritative signed release artifact gate failed."
    }

    uv run --project sidecar python `
        (Join-Path $Root "tools\write_release_provenance.py") `
        --root $Root `
        --output (Join-Path $EvidenceDir "provenance.json") `
        --installer $Installer.FullName `
        --app $Application `
        --sidecar $SidecarBinary `
        --guardian $Guardian `
        --manifest $ResourceManifest `
        --sbom (Join-Path $EvidenceDir "sbom.cdx.json") `
        --updater-bundle $UpdateBundle.FullName `
        --updater-signature $UpdateSignature `
        --updater-public-key $UpdaterPublicKey `
        --require-signatures
    if ($LASTEXITCODE -ne 0) { throw "Provenance generation failed." }

    uv run --project sidecar python `
        (Join-Path $Root "tools\check_release_consistency.py") `
        --strict `
        --source-commit $SourceCommit `
        --tauri-config $Overlay `
        --updater-manifest $UpdaterManifest `
        --evidence-dir $EvidenceDir
    if ($LASTEXITCODE -ne 0) { throw "Strict release consistency gate failed." }

    $ArtifactDir = Join-Path $StagingOutput "artifacts"
    New-Item -ItemType Directory -Path $ArtifactDir -Force | Out-Null
    Copy-Item -LiteralPath $Installer.FullName -Destination $ArtifactDir
    if ($UpdateBundle.FullName -ne $Installer.FullName) {
        Copy-Item -LiteralPath $UpdateBundle.FullName -Destination $ArtifactDir
    }
    Copy-Item -LiteralPath $UpdateSignature -Destination $ArtifactDir
    Copy-Item -LiteralPath $Application -Destination $ArtifactDir
    Copy-Item -LiteralPath $SidecarBinary -Destination $ArtifactDir
    Copy-Item -LiteralPath $Guardian -Destination $ArtifactDir
    Copy-Item -LiteralPath $ResourceManifest -Destination $ArtifactDir
    foreach ($RuntimeEvidence in @(
        (Join-Path $Root "sidecar\local_subtitle_aligner\resources\runtime_pack_manifest.json"),
        (Join-Path $Root "sidecar\local_subtitle_aligner\resources\runtime_pack_manifest.json.sig"),
        (Join-Path $Root "sidecar\local_subtitle_aligner\resources\runtime_manifest_keys.json")
    )) {
        if (-not (Test-Path -LiteralPath $RuntimeEvidence -PathType Leaf)) {
            throw "Stable runtime evidence is missing: $RuntimeEvidence"
        }
        Copy-Item -LiteralPath $RuntimeEvidence -Destination $ArtifactDir
    }

    uv run --project sidecar python `
        (Join-Path $Root "tools\release_candidate_manifest.py") `
        --candidate-dir $StagingOutput `
        --write `
        --build-identity (Join-Path $Root "packaging\build-identity.json")
    if ($LASTEXITCODE -ne 0) {
        throw "Immutable release candidate manifest generation failed."
    }
    $CandidateManifest = Join-Path $StagingOutput "candidate-manifest.json"
    $CandidateManifestSignature = Join-Path $StagingOutput "candidate-manifest.json.sig"
    Remove-Item -LiteralPath $CandidateManifestSignature -Force -ErrorAction SilentlyContinue
    npm run tauri -- signer sign $CandidateManifest
    if (
        $LASTEXITCODE -ne 0 -or
        -not (Test-Path -LiteralPath $CandidateManifestSignature -PathType Leaf)
    ) {
        throw "Release candidate manifest signing failed: $CandidateManifestSignature"
    }
    uv run --project sidecar python `
        (Join-Path $Root "tools\release_candidate_manifest.py") `
        --candidate-dir $StagingOutput `
        --verify `
        --signature $CandidateManifestSignature `
        --public-key $UpdaterPublicKey
    if ($LASTEXITCODE -ne 0) {
        throw "Signed release candidate verification failed."
    }

    New-Item -ItemType Directory -Path (Split-Path -Parent $FinalOutput) -Force |
        Out-Null
    Move-Item -LiteralPath $StagingOutput -Destination $FinalOutput
    $FinalArtifactDir = Join-Path $FinalOutput "artifacts"
    Write-Host (
        "SIGNED_RELEASE_CANDIDATE_READY output=$FinalOutput " +
        "installer=$(Join-Path $FinalArtifactDir $Installer.Name) " +
        "updater=$(Join-Path $FinalArtifactDir $UpdateBundle.Name) " +
        "manifest=$(Join-Path $FinalOutput 'latest.json') " +
        "candidate_manifest=$(Join-Path $FinalOutput 'candidate-manifest.json')"
    )
}
finally {
    Pop-Location
}
