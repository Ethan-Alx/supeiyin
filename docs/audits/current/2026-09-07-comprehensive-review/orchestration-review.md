# 编排、持久化、用量与 API 审查分报告

审查日期：2026-09-07。源码：`codex/v3.0-reliability-recovery`，commit `d9cc9867df6ef4279c400ba168fa99f03f2d89fe`，`version.json` 为 3.0.1。本报告只读审查及隔离验证，不实施修复。现场同为 3.0.1，但未得到安装包二进制与 commit 的逐文件对应证明，以下“当前版本”均指该源码；现场归因另列。

已读 AGENTS.md、CONTEXT.md、docs/README.md、docs/adr/README.md。当前没有 Accepted 独立 ADR。保护用户已有未跟踪 `tools/subtitle_rescue.py` 及 `sidecar/tests/tools/test_subtitle_rescue.py`，未执行或修改它们。本子审查只写此报告及经主代理要求归档的脱敏隔离证据。

## 结论与现场解释

1. `completed + needs_repair` 有明确后端语义：音频可用，字幕失败。`job_manager.py:1482-1501` 保留音频后标记字幕待修复。不能据此断定任务状态存储损坏。但仅字幕任务的用户目标尚未完成，应由展示层优先表达“字幕待修复”。
2. 仅字幕创建明确设置 `mode=REST`、`account_id=local-subtitle`、`voice=local-subtitle-only`（`api/app.py:2010-2021`），经 `prepare_subtitle_import → _run_subtitles(force_local=True)`（`engine/job_manager.py:262-283`）。该路径没有 REST/Batch 合成器调用。修复的 `rebuild_subtitles → _run_subtitles` 也只复用 `merged_path`，现有测试验证 TTS 调用为零、用量增量为零。
3. 主代理现场证据显示五任务均有 local_forced_alignment、chunk-local、accepted=true 的 Broker 记录。因此顶层 provider=none、trust=unknown 并不代表未运行本地对齐。O-01 隔离复现了这一明确的诊断失真路径：可信候选存在、映射失败、顶层变 none/unknown，运行时与耗时明细未保留。
4. 同一任务的恢复计划具备指纹与历史检查（`job_manager.py:812-826`），但它按 job ID 查历史。A/D 是两个不同 job ID，即便输入/候选相同也不由此机制阻止。重复命中新建任务或重用完全相同候选，不会自动改变确定性映射、布局和验证结果。不能把 revision 当重试次数。
5. 音频复用有边界：导入任务引用原音频路径，`_prepare_subtitle_import` 验证并记录 chunk SHA（`job_manager.py:322-323,369-372`），没有复制原音频到任务专属目录；修复开始重新算音频 hash（1324）。使用者移动、替换或删除导入文件会影响恢复。没有证据表明本次五例由此引发。

## 发现登记

### O-01：映射/布局构建失败时丢失已完成对齐的诊断上下文

- **P2，已验证缺陷，高置信度。** 当前源码；本地对齐已返回但 `pipeline.build` 抛映射或 ValueError 时触发。影响 REST、Batch、仅字幕、字幕修复共用服务；严重性来自长期失败难以定位、错误引导重试，非声称音频受损。
- 源码链：`subtitles/service.py:583-586` 已获取 `source/details/runtime`；`329-361` 的 failure_diagnostics 不纳入上述信息；`58-80` 固定 `timing_trust={provider:none, level:unknown}`；`655-663` 或 `714-724` 抛带该诊断的错误；`subtitles/failure.py:24-29` 用新诊断整体替换 job quality，并把 source/timing_source 置空。成功发布才传 details/runtime（`service.py:725-739`）。
- 隔离证据：`evidence-orchestration/additional-results.json → diagnostic_loss`。注入一个公开 `SubtitlePipeline.build` 失败，假对齐器返回可信、accepted=true 候选、elapsed_seconds=123 与 runtime CPU。结果候选保留，顶层 none/unknown，`alignment_details_retained=false`、`alignment_runtime_retained=false`。
- **反证与边界：** 不是所有失败诊断都丢。候选、Broker attempts、mapping_failure/first_failure 在此路径保留；publisher 自身的失败另有 `publisher.py:235-238,323-325` 的来源/失败阶段保留，现有管理器回归测试覆盖。因此应修失败封装，不应笼统称“诊断系统全部失效”。此复现证明现场空字段可由实现产生；现场耗时具体值仍需 runner 元数据/日志确认，不能由零倒推从未执行。
- 方向：失败上下文始终记录“最后实际执行 provider”“候选信任”“发布决策”三项，保留累计阶段耗时、runtime、缓存及已取得 anchors；未运行/未知用 null 语义，不填零。区分 mapping、pipeline validation、publication 阶段。
- 验收：对齐成功后分别注入 mapping、flash-cue、publisher 失败，经 service→manager→SQLite→API 一路断言来源/耗时/阶段保留且音频 completed。工作量 M，风险中：需兼容旧报告字段，避免把 candidate trusted 误标为字幕可发布。

### O-02：REST 手动重试重置编号导致物理请求账本去重、旧阶段证据被覆盖

- **P2，已验证缺陷，高置信度。** 当前源码；一个 chunk 收到部分响应后发生 NetworkReadError，用户再次重试同 chunk，第二轮复用 attempt 数字。影响本地预计用量、重试史和诊断；不等同于已证明 Azure 账单重复收费。
- 源码链：`engine/job_manager.py:520` 重试调用 `persistence/repository.py:4391-4409`，其中 4397 把 attempt 重置 0；`engine/scheduler.py:245-265` 的 possibly_charged physical_attempt_id 只由 job、chunk sequence、attempt 拼接；`repository.py:1986` INSERT OR IGNORE 忽略碰撞。阶段记录 ID 同样由这些编号拼接（`scheduler.py:317-319`），`repository.py:1153-1163` ON CONFLICT 覆盖旧证据。
- 隔离证据：`additional-results.json → rest_reset`。通过现有 `run_pending_chunks` 公共接口，每轮 max_attempts=1，worker 收到 128 字节后抛 NetworkReadError；两轮之间调用真实 `reset_failed_chunks`。实际 worker 调用 2 次，用量记录 1 条，stage_attempt 1 条。预期两次物理请求记录均存在，逻辑 chunk 仍为一个。
- **反证：** 一轮内自动重试的 attempt 会增加；成功 REST 响应有 request_id 时默认物理ID采用该 request_id，所以不能扩大为所有 REST 记账都重复去重。已完成 chunks 被正常跳过，现有测试证明。缺陷在跨人工恢复周期身份复用。
- 方向：把逻辑 chunk identity、恢复周期/单次请求 UUID、当轮重试编号分开；物理请求历史追加，幂等只针对同一真实尝试重复持久化。REST recovery part ID 也由当轮 index/attempt 组成（`rest_job.py:457-459,483-485`），应同批检查。其失败部分响应目前仅记录 stage，没有与 scheduler 对齐的 possibly_charged ledger（431-464），列为同账本一致性修复范围，不另虚增发现数。
- 验收：部分响应失败→人工重试→再次部分失败/成功；重启后继续；三轮恢复；completed chunk 不重发；每物理请求计一次，同请求重复落盘仍不重复。工作量 M，风险中：需保留旧账本和已有校正，不追溯伪造精确 Azure 费用。

### O-03：Batch 重启/失联后直接接管已存在远端任务时漏建本地用量记录

- **P2，已验证缺陷，高置信度。** 当前源码；远端已接受 PUT，但进程在本地记账之前退出，下一轮 GET-before-PUT 找到匹配任务。影响本地用量及配额提示的完整性，不会由此再发第二个 PUT。
- 源码：`engine/batch_job.py:278-315` adopt 后将 `batch_submitted=True`（302）；只有 `if not job.batch_submitted` 分支（316）会记录用量（481-495）。因此 adopt 直接走 else polling（515）。后续 provider billing 回填只是 UPDATE（`repository.py:2287-2295`），没有记录时不会补建。
- 隔离证据：`batch-adopt-result.json`。假远端 GET 返回匹配 description 与 Running，submit 若调用即断言失败，poll 用合成超时结束。实际 remote states 为 prepared/adopted/polling_timeout、batch_submitted=true、submit_calls=0，但 usage_count=0。该场景模拟中途恢复边界，不连接真实 Azure。
- **反证：** 同一次运行 PUT 抛错后立即 reconcile/adopt 的另一分支会继续经过 481 记账，已有 `test_batch_submit_lost_response_is_reconciled_and_adopted_immediately` 通过；不能把它混同为本发现的跨运行直接 adopt。已有账本记录的重复 polling 也不应该再次计账。
- 方向：以远端 synthesis_id 为稳定物理操作标识，确认 adopt 或 submitted 后统一幂等 ensure usage；provider-reported 回填前保证相应记录存在。不得为了记账重新提交合成。
- 验收：在远端接受后、本地提交状态/账本写入前故障注入，重启后仅 GET/poll，恰好一条本地操作；原本存在一条时仍一条；provider billing 可回填；终止后另建 ID 则另计操作。工作量 S–M，风险中。

### O-04：用户主动取消恢复也被“禁止重复确定失败”门禁阻止再次执行

- **P2，已验证缺陷，高置信度。** 当前源码；相同恢复计划尚无确定性失败，只被用户主动取消；取消前后身份维度不变。
- 源码：`job_manager.py:827-834` 记录计划；`1431-1461` 把 attempt 记为 cancelled；`repository.py:3082-3089` 将计划 outcome 同步 cancelled。`subtitles/recovery.py:327-340` 只允许 completed/publishable/review，因而 cancelled 也拒绝，错误文案称“上次失败完全相同”。入口 `job_manager.py:812-826` 执行该限制。
- 隔离证据：`cancellation-results.json → recovery_cancel`。已存在音频、needs_repair 作业，假字幕服务开始后等待；公开 manager.rebuild_subtitles→cancel→wait→相同 rebuild，结果 InvalidTransition，提示改变 provider/mapping_strategy。合成器始终禁止调用。
- **反证：** 如果 cancellation 同时改变 failure_class/identity，下一次可能产生新指纹而绕过限制；不是每个取消都必现。对真正确定性失败的同计划阻断仍应保留。复现使用 unknown 初始类别是合法公共接口状态，不据此认定本次现场 A–E 曾受影响。
- 方向：区分确定失败、用户取消、关机中断、执行中状态。对未完成的相同计划允许显式继续/重试；并记录取消位置，不暗中重复完成工作。
- 验收：排队取消、对齐途中取消、应用关闭后恢复均可重新执行原计划；确定性失败同计划仍被阻断；音频 hash 不变，Azure 用量为零。工作量 S–M，风险中。

### O-05：取消排队字幕任务会永久抬高显示队列位置

- **P3，已验证缺陷，高置信度。** 当前源码，字幕 worker 只有一个且已有活动作业时取消等待者。用户看到无真实等待者的排队数字；未观察到 semaphore 许可泄漏。
- 源码：`subtitles/concurrency.py:43-58` 先 waiting+=1 再 await semaphore；该 await 位于 try 外。取消等待时不会执行 61 的减 waiting，也不进入后续 finally（77-80）。
- 证据：`cancellation-results.json → queue_cancel`：占用一名 worker，取消另一 waiter，再释放占用；下个唯一作业 queued queue_position=2/active_workers=0，acquired 后 queue_position 仍为1。
- **反证：** worker 实际仍成功取得并释放，不能描述为队列死锁。进程重启重建 gate 后恢复。
- 方向与验收：等待生命周期用 try/finally 平衡计数；重复取消 N 个等待者后队列位置仍准确，容量不变，已取槽位正常释放。工作量 S，风险低。

## 已证伪与不应扩大解释的风险

| 检查 | 结果/证据 |
|---|---|
| REST 已完成 chunk 会自动重发 | 当前 scheduler 和 retry 只挑缺失/失败；现有 completed-chunk 测试通过，不成立。故障窗口尚不能声称端到端 exactly-once，Azure HTTP 与本地事务间没有分布式原子性。 |
| Batch lost response 必然二次 PUT | 已有 GET-before-PUT、description identity 和 ambiguous reconcile 保护，`batch_job.py:250-315,387-480`；相关现有测试通过。O-03 是漏账问题。 |
| 同名不同作业产物互相覆盖 | `media/publisher.py:138-151` 遇已有非本作业目的地追加序号，并有全局 publication lock；仅看 safe_name 不足以认定覆盖缺陷。 |
| 重建字幕在命名管道临时事件循环被取消 | `transport/named_pipe.py:210-241` 临时 loop 白名单 POST 不包括 rebuild；该请求转 owner loop。已证伪，不列问题。 |
| only-subtitle cancelled+pending 是日常取消状态 | 正常创建一开始 completed+pending（`api/app.py:2026-2038`），活跃取消由 `job_manager.py:468-471` 改为 completed+needs_repair；前端对 cancelled+pending 的标签异常暂缺当前正常路径可达证据。 |
| revision 等于尝试数 | coordinator 持久化状态/进度也增加 revision；用于并发比较，不是重试数。 |
| 无顶层 provider 就无候选 | O-01 和现场 Broker accepted=true 明确反证。 |
| 字幕失败毁坏音频 | manager 明确保留音频；256 项本次目标测试内含修复/取消/恢复回归。 |

## 其他设计与性能观察（非已验证缺陷）

- 当前 Coordinator 的 aggregate CAS、同步 job/artifact/intent 事务、DatabaseExecutor、StageAttempt、SubtitleAttempt、TimingBroker、ArtifactPublisher 已提供可用分界。收益来自把诊断和恢复身份做完整，现有证据不支持为这些问题全面重写。
- `repository.recover_after_process_start:4411-4504` 通过批量 SQL 改状态而不增加 revision。与前端同 revision detail 优先策略组合时应做重连专项验证；本报告尚未复现真实页面状态倒退，不列已验证用户缺陷。可把 startup recovery 也纳入 revision 契约。
- 恢复计划构造会同步读取音频全部字节计算 hash（`subtitles/recovery.py:145-157`），rebuild API 直接调用 manager（`api/app.py:2778-2785`）；preview 已 to_thread。对大音频或慢磁盘有主循环阻塞风险，尚未测量现场硬件，因此不报优化百分比。设计可缓存受文件 identity 验证保护的 digest，或将整个计划计算离开主循环。
- `subtitles/failure.py:24` 整体替换 quality 使历史阶段信息依赖其他文件/表保存，失败信息和观察信息属于不同生命周期；建议先引入结构化 AttemptFailureEnvelope（内部设计，不自动新增公共接口），复用现有 SubtitleAttempt，而非扩展更多互相含义重叠的顶层字段。
- 账号配置及 credential snapshot、quota period、usage idempotency 的现有 API/Repository 测试通过。本地 ledger 是估算而非 Azure 账单，O-02/O-03 修复也必须维持这一语义。
- API Session Bearer/CORS、账号响应脱敏、diagnostic bundle secret redaction、Windows named-pipe authentication/roundtrip 的目标测试通过。静态没有发现需要在本次子范围新增高危安全结论的证据；不等于完成渗透测试或真实所有历史日志脱敏证明。

## 验证记录与覆盖

所有实验使用合成文本、假对齐器/合成器/远端接口；无真实素材上传、无真实合成、无收费调用。`PYTHONDONTWRITEBYTECODE=1`、`PYTHONPATH=<repo>/sidecar`，pytest 禁用 cacheprovider，basetemp 位于独立临时目录。首次 pytest 因未先创建 basetemp 父目录发生 98 个 setup error、15 passed；建立授权临时目录后重跑同组全部通过，此为审查命令准备错误，不计产品失败。

| 运行 | 范围 | 结果 | 证据 |
|---|---|---|---|
| 现有测试组1 | engine: job_manager、job_coordinator、batch_job、rest_job、rest_recovery；persistence/repository；usage/billing；diagnostics/bundle、redaction；subtitles/recovery | **113 passed / 66.56s** | 临时 `pytest-baseline.log` |
| 现有测试组2 | api、domain、transport、accounts 全目录；engine/scheduler、batch、rest、endpoint_health | **143 passed / 30.19s，1 warning** | 临时 `pytest-remaining.log` |
| 隔离 Batch | 假远端直接 adopt、poll timeout | submit 0，usage 0 | `evidence-orchestration/batch-adopt-result.json` |
| 隔离 REST / diagnostics | 两轮部分读取失败；可信本地候选后 mapping 抛错 | 2物理worker仅1账本/1历史；丢 runtime/details | `evidence-orchestration/additional-results.json` |
| 隔离 cancellation | 排队取消；恢复取消后重新恢复 | 队列数字泄漏；相同计划重跑被阻断 | `evidence-orchestration/cancellation-results.json` |

Warning 来自本地 FastAPI TestClient/Starlette 的 `httpx` deprecated 建议用 httpx2；本次没有升级依赖，不据此认定产品回归。

最小复核脚本均保存在 `C:/Users/30869/AppData/Local/Temp/supeiyin-audit-20260907/orchestration-agent/`：`reproduce.py`、`reproduce-more.py`、`reproduce-cancellation.py`。从仓库根目录使用 `sidecar/.venv/Scripts/python.exe` 执行，`PYTHONPATH` 指向 `sidecar` 即可。只写各脚本自己的上述临时目录，不读取真实作业数据库。

边界：未做 Azure canary、真实费用核对、99分钟音频重新对齐、真实断电实验或安装包实机端到端操作。前端实机/浏览器以及本地模型行为由其他分报告覆盖。现场仅抽出的必要元数据由主报告统一索引，本报告不重复复制文稿或 timings 正文。

## 官方依据

代码 Batch API version 为 `2024-04-01`（`engine/batch.py:207`）。Microsoft 对该版本 [Batch Syntheses Get](https://learn.microsoft.com/en-us/rest/api/batchtexttospeech/batch-syntheses/get?view=rest-batchtexttospeech-2024-04-01) 的定义是按 ID 查询操作，结果含 `properties.billingDetails`；这支持“接管后继续查询而非重复创建”与“从 provider billing 回填”方向。检索日期 2026-09-07。官方文档不能证明现场收费，本报告不作这种外推。

## 建议排期

第一阶段和字幕根因修复同步完成 O-01、O-04，使失败可定位、取消可继续。第二阶段处理 O-02/O-03，保证恢复后的用量及历史可信；O-05 可同批小修。随后测量长音频恢复计划 hash 与数据库进度写入成本，再决定性能改动。每项先通过现有 public seam 写回归验证，原音频及跨语言字幕契约保持独立。此路线为提案；未实施任何修复。
