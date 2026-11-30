# T00–T11 完成审计

2026-09-08。范围来自用户“按方案全量修改并打包3.1”及implementation.md、acceptance.md；T12按原方案独立研究。本表按条款核对，不把安装包存在或测试总数当作完成证明。

**结论：T00–T11代码机制、适用自动化及3.1.0内部制品交付已验收；原方案单列的现场/stable资格和T12不冒充完成。** 最终身份与命令结果汇总于docs/releases/3.1.0/。历史记录保持原时点。

## 逐条要求与实现依据

| 条款 | 当前实现和实际观察 | 对应验收入口/证据 |
|---|---|---|
| T00 基线与用户工作 | 从d9cc9867未提交工作树接续；真实素材只读，rescue工具及测试独立保护；审查发现与工作包映射保留 | planning-baseline.json、execution-status.md发现映射、最终build-checkpoint.json |
| T00 可重放材料 | 合成重复段、977字符缺口、日语160字符锚点、德语引号与复合词进入公共管线回归；原A–E声学材料缺口单列 | test_historical_failure_fixtures、test_pipeline；原审查cases.md和evidence-index.json |
| T01 候选先于排版 | Service先落盘候选、策略与runtime，再进入build和Publisher；后续失败可复用时间 | test_service保存后失败/relayout、test_job_manager诊断与候选记录 |
| T01 本次事实与过滤诊断 | worker保留原始/保留/过滤数量、过滤原因、有限有效时间跨度和时长；缺失字段为未知；失败策略不冒充选择结果 | test_manifest_records_enhancement_failure_and_uses_prepared_model_directory；Broker/API/阶段事实回归 |
| T01 有界失败和报告错误 | 长差异输出有界；质量报告原子写入；报告ENOSPC不推翻已提交SRT、不覆盖原始发布错误 | test_canonical、test_publisher两种report_disk_full；最终输出中不写整份规范文稿 |
| T02 原稿固定 | 已准备任务复用快照；外部稿变化/删除不替换原稿；损坏SourceDocument拒绝；准备发布/记账之间可重入 | test_preparer四中断点×REST/Batch；Service坏源文与Manager准备恢复 |
| T02 恢复意图 | 持久化force_local、relayout、局部范围和清缓存执行身份；取消/未完成计划可接续；队列退出归还计数 | test_rebuild_restores_persisted_options_after_process_loss；Recovery及Scheduler取消回归 |
| T03 策略与检查点 | 增强普通异常保留首候选继续验证；取消传播；全合格检查点不加载模型；损坏/forced retry正确重算 | test_alignment_strategy及test_runner公开align_job回归 |
| T03 模型目录与身份 | 加载/准备使用同一模型路径；有效home缓存可复用；官方缺失权重仍有固定预期hash；实际内容变化使身份失效 | model_weight_identity实现、既有/损坏目录与权重内容回归、随包wheel revision核验 |
| T04 缺口可行性 | 零/负空间和舍入为0ms的缺字时间被拒绝；正间隙保留可信邻居；不降低映射/flash门禁 | test_mapping_rejects_missing_words_with_no_available_time、positive_gap及rounds_missing_words_to_zero_time |
| T04 局部恢复 | 精确原文/音频坐标、重叠窗口合并、成对可信上下文、最多两次扩展、次数/音频/时间预算；成功区间不改 | ScopedRepair + Service/Manager窗口、上下文、预算、模型变化与最终发布失败回归 |
| T04 写盘和中断 | 检查点原子替换期间连续取消等待旧写入结束；临时/持续ENOSPC不伪成功；存储恢复后原计划接续 | 新增checkpoint_disk_full两种故障；Manager取消/磁盘失败×clear_cache四组合，首个完成窗口不重算 |
| T04 原成果保护 | 存储错误显示SUBTITLE_STORAGE_UNAVAILABLE；保存原修复意图，恢复报告/attempt记interrupted；旧音频/SRT不变且TTS/usage为0 | test_service旧产物字节校验；test_manager_resumes_validated_windows_after_interruption_with_real_subtitle_service |
| T05 时间身份 | 音频/源文/语言/模型内容/依赖锁/worker/scope共同确定时间key；窗口缓存保存raw timing，不携带旧合并基线 | test_runner布局版本独立、窗口原文与模型变化；scoped-window-cache-current及最终集成 |
| T05 布局身份 | 新layout_identity绑定候选hash、原文hash、显示/语言档位、媒体时长、管线/solver版本与映射限制；保存于产物quality；旧手工/legacy文档未记录则省略 | test_layout_identity_binds_source_timing_display_and_validation；Service切档位、报告持久化且模型0；最终冻结API回读 |
| T05 缓存完整性/容量 | 候选32MiB、存储128MiB及32项上限；跨线程/进程锁；payload先于index的中断恢复；受阻淘汰停止增长；坏schema/hash拒绝 | test_timing_store并发、孤立payload、受阻淘汰；worker检查点损坏回归 |
| T06a 布局热点 | 规范化/宽度复用，安全ASCII快路径，字簇规则保留；成功样本同输出比较 | layout-before.json、layout-final-3.1.0.json；六语言Pipeline fixtures |
| T06b 评分与诊断 | 相等文本精确快路径、长失败diff有界；非相等保守替代仍属实验，原评分语义保留 | 100k相等三次及重复不匹配3秒限时观察；T06b原卡明确允许语义未证时保留实验 |
| T06c 响应性 | hash/纯计划在有界后台执行，回owner loop复查job/audio身份后创建任务；取消和队列容量可收敛 | test_subtitle_rebuild_responsiveness、test_executor、test_concurrency及pipe-loop归属回归 |
| T07 导入契约 | preview只读；已知目录/ZIP、多条选择、创建时身份复核；旧音频+原文接口兼容；同request id幂等 | test_subtitle_bundle_import HTTP预检/创建、旧API、重启与重复创建回归 |
| T07 输入与精度 | 路径/成员/大小/压缩比/链接/重复名校验；外部URL不读取；复杂SSML要求明确原文；纯句边界不冒充词时间 | 复杂SSML、sentence-only、部分成功、多输入错配、逆序/单位/纯标点/过期preview回归 |
| T07 完整用户产物 | 真实外部包只读导入，经创建/Manager/Service/Publisher至可读SRT；TTS、模型、用量事件0；输入hash未变 | bundle-storage-3.1.0.json（最终代码复测）；冻结小样本HTTP→SRT；三尺寸导入E2E |
| T08 REST | 物理attempt跨恢复周期唯一；完成子块音频与receipt可验证复用；中断后的账本补记幂等 | test_rest_job_resume_reuses_completed_recovery_parts各故障点；Repository usage与源span回归 |
| T08 Batch | 模糊创建先GET协调并adopt；本地补账不再次PUT；部分音频/下载失败/远端终态分别恢复 | test_batch_submit_lost_response_is_reconciled_and_adopted_immediately及部分/超时/下载恢复 |
| T09 媒体/下载 | 完整帧检查拒绝44字节伪WAV和截断；流式处理大文件；外部下载取消/截止后wait回收 | test_audio、test_downloader；media-memory-20260908.json的64/256MiB独立进程测量 |
| T09 共享runtime | 唯一准备所有者、跨进程锁、等待者独立截止/取消，最后等待者退出才收敛后台准备 | test_shared_runtime、runtime/resource/runtime API及父进程退出后代进程回归 |
| T09 Windows pipe/进程 | 子进程启动时纳入Job Object；overlapped pipe同一截止、取消并drain I/O后释放句柄/缓冲区 | Windows真实进程隔离回归、Rust named_pipe五类用例；最终冻结生命周期 |
| T10 状态一致性 | Repository写入revision/CAS、摘要/详情完整度、显式null、切换任务证据隔离；独立请求部分失败不串任务 | test_repository、job-revisions.spec.ts；前端70项、E2E26项原始记录，最终源码对应关系核对 |
| T10 三尺寸操作 | 缺省分栏60%，最小列表搜索/过滤/打开实际在面板和视口内；阶段事实滚入视口截图；键盘调整 | subtitle-stage-facts.spec.ts的1366×768、1200×800、1080×720；六张列表/详情截图 |
| T11 版本与制品 | 3.1.0/管线3.5.0，先前端再冻结sidecar及NSIS；不以中间构建替代最终源码 | 最终build日志、版本一致性、build-checkpoint、SHA-256、SBOM、provenance、artifact-verification |
| T11 集成与边界 | 适用全后端、前端、E2E、Rust、冻结sidecar/guardian及两轮桌面生命周期；未签名按internal保留限制 | 最终集成XML、release-check.log、frozen-tests.xml及本页下一节 |

表中测试集合有重叠，不相加。测试名称与实际结果索引见completion-test-index.json；该索引仅提供定位，行为结论以上述实现和对应测试体为依据。

## 外部资格与原方案允许的限制

- A–E原始音频及对应真实声学输出仍缺。A/D约0.4515、C约0.6585的旧候选应拒绝；这不等于已获得字幕。B/E的零/负时间机制修复也不代替真实局部对齐与听辨。
- 当前结果包速度仅适用于约48分钟、已有合格时间候选的路径，仍有review阅读提示、未试听，不声称任意99分钟音频秒级对齐。
- T06b非相等评分替代按原实验条款保留；重复不匹配仍有性能限制。T12新后端、声学批处理与硬件比较按原计划暂缓，未偷偷改用较小模型。
- 浏览器流程不能证明原生文件对话框和所有Windows拖放条件；冻结程序与真实桌面启动/退出另有证据，完整原生交互和硬件矩阵仍待现场。
- 无签名、干净Win10/11及CPU/GTX1060/RTX4060/RTX5060矩阵、真实Azure canary和同一候选24小时证据。依原T11/runbook交付internal安装包；不宣称stable，不替换用户现有安装、不上传素材、不进行收费调用。

## 兼容与回退

本轮使用可选诊断字段和版本化JSON身份，没有增加数据库DDL；旧记录不伪造缺失诊断。时间候选和完成音频独立保存，改变显示档位不使声学身份失效。旧版本不应读取不理解的检查点schema；回退代码不删除原稿、音频、候选或已发布SRT。新增布局身份是已生成布局的依据，不能仅凭key或旧quality跳过SRT回读与当前门禁。

## 最终核验记录

- 最终后端：790通过、2项需冻结环境；实际制品另跑两项均通过（2.35秒）。布局身份后共享管线265项通过为过程记录，不相加。
- 前端70、浏览器26、Rust23的相关22份源文件与已验证构建快照相同；本轮前端和Tauri/Rust重新构建成功。
- 完整源码与工件核验：85份差异文件构建后hash未变，两份用户rescue原hash保持；git diff --check通过。
- 性能：最终布局三次中位1.272秒，旧功能基线4.915秒；最终完整导入三次中位2.374秒，输出hash与既有结果一致。独立内存及未匹配文本限制见原始JSON。
- 最终NSIS构建退出0；release:check（含两轮桌面生命周期）、provenance、artifact verifier均通过，验证failures为空；冻结sidecar新增布局身份HTTP回读通过。
- Build ID：`3.1.0-d9cc9867df6e-20260907T202239967Z`；安装包97299739字节，SHA-256：`11252b54619bbdb2531fe1671ec1fe6a1e2e3ea9eeade97f6360c9a4db32cb1a`。
- 工件与证据链接见 [3.1.0交付记录](../../../releases/3.1.0/README.md)。最终完成依据是上述条款及对应行为证据；未签名/现场等限制依原T11单列，不改变用户要求的代码和安装包范围。
