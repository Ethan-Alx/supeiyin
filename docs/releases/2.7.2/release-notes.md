# 速配音 2.7.2 发布说明

## 重点修复

- 保留 2.7.1 的工作台、任务中心、账号、诊断、产物表和用量账本优化。
- 字幕生成阶段现在可以进入取消流程；如果音频已经合并完成，取消字幕不会把音频产物一起标坏，任务会保留音频并把字幕标为待修复。
- 新增发布制品门禁 `npm run release:check`，会校验版本一致性、安装包存在、sidecar/FFmpeg/手册资源大小与 SHA-256、以及 Windows Authenticode 签名状态。
- 新增 `npm run release:check:signed`，用于正式分发前强制要求安装包、sidecar 和可执行资源签名有效。
- 新增 `npm run release:provenance`，生成 `docs/release-provenance-<version>.json`，记录安装包、sidecar、FFmpeg、手册的大小、SHA-256、签名状态和构建输入。
- 新增 `tools/write_tauri_update_manifest.py`，用于在拿到 Tauri updater bundle、HTTPS URL 和 `.sig` 后生成静态更新 manifest。
- 新增发布工程 runbook，明确代码签名、Tauri signed updater、Win10/Win11 clean VM 矩阵属于正式分发前必须完成的外部发布条件。

## 发布门禁

- `npm run build`
- `npm run test:frontend`
- `uv run pytest`
- `npm run release:check`
- `npm run release:provenance`
- `powershell -NoProfile -ExecutionPolicy Bypass -File .\packaging\prepare_tauri_build.ps1`
- `npm run tauri build`

## 已知边界

- 当前本地构建环境没有提供 Windows code signing certificate，因此 `release:check` 会把未签名列为 warning；正式分发应使用 `release:check:signed` 作为失败门禁。
- Tauri signed updater 需要外部 HTTPS endpoint、更新包 `.sig` 和客户端公钥配置；本版提供 manifest 生成工具和 runbook，但不伪装成已经上线自动更新。
- Clean VM 安装/升级矩阵需要实际 Win10/Win11 虚拟机或 CI runner 执行，本地脚本只能检查制品和资源一致性。
