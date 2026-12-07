# 3.1.6 internal recovery and refactor archive (2026-12-07)

This archive preserves the recovered source plus the subsequent Gemini refactor and fixes. API routes, persistence stores, subtitle layout/timing, orchestration helpers, Rust desktop helpers, React hooks and styles are split into dedicated modules. PyInstaller explicitly collects the split `supeiyin` modules. The desktop lifecycle probe targets the titled main window instead of a WebView2 helper window.

The earlier recovery fixes for cancellation during the first subtitle database read and LF-dependent runtime lock hashing are included. `rebuild-restored.ps1` preserves the recovered build entry point and pinned build dependency list. Provide `SUPEIYIN_FFMPEG_BUILD_SOURCE` when FFmpeg is not present under the sibling installed `app/resources/bin` directory. The source checkout also needs the Microsoft VC redistributable under `packaging/redist`, obtainable from the installed release resources.

The release attachments contain the current source snapshot, the supplied rebuilt installer, its build identity, a source manifest and validation summary. The installer was built from the local working tree before this archival commit; its embedded identity retains the previous base commit and `dirty=true`.

Verification performed for this upload: 76 frontend tests passed; frozen sidecar and guardian tests passed; two desktop lifecycle generations passed; version consistency and internal artifact verification passed. All 33 browser regressions passed on an isolated preview port. The initial run hit an unrelated directory-listing server already using port 4175; it was an environment collision, not a product test result. See the attached validation summary for backend results. These checks do not qualify this unsigned internal build as a stable release. Azure live synthesis, billing and full acoustic qualification were not performed.

The installed sibling `app` directory was not upgraded by this upload. Use the new release installer to install this build. Real manuscripts, audio, account databases, credentials and raw local diagnostic logs are excluded from this public backup.

