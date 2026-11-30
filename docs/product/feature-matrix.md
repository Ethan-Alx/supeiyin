# 速配音桌面版功能与资格矩阵

状态不是一个布尔值。本文区分：

- **源码实现**：生产代码路径存在。
- **自动化通过**：当前测试在开发工作树通过。
- **internal 验证**：冻结开发二进制在受控机器通过。
- **RC 现场验证**：证据绑定同一个 clean、签名 RC Build ID。
- **stable 交付**：该 RC 已原样晋升并正式分发。

当前仓库为 `3.1.4` 受控 internal 版本，字幕管线 `3.5.6`。构建身份与验收见 [3.1.4 记录](../releases/3.1.4/README.md)。除表中明确说明外，尚无 RC 现场验证或公开 stable 交付结论。

| 能力 | 源码实现 | 自动化/开发证据 | RC 现场状态 | Stable |
|---|---|---|---|---|
| Windows 10/11 x64 桌面壳 | 是 | Rust、Vite、Playwright 通过 | Win10/11 安装矩阵待完成 | 否 |
| 版本与 Build Identity | 是 | 开发版本一致性通过 | clean commit/tag 与签名候选待完成 | 否 |
| 中文工作台、多账号、音色缓存 | 是 | 前端/FastAPI 合同通过 | 真实 Azure 多账号矩阵待完成 | 否 |
| REST Neural 长文合成 | 是 | exact-span、断流和恢复测试通过 | 真实弱网/长文/计费待完成 | 否 |
| REST MAI/Flash | 是 | 能力和错误分类测试通过 | 真实 MAI/Flash 回归待完成 | 否 |
| Batch Neural | 是 | 对账、下载、缺段替代测试通过 | 真实 Azure 不确定提交/缺段待完成 | 否 |
| Batch MAI（能力依赖） | 是 | 支持/拒绝路径测试通过 | region/voice/format 现场矩阵待完成 | 否 |
| Durable acceptance 与可解释队列 | 是 | 幂等、409、超时对账和 E2E 通过 | 慢盘/杀软/大库安装版待完成 | 否 |
| 任务恢复与安全退出 | 是 | 冻结 Sidecar、阶段恢复测试通过 | 真实执行强退、睡眠/网络待完成 | 否 |
| SourceDocument 原稿真源 | 是 | 源文本/摘要/诊断回归通过 | 长文现场抽样待完成 | 否 |
| 中文字幕 | 是 | 完整 pipeline fixture 通过 | 真实长音频待完成 | 否 |
| 英文字幕 | 是 | 单词边界、重复段落 fixture 通过 | 历史长 timing/真实音频待完成 | 否 |
| 西班牙语字幕 | 是 | 标点、缩写、完整 pipeline fixture 通过 | 真实长音频待完成 | 否 |
| 德语字幕 | 是 | 德式引号、缩写、变音字母、ß、同步 timing 与本地识别 fixture 通过 | 真实长音频/Azure 音色矩阵待完成 | 否 |
| 日语字幕 | 是 | grapheme、kinsoku、引号、25-token fallback 通过 | 历史 160-anchor/2h 实音待完成 | 否 |
| 韩语字幕 | 是 | eojeol/Jamo、完整 fixture、7,206 秒合成时间轴通过 | 真实 2h 音频/GPU 待完成 | 否 |
| 智能字幕恢复 | 是 | RecoveryPlan、指纹、局部窗口测试通过 | 历史失败现场 replay 待完成 | 否 |
| 外部Batch结果包导入 | 是 | 目录/ZIP预检、配对、词时间复用及完整SRT发布回读；模型/TTS为0 | 句级证据不冒充词精度；真实听辨及原生交互矩阵待完成 | 否 |
| 局部修复写盘失败接续 | 是 | 临时/持续ENOSPC、保留产物、重启与清缓存身份回归通过 | 真实磁盘/杀软环境待完成 | 否 |
| 字幕/音频独立产物状态 | 是 | 硬门禁与 warning 回归通过 | 安装版任务抽样待完成 | 否 |
| Alignment runtime 管理 | 是 | staging、续传、校验、回滚、fallback 测试通过 | 正式签名 pack 和 clean Windows 待完成 | 否 |
| CPU/GTX 1060/RTX 4060/RTX 5060 选择 | 是 | profile 与 CUDA kernel 探测测试通过 | 四类真实机器矩阵待完成 | 否 |
| HTTP + named-pipe DesktopTransport | 是 | 认证、ACL、同 ASGI 模型测试通过 | 安全软件阻断现场待完成 | 否 |
| ArtifactPublisher | 是 | sharing violation、账本恢复测试通过 | 播放器/预览/杀软占用待完成 | 否 |
| 统一预检与可观测性 | 是 | FastAPI 与模块测试通过 | 真实代理/慢盘/安全软件待完成 | 否 |
| 安全参数记忆 | 是 | 前端及 Playwright 通过 | 安装版升级保留待完成 | 否 |
| 后端统一用量口径 | 是 | 四字段和 CJK 双计测试通过 | Azure 官方回报对账待完成 | 否 |
| 事务式更新回滚 | 是 | guardian/NSIS/候选晋升测试通过 | 2.9.5→3.0 中断/重启待完成 | 否 |
| Authenticode 和 Tauri updater | 工具已实现 | strict gate 会拒绝缺失材料 | 证书、密钥、HTTPS endpoint 未配置 | 否 |
| 24 小时稳定性 | 监测工具已实现 | 短时证据不能通过资格门禁 | 86,400 秒同一 RC 待完成 | 否 |

只有 `docs/roadmap/active/v3.0-reliability-recovery-upgrade-plan.md` 的 Gate 4
资格矩阵全部绑定同一候选，并由 Gate 5 原样晋升后，最后一列才能改为“是”。
