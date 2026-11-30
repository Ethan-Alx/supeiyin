# SuPeiYin 3.1.6 — internal rebuild (2026-11-30)

This release archives the latest local source and rebuilds the Windows x64 installer from it. The previous GitHub main branch contained 3.0.0 source and no release assets.

The rebuild includes the post-September 3.1.6 fix for Word documents with missing NULL image relationships. The source document stays unchanged, and Chinese, English, Spanish, Japanese and Korean text remains intact. The packaged application's preflight endpoint was tested with this malformed-document case.

## Verification

- Backend: 938 passed; the two optional frozen tests were subsequently run separately and both passed.
- Frontend: 74 passed. Browser: 33 passed, including 1366x768, 1200x800 and 1080x720 layouts. Rust: 24 passed.
- Current frontend and Windows installer rebuilt successfully.
- Version consistency, artifact hashes, frozen DOCX import and two desktop start/stop generations passed.
- SHA256SUMS.txt covers the installer, source ZIP, source manifest, validation record and SBOM. GitHub upload digests and downloaded bytes are checked before local cleanup.

## Release limitations

This is an **unsigned internal prerelease**, not a qualified stable release. The current dependency release gate does **not** pass:

- Development npm dependencies `source-map-js` and `vite` have high-severity advisory findings. The separate npm production audit reports zero findings.
- Production Python dependencies: `anyio` 4.14.0 has PYSEC-2026-4023/4024/4025 (fixed in 4.14.2); `certifi` 2026.6.17 has PYSEC-2026-4320 (fixed in 2026.10.18). The audit reports the certifi finding twice.
- Rust audit review exceptions for RUSTSEC-2026-0190 and RUSTSEC-2026-0221 expired on 2026-10-31; the gate rejects them. They were not renewed for this archive.
- No new Azure synthesis, full acoustic hardware qualification or stable signing was performed.

The embedded build identity retains the original local base commit and marks the working tree dirty. `SOURCE-MANIFEST.json` associates the actual current files with the uploaded source commit. The older September evidence describes a different build and is retained as historical documentation only. Raw diagnostics, real manuscripts/audio, local credentials and account databases are not included in this public archive; references to those local historical evidence files may therefore be unavailable.

Build ID: `3.1.6-d9cc9867df6e-20261130T011603487Z`.

Installer SHA-256: `477d37eeea179119d331cdb0994703c0d067a85df48b3d0510c35a9bb5e69bd9`.
