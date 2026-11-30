# 3.1.3 同版本重打包

产品版本保持 3.1.3；字幕管线为 3.5.4，布局版本为 2。用户明确要求同版本重打包。

包含直引号的英文字幕边界此前在排版与最终校验中使用了不同规则，导致合法 ZIP 词时间仍被整份拒绝，修复重复相同切分。此次统一初次分段、局部重排与双行换行的边界规则；失败诊断保留具体 cue/source/time，区分布局失败与时间缺失。细节与真实 101 分钟文件验证见 [根因报告](../../../audits/current/2026-09-08-imported-layout-failure/README.md)。

## 安装包

- [新版 3.1.3 安装程序](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/src-tauri/target/release/bundle/nsis/速配音_3.1.3_x64-setup.exe)
- Build ID：`3.1.3-d9cc9867df6e-20260908T075440621Z`。
- 大小：97,313,693 字节。
- SHA-256：`a74e2df26f10973c6a9ab0677b788ba59f180064871901a150dd7f20682a8926`。
- 同版本安装包可通过新的 Build ID 或任务详情中的字幕管线 `3.5.4` 区分。

## 验证

后端全量 **816 passed / 2 skipped**（两项冻结测试随后 **2 passed**）；前端 **71 passed**、浏览器 **30 passed**、Rust **23 passed**。现有无关的 subtitle_rescue 工具测试沿用前次发布范围排除，未修改其代码。冻结测试覆盖启动、导入、发布和 updater guardian。

额外使用 `verify_frozen_quote.py` 对实际 PyInstaller 可执行程序的 HTTP ZIP 导入路径回放现场最小样本：旧 Build ID 确认 needs_repair / 3.5.3；新 Build ID 确认 completed / 3.5.4，原文覆盖 1、硬性错误 0、没有推理。对应 frozen-quote-before.log 和 frozen-quote-after.log。

第一次额外验证中字幕生成已成功，但脚本只终止 PyInstaller 父进程，导致清理测试日志时文件占用。通过测试进程自己的 shutdown 接口关闭遗留进程，修正验证脚本的进程树清理后重跑，退出 0；保留首次清理错误日志。没有因此修改产品代码。

完整 `release:check` **退出 0**，包括依赖审计、SBOM、安装包/资源核验及两轮真实桌面启动、重复实例与退出检查。生成 provenance 后再次核验产物，失败列表为空。构建前记录的 **288 个源码/配置/测试文件校验和均未改变**。采用 internal 流程，未安装到当前运行环境。

最终证据：[构建记录](build-checkpoint.json)、[安装包核验](artifact-verification.json)、[provenance](provenance.json)、[完整发布检查](release-check.log)。

首次 3.1.3 安装包及其发布证据已保留，新包使用同一产品版本和新的构建身份。
