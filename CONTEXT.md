# SuPeiYin Current Context

This document describes the current repository, not the desired future architecture. Update it when shipped code or accepted terminology changes.

## Product

The [3.2.0 internal build](docs/releases/3.2.0/README.md) was verified on 2026-12-12. It is archived as an unsigned internal prerelease under v3.2.0-internal.20261212. The following paragraphs record previous builds.

The 2026-11-30 snapshot and internal installer rebuild were archived on GitHub. This includes the post-September DOCX NULL image-relationship import fix. Current regression and artifact checks passed, but dependency audits did not; this is not stable qualification. See [current archive verification](docs/releases/3.1.6/rebuild-20261130/README.md). The September build and evidence below describe the prior installer.

The September source and verified internal installer were 3.1.6 (subtitle pipeline 3.6.0, layout solver 3), build 3.1.6-d9cc9867df6e-20260917T073925272Z. Four supplied failures passed the frozen server, including manual low-coverage repair; normal ZIP, independent audio/manuscript and three concurrent interrupted-task recoveries also passed. Evidence and limits are under docs/releases/3.1.6. This is an unsigned internal build, not public stable qualification. The 3.1.5 record below is historical verification.

SuPeiYin is a Windows desktop application for long-form Azure text-to-speech synthesis and source-faithful subtitle generation. Version metadata is owned by `version.json`; package manifests and release artifacts must match it.

The supported user paths are:

- Azure REST synthesis, including recovery of failed source chunks.
- Azure Batch synthesis, including polling, resumable result download, extraction, and artifact assembly.
- Subtitle-only local forced alignment from an existing audio file and source document.
- Subtitle repair for a completed audio artifact without repeating synthesis.
- Import of known Azure Batch result directories/ZIPs, with validated word timing reuse.
- Account, voice capability, usage ledger, diagnostics, and local runtime management.

## Runtime Shape

- `src/`: React 19 and TypeScript desktop UI built with Vite.
- `src-tauri/`: Tauri 2 Rust shell, process lifecycle, desktop integration, and packaging boundary.
- `sidecar/supeiyin/api/`: FastAPI application and desktop-facing HTTP interface.
- `sidecar/supeiyin/engine/`: job preparation, scheduling, REST/Batch orchestration, recovery, gates, and artifact assembly.
- `sidecar/supeiyin/text/`: document ingestion, immutable source representation, language analysis, SSML, and synthesis chunking.
- `sidecar/supeiyin/subtitles/`: timing brokerage, mapping, layout, quality evaluation, publication, and subtitle service orchestration.
- `sidecar/supeiyin/alignment/`: local alignment runtime discovery, worker process, model execution, and progress reporting.
- `sidecar/local_subtitle_aligner/`: shared first-run runtime/resource manager packaged with the sidecar.
- `sidecar/supeiyin/media/`: audio validation, FFmpeg integration, and Batch result downloading.
- `sidecar/supeiyin/persistence/`: SQLite persistence and job/account/usage state.
- `sidecar/supeiyin/domain/`: shared job models, voice capabilities, and Batch capability cache.
- `sidecar/tests/` and `tests/`: backend, frontend, release, packaging, fixture, and browser regression suites.

## Domain Language

- **Account**: a saved Azure Speech credential and region plus local health and usage metadata.
- **Voice capability**: evidence-based support for a voice family, synthesis mode, region, and output format. Voice-list visibility alone does not prove Batch support.
- **SourceDocument**: the preserved input and its derived representations. Original subtitle text must not be reconstructed from destructively cleaned synthesis chunks.
- **Job**: a revisioned user operation that owns intent, stage, chunks, usage events, diagnostics, and artifact states.
- **Chunk**: an exact source span submitted through REST or represented as a Batch input. Recovery addresses missing chunks, not an entire completed job.
- **Audio artifact**: validated chunk audio or assembled full audio, with state independent from subtitles.
- **Timing candidate**: Azure word boundaries or local forced-alignment anchors proposed as a time source.
- **Timing Broker**: the module that evaluates timing candidates, records rejected candidates, and selects an acceptable provider result.
- **Subtitle pipeline**: source mapping, language-aware segmentation, timeline optimization, quality evaluation, SRT readback, and atomic publication.
- **Hard issue**: corruption such as source loss, duplication, overlap, word splitting, empty/punctuation-only cues, or unreadable SRT.
- **Quality warning**: publishable readability concern such as preferred-length, duration, or reading-speed guidance.
- **Alignment runtime**: the separately managed Python/Torch/model environment used for local forced alignment.

## Current Invariants

- The final subtitle text comes from the source document; timing providers supply timing evidence, not replacement prose.
- Original text, synthesis text, and alignment text are separate representations.
- Completed audio remains downloadable when subtitles need repair.
- Timing confidence and subtitle publication quality are separate decisions.
- List summaries are projections. Complete task detail is authoritative when its revision and information completeness are not lower.
- Account usage is a local estimated ledger, not a live Azure billing statement.
- Secrets and diagnostic exports are redacted.

## Current Evidence And Limits

- Investigated colleague installation: `3.0.1`; this does not identify every user's installed version. The previous verified internal installer was `3.1.5`, subtitle pipeline `3.5.9` (build `3.1.5-d9cc9867df6e-20260916T093136557Z`). They include coarse-ASR acceleration, progress-counter correction, guarded runtime rollback, consistent failed-repair previews, optional invalid sentence-timing isolation, and rustls 0.23.45. The latest frozen build passed the newly supplied ZIP (3.750s), its standalone audio/manuscript (42.438s), and three concurrent interrupted-task recoveries. It is not a public signed stable release. Changes include consistent local timing reuse, bounded long-text relocation, stronger candidate preservation, partial boundary-file recovery, separate layout/model scheduling, and scoped recovery beyond drifted neighbouring anchors. Frozen tests passed three ZIP entries, 43/87-minute audio plus manuscript, and concurrent shutdown/restart recovery. The user confirmed the original 104-minute repeated-name passage is a manuscript error; untrusted subtitle publication remains rejected. Completed full-context strategies are no longer repeated after scoped repair fails when complete execution evidence exists. Broad field reliability is not established. See [3.1.5 evidence and limits](docs/releases/3.1.5/README.md).
- Previous internal installer evidence: `docs/releases/3.1.4/README.md` and its `rebuild-20260912/` directory.
- Root-cause fixes for first-pass subtitle alignment, bounded recovery, and operation progress: `docs/audits/current/2026-09-08-subtitle-root-causes/README.md`. Installer qualification is recorded in the 3.1.3 release directory.
- Known operational limits: `docs/product/known-limits.md`.
- Feature status: `docs/product/feature-matrix.md`.
- Release process: `docs/operations/release-engineering-runbook.md`.
- Baseline audit: `docs/audits/current/v2.9-second-implementation-audit.md`.
- 3.0 implementation plan: `docs/roadmap/active/v3.0-reliability-recovery-upgrade-plan.md`.
- Draft/internal 3.0.1 evidence: `docs/releases/3.0.1/`; it is not a signed stable release directory.
- Current implementation scope and acceptance: `docs/roadmap/active/2026-09-07-subtitle-reliability-and-reuse/` (T00–T11; alternative model backend research remains separate).

The roadmap and audit are not equivalent to shipped behavior. The latest audit records that core automated tests pass while several production, canary, hardware-matrix, state-machine, and evidence requirements remain incomplete.

## Testing Seams

Prefer behavior tests through these existing seams:

- HTTP contracts exposed by the FastAPI app.
- Job coordinator, REST job, Batch job, downloader, and repository public interfaces.
- Timing Broker, subtitle pipeline, and publisher public interfaces.
- Language-specific golden fixtures for English, Spanish, German, Chinese, Japanese, and Korean.
- React feature pages through frontend tests and Playwright user flows.
- Installer, frozen sidecar, SBOM, provenance, and release artifact verification commands.

Do not create a new interface solely to make a shallow unit test easier. Test through an existing seam or document the missing seam as an architecture finding.
