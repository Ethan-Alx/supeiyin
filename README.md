# SuPeiYin

**3.2.0 · 静谧工作台**  ·  [Windows x64 internal prerelease](https://github.com/Ethan-Alx/supeiyin/releases/tag/v3.2.0-internal.20261212)  ·  [Release notes](docs/releases/3.2.0/README.md)

Previous archive **3.1.6**. See [the 2026-11-30 internal rebuild and validation limits](docs/releases/3.1.6/rebuild-20261130/README.md) and [release downloads](https://github.com/Ethan-Alx/supeiyin/releases).

SuPeiYin is a Windows desktop application for long-form Azure text-to-speech synthesis and source-faithful subtitle generation.

## Repository map

- `src/`: React/TypeScript desktop UI.
- `src-tauri/`: Tauri shell and installer configuration.
- `sidecar/supeiyin/`: FastAPI sidecar, synthesis orchestration, media processing, and subtitle pipeline.
- `sidecar/local_subtitle_aligner/`: first-run local alignment runtime and resource manager used by the sidecar.
- `tests/` and `sidecar/tests/`: frontend, browser, backend, packaging, and release regression tests.
- `docs/README.md`: current documentation map.
- `CONTEXT.md`: current runtime shape, domain terms, and engineering invariants.

## Common checks

```powershell
npm ci
npm run test:frontend
npm run build
uv run --project sidecar pytest sidecar/tests
python tools/check_release_consistency.py
python tools/repo_hygiene.py
```

Generated runtimes, caches, installers, media, and real-test reports are intentionally kept outside Git.
