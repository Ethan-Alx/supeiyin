# 速配音 / SuPeiYin

速配音是一个面向 Windows 的 Azure 长文配音与字幕生成桌面应用。它使用 React、Tauri 和本地 FastAPI Sidecar，支持长任务恢复、REST/Batch 合成以及以原稿为准的字幕发布流程。

## 主要能力

- Azure REST 与 Batch 长文语音合成。
- 中文、英语、西班牙语、德语、日语和韩语字幕。
- 配音时同步生成字幕，以及导入现有音频进行“仅匹配字幕”。
- Azure word boundary 与本地强制对齐候选验证。
- CPU/CUDA 字幕运行环境自动配置和安全回退。
- 可恢复任务、幂等提交、缺段恢复和独立的音频/字幕产物状态。
- 从 Windows 资源管理器拖入稿件、音频或二者组合。

## 隐私与凭据

仓库不包含 Azure Key、账号数据库、真实任务数据、诊断包、音频、安装包或本机运行环境。使用者需要在应用内配置自己的 Azure Speech 账号。诊断导出会对凭据进行脱敏。

## 仓库结构

- `src/`：React/TypeScript 桌面界面。
- `src-tauri/`：Tauri 主程序、生命周期与安装包配置。
- `sidecar/supeiyin/`：FastAPI Sidecar、合成编排、持久化和字幕管线。
- `sidecar/local_subtitle_aligner/`：本地字幕对齐 runtime 管理器。
- `tests/`、`sidecar/tests/`：前端、E2E、后端和发布回归测试。
- `docs/product/`：功能矩阵、已知限制和使用说明。

## 本地开发

建议使用 Windows 10/11、Node.js、Rust stable、Python 3.11 和 `uv`。

```powershell
npm ci
uv sync --project sidecar
npm run test:frontend
uv run --project sidecar pytest sidecar/tests
npm run build
npm run tauri dev
```

构建安装包前请运行：

```powershell
npm run release:check
npm run tauri build
```

更多说明见 [`docs/README.md`](docs/README.md)。

## 许可证

本仓库当前未附带开源许可证。公开可见不等于授予复制、修改或再分发许可。
