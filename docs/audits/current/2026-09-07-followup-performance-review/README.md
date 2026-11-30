# SuPeiYin 第二轮续审：恢复正确性、速度与外部实现

日期：2026-09-07；基线 commit `d9cc9867df6ef4279c400ba168fa99f03f2d89fe`，版本 3.0.1 / 字幕 pipeline 3.4.1。本轮延续只读授权，新增报告和脱敏证据；没有修改产品、现有测试、依赖、原报告或真实数据，没有调用 Azure 或重新配音，没有安装/运行第三方模型。

**结论：仍有值得优先修复的问题，尤其是重启改变任务输入/修复意图、后续增强失败丢掉先前候选。速度方面，现有布局算法已有可复验的约 3 倍提速空间；声学模型替换仍需真实音频基准，不能引用第三方 ASR 宣传数字作承诺。当前证据支持渐进改造，不支持全面重写。**

## 新发现与上一轮假设的推进

| 编号 / 优先级 | 发现及用户影响 | 证据、边界与下一步 |
|---|---|---|
| R2-REC-02 / P2，先修 | 仅字幕任务恢复时，外部稿件若变化，会覆盖已固化快照及 hash，却保留旧 chunk；同一任务内部出现两份原文 | 真实导入 API、合成 WAV/文稿、真实 startup，主代理独立复跑；应区分初始准备与已准备任务接续，复用固化 SourceDocument |
| R2-REC-01 / P2，先修 | 已保存的“仅重排版/清缓存/低置信度修复”等选项在重启接续时恢复成默认值 | 真实 rebuild→持久化→故障注入→start/wait，主代理独立复跑；首次与恢复执行应从同一计划生成参数，已完成清理不要重复删除检查点 |
| R2-W01 / P2，先修 | 第一策略已有可通过字幕管线的候选，第二策略异常却使整块失败，候选无法进入门禁 | 真实 adaptive 与 Pipeline、假模型返回/异常；保留候选和逐次失败记录，取消/致命错误另行分类；未证明现场五例曾发生该异常 |
| PERF-LAYOUT-01 / P2 | 近 11 万字英文样本的字幕 build 约 95% 时间花在分段；大量重复规范化、测宽和逐字簇语言判断 | cProfile、单因素及 B/E 三次对照，另有主代理标称时长复核；优先复用候选计算与保守 ASCII 快路径 |
| R2-REC-03 / P2，上一轮 H-02 获证 | 正式字幕修复 API 在主事件循环同步扫描全音频 hash，慢 I/O 会拖住其他请求/心跳/取消分发 | 8MiB 文件、50ms/read 注入，tick 最大间隙 66.84→511.99ms；这是慢 I/O 模拟，非现场硬盘跑分 |
| R2-REC-04 / P2，上一轮 H-03 获证 | worker 算法变化但 model 名称/pipeline 版本不变时，仍命中旧对齐缓存 | 真实 align_job+假 worker，更新后仍旧1000ms，clear_cache才新1500ms；增加声学算法/模型语义版本身份，避免布局更新连带无谓声学重算 |
| R2-W02 / P2 | 所有分块检查点有效、最终 output 缺失时，恢复仍必须加载模型；模型不可用则汇总失败 | 真实 align_manifest+假 loader，第二次 align=0但load=1；先校验检查点，首次缺失工作再懒加载。正常完整 output cache 命中不在此范围 |
| R2-W03 / P3 | 第一轮到99%后，第二策略从头处理仍报99%，容易让用户以为卡死 | worker 回调轨迹验证，无本轮前端实机；显示策略、尝试与阶段进度 |
| R2-M01 / 维护风险 | 锁定对齐依赖 stable-ts 的官方仓库已归档、开发无限期暂停 | 2026-09-07核查官方仓库及固定commit；应准备可替换时间提供者，不代表当前包已经不可用 |

详细触发条件、源码行号、反证、工作量与回归设计见 [恢复审查](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/audits/current/2026-09-07-followup-performance-review/recovery-review.md)、[worker 审查](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/audits/current/2026-09-07-followup-performance-review/worker-review.md)、[性能审查](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/audits/current/2026-09-07-followup-performance-review/profile-review.md)。其中 REC-03/04 是上一轮假设得到证据，不冒充全新根因；缓存身份与检查点懒加载是不同问题，分别影响失效规则与执行顺序。

## 速度：已经证明什么，尚未证明什么

本机 i5-13400F，10核/16线程，Windows 10.0.26200，现有 Python 3.11.15；读取现场原文和时间候选后计时，不运行模型。实验仅在独立临时进程中替换函数，产品源码未变。

| 输入 | 当前 build 三次中位 | 实验组合三次中位 | 主代理另一组独立复核 |
|---|---:|---:|---:|
| B，107831字符 / 17621时间锚点 | 17.912s | 4.844s | 16.525s → 5.267s |
| E，109249字符 / 17984时间锚点 | 18.169s | 5.122s | 14.784s → 4.895s |

前三列使用现场 timings.details 记录的时长 B=5945140ms/E=5957060ms；主代理独立组使用现场标称 B=5945500ms/E=5957300ms，避免把尾时间当完整音频时长。**每种时长口径内，基线与实验的全部 cue 字段 hash 相同；两种时长口径之间的 hash 不同，不能混为一个输出身份。** 原始波动和 hash 见 [证据索引](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/audits/current/2026-09-07-followup-performance-review/evidence-index.md)。重复组约减少72–73%的 build耗时，独立复核约减少67–68%；样本量有限，不承诺通用百分比。

主要收益来自非中日韩纯 ASCII 测宽快路径和有限重复计算缓存。非 ASCII、中文、日文、韩文仍回退原逻辑；6828个测宽差分为0差异，但这不等于完整五语言管线已通过回归。正式实现宜直接复用候选已算出的文本/宽度，避免长期全局缓存持有稿件；缓存条数有界不代表峰值字节已经验收。

上述 B/E **仍因相同 flash cue 报错**，本轮没有产生成功字幕。计时覆盖候选之后的 build 至拒绝，不包括模型、成功发布或 TTS；它证明可独立降低计算成本，不能证明五个案例已被修复，也不能和同事GPU的 alignment_seconds 相加推算整机提速。

另三项值得测的速度设计：先减少恢复造成的重复工作（REC-01/02），让强策略只处理有证据的坏窗口（W01/O02），全检查点命中时跳过模型加载（W02）。它们目前有机制/故障证据，没有真实模型节时百分比。

## 相关项目具体怎么做，哪些值得借鉴

| 项目 | 核查到的实现 | 对 SuPeiYin 的建议 |
|---|---|---|
| stable-ts（本地锁定2.19.1与归档HEAD分别检查） | 锁定版已识别 faster-whisper 模型；align_words 接收已知时间段和文本 | 先比较保留现有上层对齐流程的后端适配成本；可信窗口可限制搜索，不能用猜测时间窗代替定位 |
| CTranslate2 / faster-whisper | CT2原生 Whisper.align 接收已知原文 tokens，支持批量及已编码features；faster-whisper转写benchmark不是此接口的性能 | 首选候选实验：固定原文窗口，测试编码复用、小批次、CPU/GPU；保留自有原文映射和质量门禁 |
| WhisperX | 语言专用CTC模型+trellis回溯；已核查版本的align仍逐段推理并搬到CPU，内存随frames×tokens增长 | 作为局部坏窗口的第二时间候选；不要把近百分钟音频和全文直接当一个segment |
| Montreal Forced Aligner | 短utterance、发音词典/OOV处理、多进程，single_speaker按utterance分工 | 借鉴短段和专名预检；先做离线质量对照，Windows运行时/词典部署成本较高 |
| whisper.cpp | 原生C/C++、量化、多硬件后端、DTW token时间 | 后续硬件覆盖研究；initial_prompt与DTW不是现成的原文逐字强对齐高级契约 |

判断依据与固定源码、版本、许可证、Windows依赖、公开benchmark配置详见 [相关项目报告](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/audits/current/2026-09-07-followup-performance-review/projects-review.md)。官方来源：[CT2 align API](https://opennmt.net/CTranslate2/python/ctranslate2.models.Whisper.html#ctranslate2.models.Whisper.align)、[WhisperX 对齐源码](https://github.com/m-bain/whisperX/blob/2cfd7b7c5c7bba144954364db747319b50e8232b/whisperx/alignment.py)、[MFA 工作流](https://montreal-forced-aligner.readthedocs.io/en/latest/user_guide/workflows/alignment.html)、[stable-ts 维护状态](https://github.com/jianfch/stable-ts)。

## 产品与架构建议及实施顺序

1. **先保证同一任务不会悄悄换输入或修复范围。** 用固化输入清单和持久化恢复计划驱动接续，区分准备完成、候选完成、排版完成、发布完成。保留现有音频/字幕独立状态，不需要先做前端大改。对应 REC-01/02，工作量 M；验收修改/删除外部稿件及各阶段退出后的源文、hash、chunk、执行参数一致。
2. **修复结果与诊断一起保存。** 保留所有策略候选、输入跨度、worker/model身份、耗时和拒绝理由；失败卡片说明“映射不足/局部时间不足/排版拒绝/运行时不可用”，给出其真正可执行的修复动作。对应首轮 SUB/O01、W01、REC-04，工作量 M；验收增强失败仍能评估旧候选，音频不重复生成，原文覆盖与发布门禁不放宽。
3. **安排一次局部性能实现。** 先测宽去重/ASCII快路径，随后异步预计算hash与检查点懒加载。分别测构建时间、峰值内存、API响应和冷启动；不要一次同时换模型、线程、精度。对应 PERF/REC-03/W02，工作量 S–M；使用成功长文、失败长文和五语言公共接口差分验证。
4. **把重试做成可解释的有限工作。** 展示“复用音频、复用N块、重算M个窗口、正在排版”的真实阶段；首次快速对齐和加强对齐分别计进度。允许查看问题时间段和原文跨度，再在现有 scoped repair 上完善恢复。对应 W03/O02，工作量 M；验收阶段不误导、取消可恢复、只排版不启动模型。展示的范围必须来自可信对齐证据。
5. **再评估新后端。** 先对 CT2 align、必要时 WhisperX CTC 做短窗口影子比较；报告时间边界误差、原文覆盖、P50/P95、RAM/VRAM、冷/热启动和恢复成本。五个现场案例的声学比较仍需要音频。迁移和模型分发决定留待实验通过后；本报告没有新增 Accepted ADR。

下一阶段最合理的范围是“恢复正确性 + 候选保留 + 有界布局优化”，无需先批准全面换引擎或重做整个界面。任何生产改动仍待用户选择，本轮到报告交付为止。

## 覆盖与限制、更正

本轮覆盖 worker 策略/进度/检查点、字幕布局热点、JobManager启动恢复/外部源文、API慢I/O、缓存身份，以及六个外部实现/后端。没有重复首轮完整REST/Batch/前端/打包基线；它们的既有结论保留在 [首轮审查](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/audits/current/2026-09-07-comprehensive-review/README.md)。没有新现场音频、安装包或GPU实机声学证据，因此 A/D、C 的真实声学原因仍未完全确认；B/E flash构造链已复现，本轮仅证明计算优化能保持原行为。

**更正上一轮 H-01 的前提：** 当前 `App.tsx` 的摘要/详情合并没有实现所假设的 revision 比较。恢复状态变而revision不变、旧对象CAS可写入已在存储层验证，但没有证明真实前端重连必然倒退。应区分项目要求与当前实现，不把这项推断作为已确认UI事故。详细反证见 recovery-review.md 的 R2-REC-H01。

验证记录、来源和完整性核对见 [证据索引](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/audits/current/2026-09-07-followup-performance-review/evidence-index.md) 与 `final-integrity.json`。报告为审查建议，所有修复均未实施。
