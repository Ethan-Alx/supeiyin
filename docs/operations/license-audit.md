# 速配音依赖与许可证审计说明

生成时间：2026-06-22

## 打包边界

安装包包含：

- Tauri/Rust 主程序。
- React 前端静态资源。
- PyInstaller one-file sidecar。
- Python sidecar 必需的 FastAPI、Uvicorn、Pydantic、httpx、python-docx、keyring 等运行依赖。

安装包不包含：

- Whisper/stable-whisper 大模型。
- Torch/CUDA 大型运行时。
- FFmpeg。
- aria2c / AzCopy 可执行文件。
- 用户 Azure Key。
- 用户生成的音频、字幕和任务输出。

## 当前风险

- 这是工程侧许可证清单，不是法律意见。
- 如果后续把本地强对齐模型、FFmpeg 或 torch 打进安装包，需要重新做许可证和体积审计。
- aria2c / AzCopy 当前只作为系统中已安装时可用的外部回退，未随安装包再分发。
- 如果后续把第三方下载器或模型下载功能内置，需要在资源管理页明确来源、版本、大小和许可证。

## 建议交付规则

- 默认保持轻安装包。
- 模型和媒体工具走首次运行资源管理，不混入主安装包。
- 每次发布记录安装包 SHA-256、sidecar SHA-256 和依赖锁文件变更。
