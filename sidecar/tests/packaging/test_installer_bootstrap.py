from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_nsis_postinstall_defers_large_subtitle_runtime_to_the_application() -> None:
    hooks = (ROOT / "src-tauri" / "windows" / "installer-hooks.nsh").read_text(
        encoding="utf-8"
    )

    assert "NSIS_HOOK_POSTINSTALL" in hooks
    assert "vc_redist.x64.exe" in hooks
    assert "$INSTDIR\\resources\\redist\\vc_redist.x64.exe" in hooks
    assert "Invoke-WebRequest" not in hooks
    assert "--bootstrap-runtime" not in hooks
    assert "Subtitle runtime downloads are managed inside SuPeiYin" in hooks
    assert "MessageBox" not in hooks
    assert "Abort" not in hooks


def test_user_manual_is_bundled_with_installer_resources() -> None:
    manual = ROOT / "public" / "速配音操作手册.txt"
    config = json.loads(
        (ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8")
    )

    assert manual.is_file()
    assert "Microsoft Visual C++" in manual.read_text(encoding="utf-8")
    assert any(
        "速配音操作手册.txt" in str(value)
        for value in config["bundle"]["resources"].values()
    )


def test_tauri_bundle_embeds_webview_bootstrapper_and_ffmpeg() -> None:
    config = json.loads(
        (ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8")
    )

    assert config["bundle"]["windows"]["webviewInstallMode"]["type"] == "embedBootstrapper"
    resources = config["bundle"]["resources"]
    assert any("ffmpeg.exe" in str(value) for value in resources.values())
    assert any("vc_redist.x64.exe" in str(value) for value in resources.values())


def test_release_build_keeps_authenticode_gate_when_pwsh_cannot_load_it() -> None:
    build_script = (
        ROOT / "packaging" / "prepare_tauri_build.ps1"
    ).read_text(encoding="utf-8")

    assert "Get-AuthenticodeSignatureInfo" in build_script
    assert "Get-AuthenticodeSignature" in build_script
    assert "System32\\WindowsPowerShell\\v1.0\\powershell.exe" in build_script
    assert "System32\\WindowsPowerShell\\v1.0\\Modules" in build_script
    assert '$vcSignature.Status -ne "Valid"' in build_script
    assert "O=Microsoft Corporation" in build_script


def test_stable_release_runs_the_authoritative_signed_artifact_gate() -> None:
    build_script = (ROOT / "packaging" / "build_stable_release.ps1").read_text(
        encoding="utf-8"
    )

    assert "verify_release_artifacts.py" in build_script
    assert "--require-signatures" in build_script
    assert "--updater-bundle" in build_script
    assert "--updater-signature" in build_script
    assert "--updater-public-key" in build_script
    assert "release_candidate_manifest.py" in build_script
    assert "SIGNED_RELEASE_CANDIDATE_READY" in build_script
    assert "candidate-manifest.json.sig" in build_script
    assert "signer sign $CandidateManifest" in build_script
    assert "--verify" in build_script
    assert "build\\release-candidates" in build_script


def test_stable_promotion_uses_the_exact_qualified_candidate_without_rebuilding() -> None:
    promote_script = (ROOT / "packaging" / "promote_stable_release.ps1").read_text(
        encoding="utf-8"
    )

    assert "release_candidate_manifest.py" in promote_script
    assert "verify_release_qualification.py" in promote_script
    assert "--expected-build-id" in promote_script
    assert "--expected-git-commit" in promote_script
    assert "--expected-candidate-manifest-sha256" in promote_script
    assert "STABLE_RELEASE_READY" in promote_script
    assert "Move-Item" in promote_script
    assert "npm run tauri" not in promote_script
    assert "cargo build" not in promote_script
    assert "build_sidecar" not in promote_script


def test_stable_release_uses_tauri_v2_signed_installer_artifact() -> None:
    build_script = (ROOT / "packaging" / "build_stable_release.ps1").read_text(
        encoding="utf-8"
    )

    assert 'createUpdaterArtifacts = $true' in build_script
    assert '$UpdateBundle = $Installer' in build_script
    assert 'Filter "*.nsis.zip"' not in build_script


def test_stable_release_archives_artifacts_without_overwriting_a_version() -> None:
    build_script = (ROOT / "packaging" / "build_stable_release.ps1").read_text(
        encoding="utf-8"
    )

    assert "Stable release output already exists" in build_script
    assert "Move-Item -LiteralPath $StagingOutput" in build_script
    assert "Copy-Item -LiteralPath $Installer.FullName" in build_script
    assert "$UpdateBundle.FullName -ne $Installer.FullName" in build_script
    assert "Copy-Item -LiteralPath $UpdateSignature" in build_script


def test_stable_build_signs_ffmpeg_before_recording_its_manifest_hash() -> None:
    build_script = (
        ROOT / "packaging" / "prepare_tauri_build.ps1"
    ).read_text(encoding="utf-8")

    copy_index = build_script.index(
        "Copy-Item -LiteralPath $ffmpegSource -Destination $BundledFfmpeg -Force"
    )
    sign_index = build_script.index(
        "Sign-StableReleaseBinary -Path $BundledFfmpeg"
    )
    manifest_index = build_script.index(
        "New-ResourceManifestEntry `\n                -Name \"ffmpeg\""
    )
    assert copy_index < sign_index < manifest_index


def test_release_commands_use_the_locked_sidecar_python_environment() -> None:
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))

    assert package["scripts"]["release:check"].startswith("uv run --project sidecar")
    assert package["scripts"]["release:check:signed"].startswith(
        "uv run --project sidecar"
    )
    for script_name in (
        "release:sbom",
        "release:provenance",
        "release:update-manifest",
    ):
        assert package["scripts"][script_name].startswith(
            "uv run --project sidecar python"
        )

    stable_script = (ROOT / "packaging" / "build_stable_release.ps1").read_text(
        encoding="utf-8"
    )
    assert "sidecar\\.venv\\Scripts\\python.exe" not in stable_script
    assert stable_script.count("uv run --project sidecar python") >= 6


def test_stable_release_rejects_prerelease_source_metadata() -> None:
    stable_script = (ROOT / "packaging" / "build_stable_release.ps1").read_text(
        encoding="utf-8-sig"
    )

    assert "Stable release requires a final semantic version" in stable_script
    assert "^\\d+\\.\\d+\\.\\d+$" in stable_script
