# SuPeiYin v2 Runtime Bootstrap Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a v2.0 installer that prepares a complete RTX subtitle runtime during installation and fixes long-form forced-alignment gaps.

**Architecture:** Extend the frozen sidecar with a bootstrap CLI, invoke it from the Tauri NSIS post-install hook, and bundle small deterministic prerequisites. Improve the alignment worker with per-chunk quality scoring and an adaptive stable-ts strategy while preserving the strict final subtitle pipeline.

**Tech Stack:** Tauri 2, NSIS, Rust, React/TypeScript, Python 3.11, PyInstaller, uv, stable-ts, PyTorch CUDA 12.8, pytest.

---

### Task 1: Lock Runtime Bootstrap Behavior

**Files:**
- Modify: `sidecar/tests/alignment/test_resource_runtime.py`
- Create: `sidecar/tests/api/test_bootstrap_cli.py`
- Modify: `local_subtitle_aligner/runtime.py`
- Modify: `sidecar/supeiyin/api/main.py`

- [x] Add failing tests for bundled FFmpeg discovery, reusable healthy runtimes, CUDA-required health, model preload, and bootstrap CLI exit status.
- [x] Run targeted tests and confirm failures.
- [x] Implement the bootstrap service and CLI.
- [x] Run targeted tests and confirm passes.

### Task 2: Bootstrap During NSIS Installation

**Files:**
- Modify: `src-tauri/windows/installer-hooks.nsh`
- Modify: `src-tauri/tauri.conf.json`
- Modify: `src-tauri/src/lib.rs`
- Modify: `packaging/prepare_tauri_build.ps1`
- Create: `sidecar/tests/packaging/test_installer_bootstrap.py`

- [x] Add failing static/package tests for the post-install command and bundled resources.
- [x] Stage verified FFmpeg for Tauri bundling and embed the WebView2 bootstrapper.
- [x] Add installer retry/failure handling and runtime path wiring.
- [x] Run packaging tests.

### Task 3: Fix Long-Form Alignment Gaps

**Files:**
- Modify: `sidecar/supeiyin/alignment/worker.py`
- Modify: `sidecar/tests/alignment/test_runner.py`
- Create: `sidecar/tests/alignment/test_alignment_strategy.py`

- [x] Add failing tests for per-chunk quality scoring and adaptive strategy selection.
- [x] Implement paragraph-preserving alignment, quality assessment, and retry selection.
- [x] Replay the real eight-chunk task without Azure and verify mapping gates.

### Task 4: Version and Build

**Files:**
- Modify: `version.json`, `package.json`, `package-lock.json`, `src-tauri/Cargo.toml`, `src-tauri/Cargo.lock`, `src-tauri/tauri.conf.json`, `sidecar/pyproject.toml`, `sidecar/supeiyin/__init__.py`

- [x] Sync version `2.0.0` everywhere.
- [x] Run sidecar tests, frontend tests, lint, Rust tests, and frontend build.
- [x] Build frozen sidecar and NSIS installer.
- [x] Smoke-test frozen bootstrap in an isolated runtime and install/launch the final package.
- [x] Record installer path, size, SHA256, and remaining network download size.
