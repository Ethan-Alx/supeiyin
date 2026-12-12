$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$SidecarExe = Join-Path $Root "packaging\sidecar\supeiyin-sidecar.exe"
$TauriBin = Join-Path $Root "src-tauri\binaries\supeiyin-sidecar-x86_64-pc-windows-msvc.exe"
$BundledFfmpeg = Join-Path $Root "src-tauri\resources\ffmpeg.exe"
$VCRedist = Join-Path $Root "packaging\redist\vc_redist.x64.exe"
$Manual = Get-ChildItem -LiteralPath (Join-Path $Root "public") -Filter "*.txt" |
    Select-Object -First 1 -ExpandProperty FullName
$ManualOriginalName = if ($Manual) { Split-Path -Leaf $Manual } else { "user-manual.txt" }
$BundledManual = Join-Path $Root "src-tauri\resources\user-manual.txt"
$BundledManualOriginalName = Join-Path (Join-Path $Root "src-tauri\resources") $ManualOriginalName
$ResourceManifest = Join-Path $Root "src-tauri\resources\resource-manifest.json"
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

function New-ResourceManifestEntry {
    param(
        [string]$Name,
        [string]$SourcePath,
        [string]$BundlePath
    )
    if (!(Test-Path -LiteralPath $SourcePath)) {
        throw "Release resource is missing: $SourcePath"
    }
    $Item = Get-Item -LiteralPath $SourcePath
    [ordered]@{
        name = $Name
        bundle_path = $BundlePath
        source_path = $SourcePath
        size_bytes = $Item.Length
        sha256 = Get-Sha256Hex -Path $SourcePath
    }
}

function Sign-StableReleaseBinary {
    param([string]$Path)
    if ($env:SUPEIYIN_BUILD_CHANNEL -ne "stable") {
        return
    }
    $SignTool = $env:SUPEIYIN_SIGNTOOL_PATH
    $Thumbprint = $env:SUPEIYIN_WINDOWS_CERTIFICATE_THUMBPRINT
    $TimestampUrl = $env:SUPEIYIN_WINDOWS_TIMESTAMP_URL
    foreach ($value in @($SignTool, $Thumbprint, $TimestampUrl)) {
        if (!$value) {
            throw "Stable build requires signtool, certificate thumbprint and RFC3161 timestamp URL."
        }
    }
    if (!(Test-Path -LiteralPath $SignTool -PathType Leaf)) {
        throw "Windows signtool is missing: $SignTool"
    }
    if (!$TimestampUrl.StartsWith("https://", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Stable build timestamp URL must use HTTPS."
    }
    & $SignTool sign /sha1 $Thumbprint /fd SHA256 /tr $TimestampUrl /td SHA256 $Path
    if ($LASTEXITCODE -ne 0) {
        throw "Authenticode signing failed for $Path"
    }
    & $SignTool verify /pa /all $Path
    if ($LASTEXITCODE -ne 0) {
        throw "Authenticode verification failed after signing $Path"
    }
}

function Get-AuthenticodeSignatureInfo {
    param([string]$Path)
    try {
        $Signature = Get-AuthenticodeSignature -LiteralPath $Path -ErrorAction Stop
        return [pscustomobject]@{
            Status = [string]$Signature.Status
            Subject = [string]$Signature.SignerCertificate.Subject
        }
    }
    catch {
        # PowerShell 7 installations can expose the Windows-only cmdlet while
        # failing to autoload Microsoft.PowerShell.Security. Keep the signature
        # gate by delegating only this check to inbox Windows PowerShell.
        $WindowsPowerShell = Join-Path `
            $env:SystemRoot `
            "System32\WindowsPowerShell\v1.0\powershell.exe"
        if (!(Test-Path -LiteralPath $WindowsPowerShell)) {
            throw "Cannot load Authenticode verification and Windows PowerShell is unavailable."
        }
        $OriginalModulePath = $env:PSModulePath
        try {
            $env:PSModulePath = Join-Path `
                $env:SystemRoot `
                "System32\WindowsPowerShell\v1.0\Modules"
            $SignatureJson = & $WindowsPowerShell `
                -NoProfile `
                -NonInteractive `
                -Command `
                "& { `$sig = Get-AuthenticodeSignature -LiteralPath `$args[0]; [pscustomobject]@{ Status = [string]`$sig.Status; Subject = [string]`$sig.SignerCertificate.Subject } | ConvertTo-Json -Compress }" `
                $Path
        }
        finally {
            $env:PSModulePath = $OriginalModulePath
        }
        if ($LASTEXITCODE -ne 0 -or !$SignatureJson) {
            throw "Windows PowerShell could not verify the Authenticode signature."
        }
        return (($SignatureJson -join "`n") | ConvertFrom-Json)
    }
}

Push-Location $Root
try {
    npm.cmd run build
    if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath (Join-Path $Root "dist\index.html"))) {
        throw "Frontend production build failed."
    }
    powershell -NoProfile -ExecutionPolicy Bypass -File .\packaging\build_sidecar.ps1
    if ($LASTEXITCODE -ne 0) {
        throw "sidecar build failed with exit code $LASTEXITCODE"
    }
    if (!(Test-Path -LiteralPath $SidecarExe)) {
        throw "sidecar exe not found after build: $SidecarExe"
    }
    Sign-StableReleaseBinary -Path $SidecarExe
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $TauriBin) | Out-Null
    Copy-Item -LiteralPath $SidecarExe -Destination $TauriBin -Force

    $ffmpegCandidates = @(
        @(
            $env:SUPEIYIN_FFMPEG_BUILD_SOURCE,
            (Join-Path $env:LOCALAPPDATA "InkForgeSubtitleAligner\bin\ffmpeg.exe"),
            (Join-Path $env:LOCALAPPDATA "InkForgeSubtitleAligner\runtime\bin\ffmpeg.exe"),
            (Join-Path $env:LOCALAPPDATA "com.inkforge.supeiyin\resources\bin\ffmpeg.exe")
        ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }
    )
    if ($ffmpegCandidates.Count -eq 0) {
        throw "FFmpeg build resource is missing. Set SUPEIYIN_FFMPEG_BUILD_SOURCE or prepare the shared runtime first."
    }
    $ffmpegSource = $ffmpegCandidates[0]
    if ((Get-Item -LiteralPath $ffmpegSource).Length -lt 1MB) {
        throw "FFmpeg build resource is invalid: $ffmpegSource"
    }
    if (!(Test-Path -LiteralPath $VCRedist)) {
        throw "Microsoft Visual C++ redistributable is missing: $VCRedist"
    }
    if ((Get-Item -LiteralPath $VCRedist).Length -lt 10MB) {
        throw "Microsoft Visual C++ redistributable is invalid: $VCRedist"
    }
    $vcSignature = Get-AuthenticodeSignatureInfo -Path $VCRedist
    if (
        $vcSignature.Status -ne "Valid" -or
        !$vcSignature.Subject.Contains("O=Microsoft Corporation")
    ) {
        throw "Microsoft Visual C++ redistributable signature is not valid."
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $BundledFfmpeg) | Out-Null
    Copy-Item -LiteralPath $ffmpegSource -Destination $BundledFfmpeg -Force
    Sign-StableReleaseBinary -Path $BundledFfmpeg
    if (!$Manual) {
        throw "User manual resource is missing under public/*.txt"
    }
    Copy-Item -LiteralPath $Manual -Destination $BundledManual -Force
    Copy-Item -LiteralPath $Manual -Destination $BundledManualOriginalName -Force

    $generatedAt = if ($env:SOURCE_DATE_EPOCH) {
        [DateTimeOffset]::FromUnixTimeSeconds([long]$env:SOURCE_DATE_EPOCH).
            ToUniversalTime().
            ToString("o")
    } else {
        (Get-Date).ToUniversalTime().ToString("o")
    }
    if (!(Test-Path -LiteralPath $BuildIdentityPath)) {
        throw "Build identity is missing after sidecar build: $BuildIdentityPath"
    }
    $buildIdentity = Get-Content -LiteralPath $BuildIdentityPath -Raw -Encoding UTF8 |
        ConvertFrom-Json
    $manifest = [ordered]@{
        schema_version = 1
        generated_at = $generatedAt
        build_identity = $buildIdentity
        resources = @(
            New-ResourceManifestEntry `
                -Name "supeiyin-sidecar" `
                -SourcePath $TauriBin `
                -BundlePath "binaries/supeiyin-sidecar-x86_64-pc-windows-msvc.exe"
            New-ResourceManifestEntry `
                -Name "ffmpeg" `
                -SourcePath $BundledFfmpeg `
                -BundlePath "resources/bin/ffmpeg.exe"
            New-ResourceManifestEntry `
                -Name "microsoft-vc-redist-x64" `
                -SourcePath $VCRedist `
                -BundlePath "resources/redist/vc_redist.x64.exe"
            New-ResourceManifestEntry `
                -Name "user-manual" `
                -SourcePath $BundledManual `
                -BundlePath "resources/user-manual.txt"
            New-ResourceManifestEntry `
                -Name "user-manual-original-name" `
                -SourcePath $BundledManualOriginalName `
                -BundlePath ("resources/" + $ManualOriginalName)
        )
    }
    $manifest |
        ConvertTo-Json -Depth 5 |
        Set-Content -LiteralPath $ResourceManifest -Encoding UTF8
}
finally {
    Pop-Location
}
