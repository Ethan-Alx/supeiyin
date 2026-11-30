# 验收、执行与交付规则

本文定义逐项验收口径，授权及实际进度见execution-status.md。已有实现和历史测试不等于整包签收；每个工作包须提交与最终代码对应的证据。

## A. 每个小变更的执行循环

1. 核对HEAD、AGENTS和已批准范围，读取相关实现/测试与证据，不重新全仓扫描历史archive。记录用户已有改动；独立worktree若有必要，从明确基线建立并记录，不删除/覆盖当前工作树。两份既有未跟踪rescue文件不自动纳入实现或全量测试范围。
2. 将一个根因或一个小功能作为变更单位。先写/更新现有公开seam回归，确认失败发生在预期机制；没有稳定信号的RT-06/H-04/部分UI竞态先诊断，不能按猜测修。
3. 实现最小生产改动，补必要类型/兼容与诊断。新增接口或实质契约变化必须落在明确批准的D1/D2/D3等范围；范围内的内部重构和测试不重复询问。
4. 跑适用测试及差分，检查真实副作用。修复带来的预期输出变化明确说明；无关变化不能偷偷更新golden。代码审查重点为丢字/重复、幂等、取消、状态、缓存身份和异常传播。
5. 更新execution-status：证据路径、commit或未提交diff、通过/失败/未测、回退与限制。每次阶段交付让用户能通过“前后行为+diff+验收证据”审查。
6. 只有当前工作包done条件通过才进入完成；不要因时间预算、局部测试通过或输出看起来不错而勾选。新阻碍先推进不依赖它的工作，明确保留缺口。

不自动提交、合并、安装或发布。不能以“跑测试”为由触发收费Azure或下载模型；需要真实canary时先列出数量、费用上限、机器、素材及预期证据，再按用户授权执行。

## B. 工作包验收矩阵

| 工作包 | 必测入口/适用现有测试 | 必须观察的结果 |
|---|---|---|
| T01 | Service.generate、API详情/diagnostics；test_service、test_job_manager、frontend/jobDiagnostics | build和publish失败后仍保留当前候选/attempt/runtime事实；未知不等于0；脱敏 |
| T02 | Manager.rebuild/start/wait/cancel、Repository；test_job_manager、test_recovery、test_source_document | 外部稿变化不覆盖快照；首次/重启参数一致；取消可接续；清理恰一次；队列释放 |
| T03 | worker.align_manifest、adaptive、公开align_job；alignment目录、test_service | 增强失败仍评估首候选；全checkpoint命中不加载模型；部分命中只计算缺项；目录一致 |
| T04 | Pipeline、Service、恢复API、Publisher；subtitles目录及语言fixtures | 零/负时间缺口有诊断不伪造；有界局部恢复；全文原文、拼接和发布门禁一致 |
| T05 | align_job/cache/checkpoint、跨版本读取、Manager | 布局变不推理；声学身份变不误命中；legacy有来源；无半文件/跨任务污染 |
| T06 | Pipeline/LayoutSolver、worker评分、rebuild HTTP、canonical diff | 相同功能版本下等价且更快；大输入有界；慢IO不阻塞owner loop；内存有证据 |
| T07 | 导入preview/create HTTP、SubtitleOnlyPage、Service→Publisher | 外部样本完整发布、模型/TTS0；错配/路径/压缩/单位/原文来源错误可解释；旧API兼容 |
| T08 | REST/Batch/Coordinator/Repository/usage | 物理尝试不覆盖；adopt幂等记账；模糊创建先GET协调；完成chunk零重发 |
| T09 | audio/downloader/runtime、Windows进程/pipe | 截断拒绝、流式内存、取消/超时收敛；共享准备所有权清楚 |
| T10 | Repository CAS + 延迟HTTP + React用户流程/浏览器 | 旧版本不覆盖新详情；同版保留完整信息；显式清空生效；三尺寸可操作 |
| T11 | 选定范围集成、打包/安装/冻结artifact qualification | 代码/现场/发布三个状态分开，制品与证据同身份 |

相关现有文件举例：

- [Pipeline tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/subtitles/test_pipeline.py)、[Service tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/subtitles/test_service.py)、[Recovery tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/subtitles/test_recovery.py)、[Publisher tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/subtitles/test_publisher.py)、[Broker tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/subtitles/test_timing_broker.py)。
- [Manager tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/engine/test_job_manager.py)、[REST recovery tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/engine/test_rest_recovery.py)、[Batch tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/engine/test_batch_job.py)、[Audio tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/media/test_audio.py)、[Runtime tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/tests/alignment/test_resource_runtime.py)。
- [Jobs frontend tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/tests/frontend/jobs.test.ts)、[Diagnostics frontend tests](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/tests/frontend/jobDiagnostics.test.ts)、[E2E目录](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/tests/e2e)。具体测试选择在实现时按真实调用链更新，不以此表穷尽所有文件。

## C. 数据集与“成功”的定义

| 材料 | 自动化期望 | 需要额外证据才能声称的结论 |
|---|---|---|
| A/D相同输入与timing | 保存约0.4515拒绝、首缺口canonical80，识别相同证据，重试不会无变化死循环 | 音频中是否有对应原文、模型为何缺字、最终真实声学恢复 |
| C | 约0.6585拒绝、首缺口707；完整可定位诊断 | 同上；不能因与B原稿相同断言音频相同 |
| B/E | 原坏候选的不可行时间缺口被识别；不再制造1ms；恢复计划保留原span，坏候选不强行发布 | 有原音频、真实局部新timing、全量门禁和听辨后才能标“现场已恢复” |
| 外部results样本 | JSON身份核对、9340词候选、简单summary原文来源、完整发布回读；模型/TTS0 | 真实时间边界精度需试听；通过率不能推广到所有站点/音色 |
| 中/英/西/日/韩及已有德语golden | 成功路径原文覆盖、无重复/丢失/重叠/拆词、正确标点/字簇；旧fixture行为有解释 | 不能从短fixture推出所有语言99分钟真实对齐可靠 |
| 合成长/重复/错配/损坏样本 | 有界时间/内存、错误分类正确、拒绝坏输入 | 不能用假模型吞吐替代GPU声学性能 |

发布成功必须同时满足：音频/源文身份一致、候选已验证、原文覆盖通过、时间单调无重叠及相应门禁、SRT可回读、原子发布成功并持久化，UI可取得同一产物。build返回document不等于整条链成功。

失败验收也有正向价值：缺音频/缺候选的A/C/D仍拒绝坏字幕、提供明确证据，属于正确行为；但不得把它包装成用户已获得字幕。记录两列“代码机制状态”和“现场恢复状态”。

## D. 性能基准与建议门槛

每组固定机器/电源策略、Python/依赖、模型/设备（若涉及）、输入hash、候选hash、语言/档位和功能版本；记录冷/热、原始每次值、P50及样本数。至少3次用于初步工程比较；P95必须有足量独立样本，不能用3次结果声称稳定P95。布局比较期间不并行跑其他重CPU基准。

| 指标 | 提议验收目标 | 防止误判 |
|---|---|---|
| 成功长文布局build | 同功能基线中位耗时降低≥40%，输出字段/quality按相同规则差分通过 | 先固定T04正确性版本再比；B/E提前拒绝不算提速；不包含模型/成功发布时要明确 |
| 完全相同100k规范文本的worker评分 | ≤2秒，置信度/最长缺口/策略排序正确 | 快速相等判定只覆盖相等；不匹配文本不能放宽结果 |
| 布局内存 | 有明确峰值/RSS与缓存生命周期；无按候选组合数无界增长 | lru条数不是字节上限；默认新峰值较功能基线增长>25%需解释取舍后再签收 |
| WAV前缀及完整性检查 | 64/256MiB材料检查时Python附加内存不随全文件体积近似线性增大 | 同时测试真实帧完整性，不能只读头就“通过” |
| 50ms/read共450ms慢IO注入 | 健康检查/取消请求可推进；max tick gap相对控制组额外阻塞建议≤100ms | 调度抖动需要重复对照；不以总HTTP耗时替代事件循环响应 |
| 全checkpoint命中 | loader=0、align=0 | 先验证身份和内容；完整output缓存命中是另一条路径 |
| 外部边界导入/仅排版 | TTS=0、模型=0；阶段耗时可追踪，最终发布成功 | 旧样本6.296秒仅build基线；9月8日开发版完整创建至发布三次中位2.448秒，不能当稳定P95或跨版本提速比；最终版本须复测 |
| 拥有独立子进程的取消 | 提议≤5秒收敛并回收句柄/锁 | 共享runtime另测等待者退出和最后所有者收敛，不强杀其他任务 |

以上数字是可审查目标而非已实现承诺。目标未达时保留真实数据、解释瓶颈/环境，缩小变更或提出调整，不能挑最快一次、换小模型、降低质量门槛或隐藏失败。

## E. 高风险故障与兼容矩阵

- 恢复：入队写入后、准备文件发布/DB记录之间、清缓存后、局部窗口完成后、最终发布前/后退出；每点检查source/chunk/plan/attempt/artifact一致及幂等。
- 取消：队列、hash、runtime准备、模型加载、对齐、外部下载、发布；发布原子操作不留半文件，取消状态不反写已完成成果。
- 并发：同client_request_id、同音频不同稿、同稿不同档位、共享runtime、同cache写入、详情/摘要乱序；验证锁/owner loop和文件身份。
- 兼容：旧job/plan/schema、legacy缓存、旧客户端不带导入字段；新增字段缺失有明确默认。迁移在隔离旧DB副本执行，保留前后schema及row counts，不改真实库做试验。
- 运行环境：无模型缓存、旧模型目录、离线、下载失败/中断、音频损坏、Windows文件占用、路径含中文/空格/emoji、磁盘空间不足；模型/下载实验用隔离根目录。
- UI：1366×768、1200×800、1080×720；导入→预检→创建→等待→取音频/SRT→理解失败→修复→取消后重启。截图与键盘路径必要，真实Tauri文件对话框/拖拽/生命周期不能仅靠浏览器mock签收。

回退方案必须分开描述代码、数据库、缓存、用户产物。旧二进制不一定能读取新schema，回退应验证其兼容或恢复备份；不得让旧程序静默覆盖新任务。现有好音频/SRT保留，缓存迁移失败可拒用但不删除唯一证据。

## F. 命令与环境约束

以下为后续执行参考，**此次方案复核没有重跑产品测试或安装/发布命令**；已有实施测试记录见implementation-log.md。执行时使用隔离测试数据，优先用现有工具，路径含空格时规范引用；不得默认把未批准的未跟踪测试纳入全量集合。

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONPATH = Join-Path (Get-Location) 'sidecar'
& '.\sidecar\.venv\Scripts\python.exe' -B -m pytest sidecar/tests/subtitles sidecar/tests/text -p no:cacheprovider
& '.\sidecar\.venv\Scripts\python.exe' -B -m pytest sidecar/tests/alignment sidecar/tests/engine -p no:cacheprovider
npm run test:frontend
& '.\node_modules\.bin\tsc.cmd' --noEmit
```

针对工作包选择必要目录及隔离basetemp，先确认测试不会连接真实Azure、打开真实数据库或下载模型。单包测试后再跑共享seam相关组；选定范围集成时扩展到后端全量、frontend、build、Rust适用组和E2E。现有可用命令为 `npm run build`、`npm run test:e2e`、`cargo test --manifest-path src-tauri/Cargo.toml`；以package.json/Cargo当前版本为准，不临时下载另一个CLI代替。

release consistency可单独只读检查；release:check聚合还会写SBOM并检查制品/生命周期，不能当普通lint随手执行。T11按 [发布runbook](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/operations/release-engineering-runbook.md) 在具备授权与环境时使用 `npm run release:check`、`npm run release:check:signed`、runtime-clean、artifact/qualification验证及冻结候选流程。签名/真实硬件/24小时条件缺失就标internal，不伪造stable资格。

## G. 每批交付的审查模板

```text
工作包与批准范围：
触发问题及修改后行为：
改动文件/接口/迁移：
对应回归与原失败信号：
结果（通过/失败/未测），证据路径与身份：
真实音频/模型/收费服务是否使用：
性能原始值、比较口径与输出差分：
兼容性、剩余限制和回退方式：
用户原有改动保护核对：
状态：代码完成 / 自动化通过 / 现场通过 / 发布资格（分别填写）
下一包及依赖：
```

用户可据该模板逐批接受、要求修改或暂缓。对方案的总体认可不应被误读为所有实验结论都成为正式产品要求；执行范围和D1–D5的选择记录在execution-status.md。
