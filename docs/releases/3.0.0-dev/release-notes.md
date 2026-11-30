# 速配音 3.0.0-dev internal 验证说明

> 状态：内部开发构建，不是 stable 发布说明。该目录中的安装包证据、SBOM 和 provenance 允许标记为 dirty/unsigned；不得向同事宣称为正式 3.0.0。

## 本轮验证范围

- 本地受理、payload-bound 幂等、队列原因和提交超时对账。
- HTTP readiness、当前用户 named-pipe fallback、后台恢复和强杀后可读。
- Azure Batch 远端操作对账与缺失输入 replacement operation。
- REST exact-span retry、断流分类和部分音频校验。
- 原因驱动的字幕 RecoveryPlan、中英西德日韩六语言发布门禁和本地 runtime 回滚。
- Windows ArtifactPublisher、更新 guardian、候选清单和原样晋升工具。
- 任务摘要页批量投影；0/300/3000 历史任务启动基准。

## internal 限制

- 2026-08-29 已在 Windows 11 + RTX 4060 上完成真实 Azure 中英西德日韩六语
  REST、Batch 和强制本地字幕重建矩阵；详见
  `internal-qualification-2026-08-29.md`。
- 用户已明确此版本只做受控内部人工分发，签名和公开更新供应链不作为
  internal 阻断项；自动更新保持关闭。

- 应用、Sidecar、guardian 和安装包尚未使用受信任 Authenticode 签名。
- runtime pack 的正式 HTTPS 镜像、公钥和生产签名尚未配置。
- stable updater endpoint、公钥和签名更新 manifest 尚未配置。
- 当前构建尚未覆盖 Windows 10、CPU/1060/5060、安全软件、代理/网络切换、
  睡眠唤醒和 24 小时资格矩阵。
- `3.0.0-dev` 产物只能用于受控开发验证；后续 stable 必须从 clean commit 生成新的不可变候选并原样晋升。
