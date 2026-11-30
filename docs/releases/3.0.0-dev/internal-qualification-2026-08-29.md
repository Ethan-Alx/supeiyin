# 速配音 3.0.0-dev 内部资格记录（2026-08-29）

> 结论：可作为受控 internal 候选继续验证；不是公开 stable 发行证明。

## 用户批准的交付边界

- 仅在同事之间内部传递。
- 不要求 Authenticode、公开 updater、公开 runtime 镜像或生产签名链。
- internal 自动更新保持关闭；保留 2.9.5 安装包和数据备份作为人工回退手段。
- 最终安装包以 build ID、Git commit 和 SHA-256 对账，不以文件名判断身份。

## 当前构建的真实 Azure 六语结果

验证机器为 Windows 11 Pro、NVIDIA GeForce RTX 4060。使用现有 2.9.5
凭据存储中的一个已启用 Azure 账号进行隔离测试，账号密钥未导出、未写入
报告，区域为 `westus2`。

当前可用候选：

- Git commit：`83205759a60b807ee4ce1fda1730029be219baeb`
- Build ID：`3.0.0-dev-83205759a60b-20260829T151118970Z`
- 安装包 SHA-256：
  `48E5CAD4939777907831AEBC956A2FCBF9F17AF62406292A5D4378A37CB3BA73`

撤销候选：`477a40e` / `3.0.0-dev-477a40eca673-20260829T140845080Z`。
该候选因 `plugins.updater=null` 与无条件 updater 插件初始化冲突，在桌面窗口
创建前以退出码 101 panic，禁止继续安装或分发。`8320575` 增加 updater 配置
反序列化回归测试并修复该启动阻断；打包后桌面 EXE 实测保持运行并拉起 Sidecar。

真实 Azure sidecar 证据：

- 原始报告：ignored build output
  `build/qualification-internal/real-results-477a40e/real_tests_report.json`
- 原始报告 SHA-256：
  `D92106ED344585C3C6B434C0F13FBBEE55EA3B0E76D072FF15146FBFD52FA4FA`
- 执行时间：2026-08-29 22:11:51 ～ 22:16:15（Asia/Shanghai）

中、英、西、德、日、韩六种语言各执行 REST 与 Batch，共 12 个真实任务：

- 12/12 音频任务完成；
- REST 初始字幕均由本地 forced alignment 完成；
- Batch 初始字幕均由 Azure word boundary 完成；
- 12/12 又执行一次强制本地字幕重建并完成；
- 初始与重建 SRT 均通过时间戳、重叠、回读和正文覆盖审计；
- 所有字幕 `coverage_ratio=1.0`、`normalized_text_equal=true`；
- 德语同步字幕、仅匹配/重建字幕两条 timing 路径均真实通过。

本轮真实执行首次发现托管 alignment worker 依赖主 Sidecar 包，导致隔离运行时
`ModuleNotFoundError: supeiyin`。提交 `060ce1b` 将 worker 的文件发布逻辑收回
worker 内部，并增加 `python -I -S` 隔离回归测试；随后以上真实矩阵全部通过。

Azure 六语报告绑定 `477a40e`；`8320575` 仅改变 Tauri updater 配置并增加
Rust 回归测试，未改变 Sidecar 的 Azure、合成或字幕业务代码。它可作为同一
Sidecar 行为的回归证据，但不能被表述为对 `8320575` 字节级重新执行的 Azure
矩阵。当前候选另行通过了精确桌面启动、冻结 Sidecar/guardian 和普通发布检查。

## 自动化与冻结构建证据

- 后端、前端、Rust、Playwright、Ruff、格式和 production build 由最终候选
  的 release check 统一复核。
- 既有冻结测试覆盖 0/300/3000 历史任务启动和 REST、Batch submit/download、
  merge、subtitle 五阶段共 100 次强杀恢复。
- 短时资源 smoke 只证明当前观察窗口，不等价于 24 小时 soak。

## 未覆盖但不阻止本次 internal 试用

- Windows 10、纯 CPU、GTX 1060、RTX 5060；
- 睡眠/唤醒、24 小时空置或连续任务循环；
- 腾讯电脑管家、其他安全软件、企业代理和特殊网络环境；
- 在全新同事电脑上执行完整安装、覆盖升级、卸载和回退矩阵。

遇到上述新环境时应先小样本试配和字幕重建，不应直接将本机结果外推。
任何失败都应保留 build ID、诊断包和任务 ID 后再判断是否扩大分发。
