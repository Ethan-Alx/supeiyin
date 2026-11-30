# SuPeiYin Current State

Updated: 2026-09-01

## Repository identity

- Canonical path: `C:\\Users\\30869\\AppData\\Roaming\\Antigravity\\User\\supeiyin`
- Current source version: `3.0.1` controlled internal patch
- Field version used by colleagues: primarily `2.9.5`
- Branch: `codex/v3.0-reliability-recovery`
- Latest business-code commit: the clean commit used by `packaging/build-identity.json`; documentation-only commits may follow it
- Baseline tag: `v2.9.0-baseline`
- Remote: not configured
- Worktree: must be clean before the 3.0.1 internal build; generated build identity, binaries and benchmark reports are ignored build outputs

The active implementation and acceptance contract is
`docs/roadmap/active/v3.0-reliability-recovery-upgrade-plan.md`. The plan remains
active until its build-bound field matrix and stable promotion gates pass.

## Current source verification

Pre-package source verification on 2026-09-01 for the 3.0.1 internal patch:

- Sidecar/backend: `584 passed, 2 skipped`; the two skipped tests require the final frozen Sidecar and guardian paths and are run after packaging.
- Ruff: passed.
- Frontend: `69 passed`.
- Rust/Tauri: `18 passed`.
- Rust formatting: passed.
- Playwright: `14 passed`, including submission reconciliation, safe parameter memory, drag/drop and 1366×768, 1200×800 and 1080×720.
- Vite/TypeScript production build: passed.
- npm, Python and Rust dependency audits: passed with zero unreviewed vulnerabilities.
- Ordinary release consistency, frozen executable smoke and desktop lifecycle must be rerun against the final 3.0.1 package.

The subtitle pipeline source version is `3.4.1`. Six language fixtures execute
timing mapping, layout, SRT publication and readback. A synthetic Korean timeline
exceeds two hours. These are automated development signals, not a substitute for
the required real long-audio and hardware matrix.

The 3.4.1 patch prevents final German/Latin flash-cue repair from cascading into
catastrophically wide, minute-scale cues. Gross local-alignment failures that begin
at canonical source offset zero are now classified as likely source/audio mismatch,
block unchanged retries and require replacing or verifying the source or audio.

Real-account validation used the reported 41,895-character German source and a
fresh Azure Batch synthesis: local alignment reached 0.9913 mapping confidence and
published 1,219 contiguous cues with no word split, overlap, flash cue or hard
quality issue. The reported 14,150-character Japanese source also passed against
fresh matching audio, including a 1,907.9-second speed-matched copy, at 0.9731
confidence with full source coverage and no hard quality issue. Therefore the
reported Japanese 0.1393/offset-zero failure remains evidence that the coworker's
imported audio content does not match that exact source, rather than a Japanese
pipeline or duration defect.

The German path covers synthesis-time Azure word boundaries, subtitle-only local
alignment with a Whisper `de` hint, abbreviations/titles, German quotes, umlauts,
`ß` and word-boundary-safe layout. The synthesis and subtitle-only forms share the
same Chinese/English/Spanish/German/Japanese/Korean catalog.

A real Azure qualification run on Windows 11 Pro with an RTX 4060 completed all
12 Chinese/English/Spanish/German/Japanese/Korean REST and Batch cases. REST used
local forced alignment, Batch used Azure word boundaries, and every case then
completed a forced-local rebuild. All initial and rebuilt SRT audits reported
100% normalized source coverage and valid timestamps. The evidence and its hash
are recorded in `docs/releases/3.0.0-dev/internal-qualification-2026-08-29.md`.

Historical subtitle regressions now have sanitized executable fixtures for an
English repeated passage, a 977-character unmatched source run, a Japanese
160-character anchor, Japanese dangling punctuation and German compound/title
boundaries. Mapping failures preserve structured first-failure evidence and can
derive a bounded local-alignment window instead of blindly rerunning an identical
whole-document strategy.

## Implemented development paths

- Authenticated HTTP readiness plus owner-only Windows named-pipe fallback.
- Background recovery, database executor, durable local acceptance, payload-bound
  idempotency and structured queue reasons.
- Batch remote-operation reconciliation and missing-input replacement operations.
- REST exact-span retry and partial-audio validation.
- Cause-driven subtitle RecoveryPlan with persistent fingerprints and scoped repair.
- Versioned alignment runtime staging, verification, activation, rollback and CPU/CUDA
  fallback logic.
- Windows-lock-tolerant ArtifactPublisher and recoverable final publication.
- Preflight diagnostics, event-loop/database observability, safe cache maintenance and
  backend-owned usage accounting.
- Transactional updater guardian, signed-candidate verification and exact-byte stable
  promotion tooling.

## Current generated development identity

The authoritative generated identity is `packaging/build-identity.json`; it must
report `dirty=false` and its `git_commit` must equal `git rev-parse HEAD` whenever
the artifacts are qualified. Exact generated identities and benchmark reports are
ignored outputs so this tracked document does not create a self-invalidating hash
cycle. The latest local build remains an unsigned internal build. The user has
explicitly accepted unsigned, manual internal distribution; signing, public updater
and public runtime mirrors are not internal delivery blockers.

All `3.0.0` installers are superseded for this source line and do not contain the
3.4.1 subtitle patch. The distributable candidate must be named for `3.0.1`, report
`dirty=false`, bind its exact clean Git commit and pass the generated artifact and
desktop lifecycle checks. The config-deserialization regression test continues to
protect against the earlier updater plugin startup panic.
The build-bound real Azure report has SHA-256
`D92106ED344585C3C6B434C0F13FBBEE55EA3B0E76D072FF15146FBFD52FA4FA`.
The Azure report predates the Tauri-only startup fix; the Sidecar business path is
unchanged, but the report is not presented as byte-bound proof for the replacement.

The latest clean frozen build passed 0/300/3000 task startup tests with 20 samples
per case (first-page P95 at most 50.704 ms; durable acceptance P95 at most
92.181 ms) and 100 hard-kill recovery cycles across REST, Batch submission,
Batch download, merge and subtitle phases (maximum readable recovery 2.157 s).
A 36.6-second soak smoke also passed with health P95 31.123 ms, no readiness
failures and no sustained monotonic RSS/handle/task/database-queue growth. It is
explicitly marked `smoke_only` and does not satisfy the mandatory 24-hour gate.

Any existing `src-tauri/target/release/bundle/nsis/速配音_3.0.0_x64-setup.exe`
was built before the current 3.0.1 source identity. It must not be used as proof of
current behavior or distributed as the 3.0.1 patch.

## Internal delivery boundary and remaining coverage

- Rebuild app, Sidecar, guardian and installer from the same final clean internal
  commit and rerun the ordinary unsigned release consistency gate.
- Keep internal auto-update disabled and distribute by explicit installer SHA-256.
- Windows 10, CPU/GTX 1060/RTX 5060, Tencent/other security software, network/proxy,
  sleep/wake and 24-hour qualification remain untested; they do not block the
  user-approved controlled internal candidate, but must be tested before claiming
  support for those environments.
- Authenticode, signed updater/runtime packs and immutable RC promotion remain future
  stable/public-release requirements only.

## Documentation route

1. `CONTEXT.md`
2. `docs/handoff/current-state.md`
3. `docs/roadmap/active/v3.0-reliability-recovery-upgrade-plan.md`
4. `docs/audits/current/v3.0-latest-version-and-plan-completion-audit-2026-08-28.md`
5. `docs/product/known-limits.md`
6. `docs/operations/release-engineering-runbook.md`

Do not scan `docs/archive/` unless provenance or regression history is explicitly needed.
