# Changelog

## 2.9.3 - 2026-07-21

- Bundled verified stable-ts 2.19.1 and OpenAI Whisper 20250625 wheels so first-run subtitle setup no longer builds Python packages from source on colleague machines.
- Forced the remaining dependency install to use wheels only while preserving staged activation and rollback.
- Added the redacted subtitle runtime install log to support bundles.
- See [detailed release notes](docs/releases/2.9.3/release-notes.md).

## 2.9.2 - 2026-07-21

- Fixed Japanese/Chinese/Korean UTF-8 subprocess output being decoded with the Windows GBK locale during local subtitle runtime setup and alignment.
- Replaced exact-minor CUDA architecture gating with a real kernel probe, enabling the verified RTX 4060 path and the packaged RTX 5060/Blackwell `sm_120` path while retaining safe CPU fallback.
- Made long-audio subtitle alignment stream a fast 442-token first pass, retry conservatively only when source mapping is insufficient, and report real audio progress.
- Added explicit subtitle-only task semantics so imported audio is shown as ready while task status/progress follows subtitle alignment.
- See [detailed release notes](docs/releases/2.9.2/release-notes.md).

## 2.9.1 - 2026-07-15

- Fixed SRT readback coverage failures caused by inserting spaces at cue boundaries before attached punctuation and quotes.
- Added shared canonicalization, retained `.part.srt`, rich failure diagnostics, and auditable subtitle-only recovery without TTS usage.
- Made local accounts and cached voices render immediately while Azure validation refreshes in the background, with startup-stage timing diagnostics.
- See [detailed release notes](docs/releases/2.9.1/release-notes.md).

## 2.9.0 - 2026-07-14

- Unified source-document handling, synthesis chunking, stage events, timing brokerage, subtitle publication, and runtime staging.
- Added resumable Batch downloads, cross-task REST health controls, responsive split layouts, deterministic SBOM, and release provenance.
- See [detailed release notes](docs/releases/2.9.0/release-notes.md).

Earlier detailed release records are stored under [`docs/releases/`](docs/releases/).
