# SuPeiYin v2 Runtime Bootstrap Design

## Goal

Install SuPeiYin on a clean Windows 10/11 RTX 4060 or RTX 5060 computer with one installer action. After installation, Azure TTS and local subtitle repair must work without asking the user to install Python, pip, FFmpeg, CUDA, or a Whisper model manually.

## Chosen Architecture

Use a hybrid installer with deterministic self-bootstrap:

- Bundle the application, frozen sidecar, `uv.exe`, FFmpeg, and the WebView2 bootstrapper.
- Run a sidecar bootstrap command from the NSIS post-install hook.
- Reuse an existing managed runtime only after a full health check.
- Otherwise let bundled `uv.exe` install managed CPython 3.11 and pinned subtitle dependencies into `%LOCALAPPDATA%\InkForgeSubtitleAligner\runtime`.
- On NVIDIA machines, install the pinned CUDA 12.8 PyTorch build and verify `torch.cuda.is_available()`.
- Preload the Whisper `base` model during installation.
- Keep the existing on-demand preparation as a repair path if resources are later deleted or corrupted.

This avoids fragile arbitrary system-Python linkage. A compatible existing app-managed runtime, system FFmpeg, and Whisper cache are detected and reused; unknown Python environments are not trusted merely because `python.exe` exists.

## Alternatives Rejected

1. **Monolithic PyInstaller ML bundle:** reliable offline, but several gigabytes and outside the 150MB installer target.
2. **Ship a zipped virtual environment:** Windows virtual environments contain path-sensitive launchers and are not a stable relocatable distribution contract.
3. **Keep first-subtitle lazy installation:** small installer, but reproduces the coworker failures caused by missing Python, missing pip, dependency conflicts, and hidden long downloads.

## Installer Flow

1. Stop old app and sidecar processes.
2. Copy program files and bundled prerequisites.
3. Invoke `supeiyin-sidecar.exe --bootstrap-runtime` from `NSIS_HOOK_POSTINSTALL`.
4. Detect reusable runtime, FFmpeg, model cache, and NVIDIA GPU.
5. Install or repair only missing components.
6. Run a health check that imports `stable_whisper`, `torch`, and `docx`; on RTX machines it also requires CUDA availability.
7. Preload the model and write an atomic bootstrap-state manifest.
8. Exit zero only when the runtime is usable.

## Subtitle Mapping Fix

The real task `job_1782294813880_3a5d94d7` proves the failure is not an environment mismatch. Stable-ts default alignment produced 97.59% mapping confidence and a 116-character unmatched run. Testing the same audio showed that paragraph-preserving alignment (`original_split=True`) removes most long gaps. The worker will:

- align each TTS chunk independently with paragraph preservation;
- assess canonical coverage and longest unmatched source run per chunk;
- retry poor chunks with a larger token step;
- keep the higher-quality result;
- publish timings only if the aggregate mapping gate passes.

The strict mapping threshold remains a quality guard. The fix improves timing extraction instead of simply raising the threshold.

## Failure Handling

- Network and package failures are logged under the managed runtime and return a non-zero installer bootstrap result.
- Existing healthy resources are never reinstalled.
- Corrupt managed environments are rebuilt atomically.
- Subtitle alignment diagnostics record per-chunk confidence, longest unmatched run, strategy, and elapsed time.
- Audio completion remains independent from subtitle completion.

## Verification

- Unit tests simulate a machine with no system Python and assert bundled `uv` is used.
- Installer-hook tests assert post-install bootstrap and bundled prerequisite paths.
- A regression fixture reproduces the 116-character gap and verifies adaptive strategy selection.
- Frozen sidecar bootstrap is smoke-tested in an isolated runtime directory.
- The final NSIS installer is installed and launched, and its size and SHA256 are recorded.

