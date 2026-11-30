# 速配音 2.9.0 发布说明

## 本版重点

- 字幕原稿改为任务内部 `SourceDocument` 快照，合成文本、字幕文本和对齐文本不再互相覆盖；历史任务仍可兼容重建。
- TTS 分段和字幕语言单元共享 `LanguageService/BoundaryGraph`，英文、西语、韩语词边界、日语禁则和中文合法边界由同一套 span 信息驱动。
- Batch Range 下载使用 ETag、长度、URL 指纹和稳定分片文件，任务中断或软件重启后只补缺失分片。
- REST 请求新增跨任务 endpoint 健康窗口：网络断流、429、可重试服务错误会降低共享并发，Retry-After 会进入冷却；成功后逐步恢复。
- REST 收到部分音频后断开会记录独立的 `possibly_charged` 物理尝试，避免重试造成用量账本低估。
- Timing Broker 现在覆盖 Azure、混合对齐、分段本地对齐和整篇本地对齐；同一 provider/scope/timing 指纹在一次字幕运行中不会重复执行。
- 字幕布局通过唯一的 `SubtitleLayoutSolver.solve()` 入口，统一执行断句、合并、时间优化、语言边界和行布局。
- 本地字幕运行环境使用 staging 安装和独立健康检查，失败不删除原有可用环境；新环境验证通过后才激活，旧环境可回滚。
- 运行时安装明确记录 `modern_cuda`、`legacy_pascal_cpu`、`cpu_optimized` 档位；GTX 1060 不再被误装现代 CUDA wheel，实际对齐心跳会记录设备档位。
- FFmpeg 资源清单锁定固定版本源，去除可变 `latest` 镜像，并校验解压后的最终 `ffmpeg.exe` SHA256。
- 任务详情展示阶段时间线、provider、attempt、耗时和错误摘要；发布仍区分结构硬错误与可读性警告。
- 新增版本化本地 feature flags：支持默认启用、观察、对比和 canary 模式；任务与诊断包记录生效快照，便于灰度和回滚。

## 已验证

- sidecar：`351 passed, 1 skipped`；冻结 sidecar smoke 已单独通过 `1 passed`，全量中的跳过项只是未向 pytest 显式注入 EXE。
- Ruff、关键模块编译、前端测试、生产构建和发布一致性检查通过。

## 本次构建产物

- 安装包：`src-tauri/target/release/bundle/nsis/速配音_2.9.0_x64-setup.exe`
- 安装包 SHA256：`06b489ebfa95bbc2532db62314e12225f291fbcee4bad66967dac953da87dc21`
- sidecar SHA256：`c6e7c735b3e85434da852d95d5960dd6f235601c044055ebc117e854eec60331`

## 已知边界

- 当前构建未使用 Windows Authenticode 或 Tauri updater 私钥签名，只适合受控分发。
- 1060、4060、5060、CPU-only 的真实模型 RTF/显存数据以及 Azure 多 region/voice canary 仍需要在目标机器和真实账号上验收。
- 运行时自动探测保证不把不兼容 CUDA wheel 当作可用 GPU；GTX 1060 默认 CPU fallback，实际速度取决于机器 CPU、驱动和模型缓存。
