# 速配音 2.9.3 发布说明

发布日期：2026-07-21

## 修复内容

- 修复首次安装或“仅匹配字幕”重建环境时，`stable-ts 2.19.1` 源码构建可能因 Windows 构建目录缺失而失败的问题。
- 发布包现在内置已校验的 `stable_ts-2.19.1-py3-none-any.whl` 与 `openai_whisper-20250625-py3-none-any.whl`；后续依赖解析只允许 wheel，不再在用户机器构建 Python 包。
- 保留独立暂存环境、健康检查、原子激活和失败回滚；字幕安装失败仍不会破坏已导入或已完成的音频。
- 新生成的诊断包会附带经过脱敏的字幕运行时 `install.log`，便于定位 Python、uv、依赖和模型配置阶段的问题。

## 适用范围

- 本次修复针对 2.9.2 在 RTX 5060 同事机器上出现的 `silero_vad.py: No such file or directory` 安装失败。错误发生在 GPU/模型加载之前，不是 RTX 5060 CUDA 不兼容。
- RTX 4060 的真实 CUDA 内核路径和 RTX 5060 的 `sm_120` 打包路径保持不变；GTX 1060 继续安全使用 CPU 对齐。
- 中、英、西、日、韩共用的字幕切分、映射和发布逻辑未改变。

## 验证

- 后端：`368 passed, 1 skipped`；冻结 sidecar smoke：`1 passed`。
- 前端：`41 passed`；TypeScript/Vite production build 通过。
- 源码公共入口与冻结 EXE 均在全新目录完成运行时安装；日志包含“安装内置字幕对齐组件”，且没有运行时源码构建。
- 内置 wheel SHA256：`ed94f67a76d87c1dcc0e9737c47e098acddaaa83a2a428dd0688b88c30979d90`。
- 内置 OpenAI Whisper wheel SHA256：`ccd7d4c4cce936197c795cd8b4fc95c4cd5d948171b29b7c8d8eeb323b34235d`。

## 安装包

- 路径：`src-tauri/target/release/bundle/nsis/速配音_2.9.3_x64-setup.exe`
- 大小：`72,105,686` 字节
- SHA256：`9cdd7aa2dd6206bdb004853e90dab16edc4c0b5ba774d1cc84e7bb9ba3da553c`
- Authenticode：`NotSigned`。未签名安装包仍不建议公开分发；适合当前受控同事验证。
