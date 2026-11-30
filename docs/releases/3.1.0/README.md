# 3.1.0 内部候选交付记录

T00–T11代码修改及3.1.0内部安装包已完成；字幕管线3.5.0。逐条要求与证据见 [完成审计](../../roadmap/active/2026-09-07-subtitle-reliability-and-reuse/completion-audit.md)。T12保持原方案的独立研究范围。

## 安装包与身份

[下载速配音3.1.0安装包](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/src-tauri/target/release/bundle/nsis/速配音_3.1.0_x64-setup.exe)

- Build ID：`3.1.0-d9cc9867df6e-20260907T202239967Z`。
- 大小：97299739字节。
- SHA-256：`11252b54619bbdb2531fe1671ec1fe6a1e2e3ea9eeade97f6360c9a4db32cb1a`。
- 从未提交工作树构建，internal、未签名；未替换用户当前安装，未提交或外部发布。

## 本次完整改进

- 固定原稿和恢复意图；候选、策略和过滤诊断先保存；保留增强前的有效候选。
- 检查点接续和有限局部修复；拒绝不可行时间缺口；存储恢复后允许继续原计划，保留已完成音频及字幕。
- 时间候选与布局身份分别记录；布局身份绑定原文、时间、显示/语言档位、版本和映射限制。
- 外部Azure Batch目录/ZIP预检、选项导入和合格词时间直接排版；句时间精度限制明确。
- 布局计算去重、有界诊断和后台IO；REST完成子块复用、物理尝试与幂等补账。
- 媒体完整性、共享runtime取消、Windows后代进程与pipe清理；revision、任务证据隔离和三尺寸界面改良。

## 验收证据

- 最终后端790通过；2个环境条件跳过项在实际冻结程序上另行通过，见[frozen-tests.xml](frozen-tests.xml)。完整集成记录为计划目录evidence/integration-final-3.1.0.xml。
- 前端70、浏览器26、Rust23项既有通过记录；22份相应源文件/配置与已验证快照一致，证据对应关系见计划目录evidence/source-final-checkpoint.json。本轮重建前端及Rust应用通过，未把不同测试集合相加。
- 最终`release:check`整体退出0，含版本一致性、依赖审计、SBOM、制品核验和两轮实际桌面启动/重复实例/退出；[最终日志](release-check-final.log)。
- 冻结sidecar完成隔离结果包导入、HTTP查询、布局身份和SRT回读；guardian隔离恢复通过。未调用Azure、下载模型或改真实任务库。
- [制品验证](artifact-verification.json)、[provenance](provenance.json)的failures均为空；[SBOM](sbom.cdx.json)、[源码与制品哈希](build-checkpoint.json)已保存。85份受保护差异文件构建后未变，两个既有rescue文件hash未变，git diff --check通过。

## 性能和限制

固定46712字符、9340词边界样本，最终成功布局三次中位1.272秒，较同功能旧基线4.915秒约缩短74.1%；SRT输出一致。完整导入至发布三次中位2.374秒，1455块、原文覆盖1、硬问题0，模型/TTS/用量事件0。独立Python内存峰值约32.28MiB；布局阶段约10.87MiB。原始值见计划目录evidence/layout-final-3.1.0.json和bundle-storage-3.1.0.json。

样本仍有review阅读提示、未试听；热文件系统下三次工程测量不代表P95或任意音频的声学速度。100k相等文本评分约27–29ms；重复且不匹配的原评分超过3秒观察期限，替代算法依T06b原条款保留实验，未放宽评分语义。

A–E现场原音频和真实声学结果仍缺，不能宣称五例均已恢复。原生交互、完整Windows/显卡/安全软件矩阵、真实Azure canary、签名与24小时同候选资格仍待现场；本交付是internal，未伪称stable。较早制品/测试仅作过程记录，以本页Build ID与哈希为准。
