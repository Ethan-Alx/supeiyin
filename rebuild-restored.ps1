param([string]$IndexUrl = 'https://pypi.tuna.tsinghua.edu.cn/simple')
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$sourceRoot = $PSScriptRoot
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONPATH = Join-Path $sourceRoot 'sidecar'
$env:UV_INDEX_URL = $IndexUrl
if (!$env:SUPEIYIN_FFMPEG_BUILD_SOURCE) { $env:SUPEIYIN_FFMPEG_BUILD_SOURCE = Join-Path $projectRoot 'app\resources\bin\ffmpeg.exe' }
Push-Location $sourceRoot
try {
    $buildPython = Join-Path $sourceRoot 'sidecar\.venv-local\Scripts\python.exe'
    if (!(Test-Path -LiteralPath $buildPython)) {
        uv venv 'sidecar\.venv-local' --python 3.11
        if ($LASTEXITCODE -ne 0) { throw 'Python environment creation failed.' }
    }
    uv pip install --python $buildPython --requirement 'packaging\requirements-restored-build.txt' --editable sidecar
    if ($LASTEXITCODE -ne 0) { throw 'Build dependency installation failed.' }
    npm ci --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed.' }
    $buildOutput = [IO.Path]::GetFullPath((Join-Path $sourceRoot 'packaging\sidecar'))
    if (!$buildOutput.StartsWith($sourceRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Build cleanup target is outside the source directory.'
    }
    npm run tauri -- build
    if ($LASTEXITCODE -ne 0) { throw 'Desktop build failed.' }
    Write-Output (Join-Path $sourceRoot 'src-tauri\target\release\bundle\nsis')
} finally {
    Pop-Location
}

