# 恢复、持久化与文件身份续审

日期：2026-09-07。只读审查当前源码，未修改产品、现有测试、真实数据库、运行时或安装环境；没有 Azure 请求、下载、安装、真实文稿读取或模型执行。新增的结果、稿件、WAV、假 worker、SQLite 均在 `%TEMP%/supeiyin-audit-round2-20260907/recovery-agent/`。实验脚本只在该临时目录；本报告与 evidence-recovery 内 JSON 是唯一仓库输出。

已读 AGENTS.md、CONTEXT.md、上一轮 orchestration-review.md，并沿现有源码验证上游入口。下列“已验证”指合成输入和故障注入下的实现行为；不意味着已证实五个现场任务由此导致。

## 结论

本轮发现两个此前未登记的可达恢复问题：恢复时遗失修复执行选项，以及外部稿件变化后重启覆盖已有源文快照、保留旧 chunk。上一轮慢盘阻塞和缓存身份假设获得公共接口实验支持。启动 revision 不递增得到存储层验证，但没有证明现场发生陈旧状态覆盖，不将其升级为已发生的数据丢失。

| 编号 | 严重性/证据 | 结果 |
|---|---|---|
| R2-REC-01 | P2，公共 manager 恢复实验 | 已保存“仅重排版”等参数，重启后传给字幕服务的参数恢复为默认 false |
| R2-REC-02 | P2，真实创建 API + 启动准备实验 | 外部稿件变化后，重启覆盖已保存原文快照及 hash，既有 chunk 保留旧文 |
| R2-REC-03 | P2，真实 API 慢 I/O 注入 | 8MiB 音频每次 read 注入50ms，共9次，使主循环最大 tick 间隙达到511.99ms |
| R2-REC-04 | P2，公开 align_job + 假 worker | worker 更新但输入/model名/pipeline版本不变，仍复用旧结果；清缓存后才执行新worker |
| R2-REC-H01 | 契约缺口已验证，用户故障未证实 | 启动恢复改变 running→queued 而 revision 3→3，旧对象 CAS 仍可写入 |

## R2-REC-01：重启恢复丢失已经持久化的字幕修复选项

**触发与影响。** 用户启动“仅重排版”或强制本地/清缓存/低置信度修复，在任务持久化后、执行结束前进程退出；重启后台自动接续时没有重放原修复选项。用户选择的有限工作可能变为一般对齐，或者原本要求清缓存却继续使用缓存。这是修复意图未被忠实恢复，可能造成额外等待和重复无效工作；没有证据导致 TTS 重发。

**源码链。** `engine/job_manager.py:827-834` 保存恢复计划，`835-851` 把 plan 放入 job quality，正常新启动在 `862-870` 显式传 force_local、clear_cache、low_confidence_only、relayout_only。重启走 `139-167`，REST/Batch已有音频任务走 `_schedule_subtitles`，其 `1257-1259` 只调用 `_run_subtitles(job_id)`。`1299-1307` 四参数默认 false；`1312-1318` 虽读取 recovery_plan，却没有还原这四项。`1398-1403` 把默认值传给真正的 SubtitleService。

**隔离证据。** `evidence-recovery/restart-options.json`。经真实 `rebuild_subtitles` 生成持久化状态，替换任务创建点使协程不执行，模拟“写入成功、尚未执行的进程丢失”；然后用新的真实 manager.start/wait 读取同一合成库并启动。只在字幕服务边界录参后抛合成异常终止：

- relayout_only 请求/持久化为 true；重启服务实参为 false。
- force_local、clear_cache、low_confidence_only 请求/持久化均为 true；重启服务实参均为 false。

**上游反证与边界。** 正常、不重启的调用明确传参，是正确路径；不是这些按钮日常都无效。仅字幕导入在重启走 `prepare_subtitle_import→_run_subtitles(force_local=True)`（`163-167,262-283`），仍保留强制本地，但其他修复参数同样未恢复。`repair_windows` 列表仍在 `_run_subtitles:1356-1360` 从计划恢复，因此不能说“所有局部窗口必然丢失”或“必然全文重对齐”。但 relayout_only 的保护明确位于 `subtitles/service.py:557-562`；参数变 false 后可达 `563-575` 本地对齐分支。假服务只验证入口参数，未实跑模型测量其实际耗时。

**方向/风险/验收。** 从同一持久化恢复计划规范化生成执行参数；首次执行和启动接续共用该内部转换，避免两套默认值。对 clear_cache 需保存“尚未执行/已完成清理”检查点，避免每次重启删除刚生成的有效 checkpoint。测试在入队、缓存清理后、对齐中、发布前退出，重启后保持原 scope/relayout约束，已完成音频不合成；恢复过程仍允许取消。工作量 M，风险中。

## R2-REC-02：仅字幕任务重启会用外部新稿覆盖已有快照，但保留旧 chunk 文本

**触发与影响。** 用户以外部文件导入稿件，任务已准备、正在生成字幕时退出；此后外部文件修改，重启后台自动恢复。系统本已有任务快照，却重新取原路径并覆盖快照、source-document 和 input hash；既有 chunk 不更新。这破坏源文身份及内部一致性，可能使恢复变成另一篇稿件的任务。外部文件被移动/删除时，也会重新读取原路径失败，尽管任务已有完整快照。删除情形为静态推断，本次没有另做删除实验。

**源码链。** 创建API `api/app.py:1996-2000,2018-2020` 将外部 input_path/subtitle_source_path存入job，未转为已固化稿件。准备阶段 `engine/job_manager.py:327-333` 无条件 snapshot_document(job.input_path, job_dir/input.txt)，`340-351` 覆盖结构化 source-document，`353-360` 复用已有 chunk 时不更新文本，`379-382` 更新 job 的 snapshot/hash/字符数。重启 `139-165` 对 completed+generating 的 local-subtitle 任务再次调用整套准备。`text/ingest.py:33-48` 对目标快照 atomic_replace，这保证单次写入原子性但不保证文稿身份不变。

**隔离证据。** `evidence-recovery/external-source.json`。真实 `/subtitle-jobs` API返回201，合成0.1s WAV通过实际验证；第一次准备完成后在 `_run_subtitles`入口注入不执行模型的中断边界，数据库保持generating。将合成外部稿件从 `original alpha source` 改成 `replacement beta source`，新的 manager.start/wait 恢复后：

- input.txt 从 original alpha source 变为 replacement beta source，input_sha256随之改变。
- 既有 chunk.text 仍是 original alpha source；snapshot_matches_chunk_after_restart=false。
- 无TTS、模型调用或真实文件参与。

**反证与边界。** 外部文件内容未变时没有该差异；粘贴正文生成的内部输入文件通常不会被用户外部编辑。正常字幕服务优先读取已保存 `source-document.json` 和 input_snapshot（`subtitles/service.py:744-765`），说明系统已具备可复用源文，问题是重启无条件重新准备，而非所有服务都无视快照。此前报告仅指出外部音频是引用关系，本发现针对已经保存下来的**文稿快照被重启覆盖**，不是重复同一观察。未证明现场A–E外部稿件曾改变。

**方向/风险/验收。** 区分“尚未完成初始准备”和“准备完成后接续字幕”。后者应验证并复用任务固化的 SourceDocument、input hash、chunk身份；外部文稿变化作为新任务或明确的更换输入操作，不能在启动恢复静默覆盖。初次准备宜事务化登记已完成阶段，文件/DB崩溃窗口通过可重入检查点补齐。验收外部稿件修改/删除后重启，已固化源文与chunk仍一致；若快照本身损坏则明确需修复，不悄悄切换到外部新稿；首次未准备完可继续完成。工作量 M，风险中。

## R2-REC-03：修复API同步音频hash阻塞事件循环

**触发与影响。** `/jobs/{id}/subtitles` 的异步路由直接执行同步 manager.rebuild_subtitles，恢复计划在当前线程遍历全音频。慢盘、网络映射路径、杀毒扫描或很大的音频读取期间，同一事件循环的其他请求/心跳/取消分发无法前进。这影响响应能力；不是证明声学推理本身变慢。

**源码链。** `api/app.py:2778-2785 → job_manager.py:772,781-790 → subtitles/recovery.py:145-154`，按1MiB同步read直到EOF。此外 `_subtitle_recovery_identities:966-999` 同步hash所有持久化candidate artifact。preview路由已将计划构造放到线程（`api/app.py:2792`后），`_run_subtitles:1324`的音频hash也已to_thread，因此主要缺口是正式执行入口的计划/身份计算。

**证据。** `evidence-recovery/results.json` api_control/api_slow_read。真实FastAPI/manager/SQLite，8MiB合成文件，Path.open仅针对该文件注入每read 50ms（包括EOF，共9次，450ms）；字幕后台实际生成被stub，避免模型/网络。

| 指标 | 控制组（未注入额外read等待） | 注入慢read |
|---|---:|---:|
| HTTP结果 | 200 | 200 |
| 请求耗时 |126.23ms|552.38ms|
| 5ms ticker的最大间隙 |66.84ms|511.99ms|

这是同进程ASGI调用，不含真实浏览器、命名管道或现场磁盘。控制组亦含同步SQLite等开销；不能将511.99ms全部归因于磁盘，也不能根据单次实验报告现场性能百分比。它验证了延迟会传到主循环，而非估计真实盘速。

**方向/风险/验收。** 将纯文件身份计算/计划预计算移到有界线程，在owner loop做状态检查、计划落盘和task创建；不要直接把整个 rebuild_subtitles 包进to_thread，它内部调用asyncio.create_task，依赖owner loop。将音频验证、hash和后续runner读取按阶段合并或安全复用，文件变化/身份验证必须先于digest缓存复用。观察preview、正式rebuild、attempt开始与runner cache lookup分别hash全音频，存在重复I/O优化机会；没有测算实际99分钟文件收益。验收同样慢read注入时健康检查/取消请求仍可推进，输入变化不会误用digest，相同任务并发请求仍幂等。工作量 S–M，风险中。

## R2-REC-04：worker/runtime变化没有独立的对齐缓存身份

**触发与影响。** 对齐worker修正或运行时/同名模型更新，但model名称和SubtitlePipeline.version未变化时，默认align_job直接返回旧timings。新算法得不到执行，用户重建可能再次得到旧问题；新的任务也可能命中共享缓存。

**源码链。** `alignment/runner.py:375-400`的key包含源文/音频内容、语言、model名称、pipeline版本及scope/retry/window维度，却不含worker build/version、模型revision或运行时依赖身份。`129-164`在prepare后查job/shared cache并立即返回；甚至早于 `165-166` worker文件存在检查。worker checkpoint签名 `alignment/worker.py:317-342`同样没有worker/model revision身份。恢复计划所谓runtime_identity取的是job已有quality历史（`job_manager.py:994-1000`），不是当前实际运行时状态；因此不能充当当前worker身份的替代。

**证据。** `results.json → worker_cache` 经真实公开align_job及真实文件cache，假runtime、假subprocess仅生成timing。首次worker-v1产生1000ms；改临时worker文件为v2（假worker执行应产生1500ms）后再次默认调用仍返回1000ms并标记reused cache，worker累计只执行1次；clear_cache=True后返回1500ms，累计2次。

**反证与边界。** 音频/源文hash、语言/model名、pipeline版本变化会改变key；不是所有升级都用旧缓存。若发布流程保证每次worker行为变化都增加SubtitlePipeline.version，能主动规避该例；当前key自身没有该独立保证。clear_cache是有效逃生通道。该实验不证明真实GPU/CPU转换一定应该清缓存，设备差异本身不必然改变正确timing；应只加入影响计算语义的模型/worker版本，避免将每次硬件探测值加入key造成不必要全量重算。现有Broker仍验证候选，不能声称所有旧缓存都会发布为坏字幕。

**方向/风险/验收。** 给worker算法/模型revision明确的稳定身份，与布局pipeline版本分开，落入cache/checkpoint及diagnostics。布局修改应尽量复用合格声学证据，声学算法改变应能选择重新计算。验收worker算法变→不复用旧timing；仅布局规则变→可复用timing再验映射/发布；内容或scope变→正确失效；无变化→仍命中共享cache。工作量 M，风险中，主要成本是旧缓存迁移和避免过度失效。

## R2-REC-H01：启动恢复revision契约及上一轮表述更正

`repository.recover_after_process_start:4426-4504`修改job/audio/subtitle状态、updated_at却不增加revision；未更新user_intents。`results.json → startup_revision`通过真实Repository API构造running job，恢复为queued但revision保持3。保存恢复前取得的旧对象，在其transition增加revision后以expected_revision=3写回，CAS被接受，状态成为retry_wait。

**可证明的是存储层CAS无法识别这次恢复突变。** 实验人为保留了跨恢复调用的旧对象；正常新进程没有旧内存，因此它本身不证明生产环境必有陈旧写入。manager.start以后台task恢复且_accepting=true（`job_manager.py:91-101`），值得进一步针对恢复期间命令请求与coordinator执行交错测试，但本轮未完成该真实并发复现。建议契约修正同步推进job/artifact/intent revisions，验收只修改受影响记录、恢复重复运行幂等、CAS拒绝旧版本。

上一轮将此与“前端同revision detail优先策略”关联不够准确：`src/App.tsx:710-728`没有revision比较；`fetchJobsPage:739-757`、`applyJobDetail:760-772`也未先过滤revision，`applyJobs:688-696`直接setJobs。`refreshJobs:981-991`有jobsRefreshInFlight保护列表刷新，但detail请求被fire-and-forget，`535-543`的cancelled只保护所选job effect生命周期。因此本轮明确更正：**项目要求有revision契约，不等于当前前端已实现比较。** 未做前端组件延迟响应实验，不把“必然页面倒退”登记为本次已验证缺陷。

## 速度与产品建议

1. 恢复应先忠实复用已完成阶段；R2-REC-01和R2-REC-02既影响可靠性，也可能制造无意义的重新准备/全量对齐。先解决此类重复工作，再考虑增加并发。
2. 显示“等待输入验证、读取音频身份、复用声学缓存、仅排版、执行对齐”的真实阶段，缓存命中同时展示生成该证据的worker/model版本。用户应能理解为什么重试很快或重新等待很久。
3. 把快照、hash、duration、file identity形成一个经校验的输入清单，在阶段间复用；大文件digest要防止读取过程中外部文件修改，不能只按路径缓存。
4. 建立恢复性能场景：慢盘、外部稿件变化、只排版中断、局部修复中断、版本升级后的cache。分别统计API响应、准备I/O、模型加载、对齐、映射/布局、发布，避免将“模型速度”和“桌面响应”混成一个百分比。

这些是实施建议，未改产品。复核脚本：临时目录的 probe.py、restart-options.py、external-source.py；运行时 `sidecar/.venv/Scripts/python.exe`、PYTHONPATH指向sidecar、PYTHONDONTWRITEBYTECODE=1。现有测试没有修改。本轮未重跑大组测试，三个实验均完成且结果JSON与本报告一致。

