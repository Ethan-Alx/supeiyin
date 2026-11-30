# 逐项实施卡

> 本卡为原始要求与设计。后续T00–T11内部代码及3.1制品已按 [完成审计](completion-audit.md) 验收；卡内历史“待验证”提示保留其时点，当前状态以审计为准。

下列为目标设计，不是已完成行为。当前工作区已有多个工作包的部分改动，尚不能据此签收整个工作包；范围、剩余项和证据以 execution-status.md 的复核记录为准。每个工作包可拆成数个小变更；每个缺陷先通过现有公开seam建立回归失败，再实现。引用文件为当前候选落点，编码时按符号重新定位，不因旧行号变化机械修改。

通用回退：保留原音频/输入/候选，变更独立可撤回；缓存使用新命名空间而非全局删除；不把数据库schema降级或删除新记录当普通回退。出现超出已批准公开契约、破坏性迁移或无法界定数据影响时，先给出具体差异供审查。

## T00 — 固化基线与可重放验收材料（S）

**目的/依赖：** 所有实施之前。重新记录HEAD、Git状态、运行时和用户改动；核实报告结论对新HEAD仍成立。最初90个保护文件见planning-baseline.json，属于历史编写基线；当前改动数量和保护范围见execution-status.md的最新复核，不能混用计数。

**实施：** 将审查TEMP中的有效最小复现转写成现有测试风格，不能直接合并monkeypatch调查脚本。真实小说/音频不提交仓库；合成缺口、重启、缓存和异常fixture入测试，真实材料通过本地fixture清单加载并校验hash。TEMP脚本丢失时按报告和JSON重建，不自动下载模型或重配音。

**验收：** 原始错误能由公共Pipeline/Service/Manager/Repository或HTTP入口复现；唯一用例数以当前收集为准，不把历史474/69当本轮通过数。记录可用/缺失现场音频，区分代码验收与声学验收。交付基线、授权工作包列表、fixture索引。此包不引入新生产接口。

## T01 — 失败也保存候选、阶段和诊断事实（M）

**对应：** O-01/SUB-02、R2-W03；后续T03/T04/T10依赖。主落点 [service.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/subtitles/service.py)、[worker.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/alignment/worker.py)、[job_manager.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/engine/job_manager.py)。

**设计：** 在候选返回时保存provider、timing身份、runtime、耗时、块/窗口及每次策略结果，早于build。异常携带有界结构化诊断：attempt ID、stage、failure_kind、原文span、时间范围、门禁原因、恢复建议；正文预览有长度上限且导出脱敏。worker上报strategy/attempt序号及阶段进度，避免单一99%掩盖第二轮。每个值区分“未执行/未记录/实际为0”，不把旧runtime伪装为本次执行。

**验收：** Service返回成功候选后注入mapping/layout/publication失败，数据库与API仍保存执行事实，音频状态不变；进程在保存候选后退出可恢复；异常文本和诊断导出不含密钥/完整文稿。候选获得门禁拒绝不被标为最终选中。旧无诊断任务显示未知而不是0秒。

**变更拆分/回退：** 先后端落盘，再API投影，最后T10展示。优先复用现有attempt/quality字段并给诊断结构版本；旧客户端忽略新增可选字段。若必须新增响应必填字段，先更新契约，不藏在错误处理重构中。

## T02 — 恢复保持原稿、修复范围和取消语义（M）

**对应：** R2-REC-01/02、O-04/O-05。依赖T00；诊断接T01。主落点 [job_manager.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/engine/job_manager.py)、[recovery.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/subtitles/recovery.py)、[source_document.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/text/source_document.py)。

**设计：** 区分初次准备未完成与已准备任务接续；后者验证并复用固化SourceDocument、input hash及chunk身份，不再读取外部新稿覆写快照。文件发布和准备完成记录之间的崩溃窗口采用可重入检查；损坏快照明确报错，不能静默换稿。一个内部转换从已持久化plan生成force_local/relayout_only/low_confidence_only/clear_cache/repair_windows等实际参数，首次和重启共用。

清理缓存记录“未执行/已执行”，接续不再次删除刚生成的checkpoint。取消/中断是未完成尝试，不作为同计划确定性失败；真正同输入/同算法/同失败计划仍防止无变化循环。等待队列计数在取消所有路径成对释放，独立于semaphore容量。

**验收：** 外部稿修改/删除、准备后退出、清理后退出、对齐中/发布前退出，原稿与chunk一致；仅排版重启后模型调用0，TTS0；已清理阶段不重复清理；取消后同计划可继续，已完成块不重跑；等待者取消后下一唯一任务queue_position正确。旧plan字段缺失时使用版本化兼容默认并记录来源，不能猜出历史用户意图。

**回退：** 不迁移/改写真实旧稿；新准备阶段字段可选，旧任务首次读取只生成必要内部索引。输入变更应另建任务或显式更换输入，不能作为本包暗含功能。

## T03 — 保留成功策略候选，检查点先于模型加载（M）

**对应：** R2-W01/W02、RT-01。依赖T01，复用身份最终由T05补齐。主落点 [worker.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/alignment/worker.py)、[runner.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/alignment/runner.py)、[runtime.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/alignment/runtime.py)。

**设计：** 每个策略有独立结果/异常记录；第二策略普通失败时保留首轮候选，仍经Broker和最终门禁，不直接宣布成功。取消/进程退出立即传播；资源错误是否允许使用已有候选按类别明确，禁止catch-all吞掉失败。全checkpoint合格时直接汇总，第一次确需推理再探测/加载模型；部分命中只计算缺失范围。runtime模型准备目录与worker显式加载目录一致，识别既有有效缓存但不全盘移动/清除用户文件。

**验收：** 首轮0.97候选+次轮异常可继续门禁；不合格首轮仍拒绝；取消不伪成功。全命中loader/align均0，部分命中loader1、align仅缺项，forced retry仍执行；模型缺失但全checkpoint有效可汇总。检查点签名、字段、源跨度损坏必须拒用。干净/旧缓存/离线目录实验验证实际加载路径，旧音频hash不变。

**回退：** 保留原候选文件及算法身份，不用新模型结果覆盖唯一旧证据。未推理的本次runtime标记复用，不展示虚构GPU耗时。模型加载与共享runtime准备所有权不要在本包同时大改，生命周期见T09。

## T04 — 修复时间缺口的可行性判断与局部恢复（L）

**当前接续提示（2026-09-08）：** scoped_repair.py及Service/Manager已有有限扩展、预算和持久化实现。后续已复现并修复窗口原稿读取、重叠起点、旧诊断合并、预算身份、权重修复接续和运行事实丢失；实际FFmpeg裁剪取消/超时与连续取消也已补回归。见evidence/implementation-scoped-repair-checkpoint.json及implementation-log.md。写盘故障/长文资源与最终资格仍需核验，现场声学效果仍待材料。本卡设计条目不能解释为全部未开始，也不能以定向通过替代完整退出条件。

接续细化见[next-steps-20260908.md的4.1节](next-steps-20260908.md)：固化计划、有限扩展、累计重算预算、逐窗口保存和全量门禁；已有缺口拒绝不等于该闭环已完成。

**对应：** SUB-01、H-05、R2-O02；覆盖A–E调查。依赖T01–T03。主落点 [pipeline.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/subtitles/pipeline.py)、[recovery.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/subtitles/recovery.py)、[runner.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/alignment/runner.py)。

**设计顺序：**

1. 映射输出保留每段未匹配原文span、左右锚点身份及可用时长。零/负空间不再分配虚假的1ms；返回结构化时间缺口，和可用时间充分的单纯布局问题区分。
2. 只有可行的显示问题才通过局部合并/拆分/重平衡解决；不任意移动可信锚点，不用超长cue绕过flash，不降低门禁。
3. 沿现有scoped repair构造带有限上下文的真实音频窗口和精确原文范围，合并/去重重叠窗口，记录重算预算。上下文由可信锚点或已验证粗时间限定，不能按文字长度等比切音频。
4. 窗口失败可有限扩展并记录原因；没有可靠边界或连续相同失败时停止，不无限全文重试。成功候选合并时保留未受影响时间，重新做全原文覆盖、边界连续性和最终发布门禁。

**机制验收：** B原文70359..70424、E102061..102193短cue范围及其更大缺口可定位；零/负间隙不再“成功插值”。正间隙、共享锚点、重复句、首尾缺口、跨块/重叠窗口、五语言回归。好窗口重算0，音频/TTS/合成账本增量0；取消可恢复；同计划失败有界。

**现场验收分开：** A/D原timing仍应拒绝约0.4515、C约0.6585；不可靠layout把覆盖不足变通过。缺原音频时记录“机制完成，现场声学验证待补”。B/E只有真实音频确认缺字内容存在、局部重对齐和SRT发布均通过后，才能称恢复成功。H-05只补未过滤输出数量/有效时长/过滤原因，不预设模型或稿音哪方错。

**回退：** 坏局部结果不可覆盖好基线；时间证据不足时保留已完成音频与诊断。新缺口结构先作为现有错误/quality中的可选信息，不另造测试专用公共seam。

## T05 — 时间缓存、排版缓存与输入清单各自有身份（M）

**对应：** R2-REC-04/H-03、R2-M01；支撑T06/T07。依赖T02/T03。

**设计：** 时间缓存key包含音频内容hash、对齐文本/原文映射身份、语言、模型revision、worker算法身份及scope/窗口坐标。布局key另含候选hash、原文hash、显示档位和布局算法版本。仅布局修改不强制重新推理；worker/模型语义变化不复用旧timing。设备名、时间戳等非语义探测值不作为随意清缓存理由。algorithm/schema身份集中定义，由生产代码、checkpoint、诊断共用，不到处手填版本字符串。

输入清单保存source/audio/timing身份、媒体时长、准备阶段和来源类别。未知旧cache保留为legacy，不静默认证成新版结果；能验证且语义兼容才迁移复用，否则说明失效原因。外部来源只有导入后hash，不伪称历史产出关联已证明。

**验收：** 同输入/同算法命中；仅布局变继续复用时间；worker/model变不误命中；窗口/源文变正确失效；坏JSON、过期schema、写一半文件安全拒用；clear_cache限定当前恢复scope且取消/重启不误删完成块。两进程写入不会发布半个候选。旧版回退不得读取不理解的新schema。

**回退：** 新命名空间与旧cache并存；不自动全局清理；保留映射清单。工作量M，主落点runner/worker/recovery与现有持久化元数据；不为了缓存身份引入新数据库服务。

## T06 — 有证据的性能优化，分三次实现（M）

**对应：** PERF-LAYOUT-01、SUB-03、R2-REC-03/H-02、H-04。依赖T01；cache复用依赖T05。主落点 [pipeline.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/subtitles/pipeline.py)、[display_width.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/subtitles/display_width.py)、[canonical.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/subtitles/canonical.py)、worker/recovery/API。

**T06a布局：** 候选规范化文本和宽度一次计算、内部评分复用；语言root/合法边界等静态属性按build预计算。仅非中日韩且isascii的安全文本走快路径，其余保留字簇规则。优先传递局部计算值，必要缓存限build生命周期和空间；不把审查lru monkeypatch直接投产。

**T06b评分/诊断：** 相同规范文本快速返回精确分数；长不匹配文本采用有界且保守的分段评分候选，先比较当前置信度、最长缺口与策略排序。无法保证语义时保留为实验，不拿更宽松分数换速度。失败diff只存有界span/计数/摘要，不保存整份规范文稿或再次触发无界匹配。

**T06c响应：** 将纯hash/计划预计算放有界工作线程，回owner loop做状态重查、持久化和create_task；不把整个rebuild方法搬线程。准备/preview/执行共享经校验的身份，文件在读取期间变化时重试/拒用；仅mtime/路径不构成内容一致证明。处理排队上限及取消等待，避免用更多线程掩盖阻塞。

**验收：** 相同功能基线下逐字段差分；成功长文建构至少3次，建议中位耗时较功能基线降低≥40%，峰值内存不出现与候选组合总量同比的无界增长。性能阈值属于待批准目标，失败就披露/调整方案，不能放宽质量换取。100k完全相同评分建议≤2秒；差异输入保守正确优先。50ms/read故障注入中健康检查/取消仍前进，事件循环额外阻塞不再随总读取时间增长。

B/E原坏候选在T04可能提前拒绝，不能把提前失败算布局提速；它们仅保留热点参照，正式验收用同一正确性版本的成功长文与已有LayoutSolver seam。三次快照约73%缩短是审查实验，不是所有任务承诺。回退按a/b/c独立撤回，均不得改变时间证据和质量门槛。

## T07 — 外部Batch结果包导入与仅排版入口（L，需D1）

**依据：** 最新boundary-json样本；依赖T01/T02/T05/T06。落点 [app.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/api/app.py)、[SubtitleOnlyPage.tsx](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/src/features/subtitles/SubtitleOnlyPage.tsx)、[batch_job.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/engine/batch_job.py) 中可复用的安全解析、SourceDocument/Service。

**拟批准的公开契约：** 新增只读 `POST /subtitle-imports/preview`（请求本地bundle_path及可选用户原文路径/文本；不建job、不下载、不推理），返回受支持输入列表、文件配对、单位/时长/原文来源、可复用候选及问题。扩展现有 `POST /subtitle-jobs` 为可选 `timing_bundle_path`、`bundle_entry_id`，原有audio_path+原文调用保持兼容；未带这些字段不改变原流程。创建时重新校验预检所见hash，不能信任陈旧preview。最终DTO/错误码在第一个变更中固定并补兼容测试；不新增通用“运行第三方代码”接口。

第一版支持已知Azure Batch目录/ZIP，多个输入先预览选择一项，不默认全部创建；一次批量创建及通用任意JSON格式导入暂缓。ZIP限制成员路径、压缩/解压体积、文件数、重复名、链接/重解析点；本地目录亦限制实际解析路径，不读取summary中外部URL。只读取audio、word、sentence、summary所需字段；debug保留为可选诊断，不用于正确性或账本推断。

**原文与身份：** 优先用户固化原文；summary只代表提交给合成的文本。对本例简单speak/voice可复用既有SSML能力提取并标注来源；含sub/phoneme/break/audio等复杂结构时使用可逆解析和现有SourceDocument规则，无法还原原文则要求明确原文，不粗暴itertext。句/词边界不能替代原文。MP3/文件名/时长/文本一致性只提供关联证据，没有原始音频hash时明确“用户提供配对”，不能伪造密码学证明。

**处理：** 已知Batch AudioOffset/Duration按毫秒，不猜单位；记录零时长标点并保留原文映射，不伪造词时间。词级候选优先经Broker，句级用于粗范围/诊断；只有句级不冒充精确词级，允许预览句级方案及明确质量提示，不能默默平均分配。时长尾部容差按已验证容器/帧精度定界并覆盖本例8ms误差，不用大百分比吞掉错配。

**验收：** 本例完整导入→建任务→候选→布局→SRT回读→下载，模型0/TTS0、无合成账本增量、原文覆盖1；显示候选来自导入。本例允许继续减少阅读提示，但不得承诺必须恰好1455块，界面档位变化可合理改变切分。测试多输入错配、同名文件、缺word、句级过长、空/坏JSON、零时长、单位错误、损坏/替换音频、复杂SSML、路径越界、压缩炸弹、preview后文件变化和相同client_request_id重试幂等。用户未确认素材时不自动上传或云端补齐。

**回退：** 功能入口可撤回而保留已建任务固化资料；旧API不受影响。创建成功前不修改外部目录；导入临时区清理限定本任务，不能删除用户文件。原文/音频任务快照的存储策略沿T02，不默认复制所有大音频或永久占用双份磁盘。

## T08 — REST/Batch尝试历史与用量幂等（M）

接续细化见[next-steps-20260908.md的4.2节](next-steps-20260908.md)：先验证音频再完成凭据、跳过已验证子块、崩溃后幂等补账及保留合并前唯一产物。现有attempt ID实现不是完成子块复用的替代。

**对应：** O-02/O-03。依赖T00/T01，可独立于导入开发。主落点 [rest_job.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/engine/rest_job.py)、[batch_job.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/engine/batch_job.py)、[repository.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/persistence/repository.py)。

**设计：** 区分逻辑chunk、恢复周期、物理请求与远端operation，持久attempt ID跨手工恢复唯一；远端Batch adopt在GET确认后幂等记录本地事件，不再次PUT。创建响应模糊时仍先协调远端状态，账本补记不能触发合成。未知历史不伪造精确费用/成功次数，区分本地估算与provider事实。

**验收：** 两个手工周期中的失败物理请求分别保存；重复启动/adopt只补一次；Batch远端成功但本地保存前退出先GET确认并接管；REST已验证完成凭据落盘后恢复不重发，远端结果不明单列；部分完成保留原source span、完成chunk不重跑；取消/重试/usage/artifact状态四项联测。实际Azure费用不由mock账本推断。

**迁移/回退：** 如唯一键或事件schema需要改变，先提供碰撞实例、DDL、旧记录兼容及备份恢复说明；新历史可追加，旧事件不得直接覆盖/删除。D3适用。

## T09 — 运行时取消、下载进程和媒体完整性（M–L）

**对应：** RT-02/03/04/05/06。模型目录RT-01由T03承担。主落点 [runtime.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/alignment/runtime.py)、[process.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/alignment/process.py)、[downloader.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/media/downloader.py)、[audio.py](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/media/audio.py)、[sidecar_lifecycle.rs](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/src-tauri/src/sidecar_lifecycle.rs)。

**分拆实施：** a) WAV真实帧/声明长度/截断完整性，前缀按需读，必要全量检查流式进行；b) 外部下载子进程取消/超时终止并wait回收，保留原错误和可恢复部分文件；c) runtime准备具有唯一所有者、共享等待者、取消/截止/最后等待者退出规则，任务取消不任意破坏他人正在用的runtime；d) RT-06先用Windows挂起pipe注入证实资源不收敛，再做I/O取消/句柄所有权修复，未复现标为风险而不强行改Rust。

**当前接续状态：** 上段为最初设计。a已有64/256MiB验证/合并及截断拒绝的14次内存测量。d已补实际Windows测试与实现：`src-tauri/src/named_pipe.rs`使用同一截止时间约束连接、读写，超时请求取消并等待I/O完成后释放缓冲区/句柄；`named_pipe_tests.rs`覆盖12次响应超时、阻塞写、连接等待、分片Unicode和异常帧。Rust全体23项通过记录见[evidence/rust-pipe-current.log](evidence/rust-pipe-current.log)。后续整合真实桌面/冻结sidecar及父进程退出后的后代清理，不重复做“是否存在”的初始调查，也不以隔离管道测试代替安装验收。

**验收：** 44字节伪60秒WAV拒绝；正常WAV/MP3及大文件验证兼容；64MiB→256MiB的Python新增内存不再线性整文件增长，同时测RSS。取消下载后进程/句柄/文件锁收敛；准备安装/网络挂起有可解释deadline；多任务共享准备下取消一个不影响其他使用者。Windows pipe反复超时后线程/句柄回到稳定基线。具体取消目标建议单任务拥有进程≤5秒收敛；共享任务只要求取消者及时脱离，所有权和后台状态必须可见。

**回退：** 不删完整模型缓存，不残留被标为ready的半安装；迁移/安装原子性保持。副作用测试用隔离runtime根目录/假服务，真实安装矩阵在T11。

## T10 — revision、结果状态与渐进界面（M）

**对应：** R2-REC-H01/H-01、R2-W03、UI-01/02。依赖T01/T02/T05，导入展示依赖T07。主落点Repository、[App.tsx](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/src/App.tsx)、[TasksPage.tsx](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/src/features/tasks/TasksPage.tsx)、[DiagnosticsPage.tsx](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/src/features/diagnostics/DiagnosticsPage.tsx)。

**基线及当前进度：** 审查基线App合并没有revision比较；当前工作区已有比较、列表/详情延迟响应回归及恢复/元数据revision改动。最新复核还确认同版完整度、显式清空、任务证据jobId/revision隔离、两个证据端点独立失败处理和未知指标展示已实现，既有ui-facts回归记录见review-guide.md，不能再从零开发。接续补1080列表裁切、实际视口内阶段事实与键盘操作、重连及其余写入路径；重复startup保持幂等，不因全表扫描将所有任务revision无谓增加。CAS旧对象拒绝与真实UI乱序响应分开测试。新缺口先证明现象再修改，不重复实现已有比较。

**设计：** 更新revision优先，同revision按字段完整度保留详情；区分字段未提供和显式清空，不能保留陈旧成功状态。后端规则与前端投影一致，避免仅UI掩盖旧写入。任务卡独立呈现音频/字幕状态，区分“复用时间、快速/加强对齐、局部修复、排版、发布”；显示本次尝试和下一可执行动作，不展示空0秒/GPU作为已执行事实。

渐进调整现有页面：导入预览、问题span/时间范围、仅排版/局部修复入口、诊断下载；不新增复杂字幕时间轴编辑器。窄窗关键操作不依赖难发现的水平滚动；异常状态组合UI-01先防御性测试，不宣传正常路径缺陷。

**验收：** 旧详情晚到、同revision摘要缺字段、较新记录显式空值、选择任务切换、startup重连均不倒退；诊断数字可追溯。1366×768、1200×800、1080×720的鼠标/键盘路径与截图；音频始终可下载，用户不会被误引导重新配音。没有证据支撑大改版时停止在这一范围。

## T11 — 集成、内部候选与发布资格（M，外部依赖单列）

**依赖：** 选定范围内所有工作包验收通过；未包含项明确列出。详细矩阵和命令见acceptance.md。

**交付：** 每项问题→改动→回归→结果→限制可追溯；旧任务读取、升级恢复、缓存失效、取消/幂等/音频独立状态集成验证。A–E现场声学验证单列；仅M1代码机制通过的内部版不得宣称已治愈全部案例。版本由发布元数据单一来源更新，构建身份绑定每份诊断。

内部验证与stable发布遵守现有runbook，不能用单元测试代替干净Windows安装/冻结制品/真实硬件/签名/资格矩阵。已有目标授权构建3.1.0安装包，T11必须交付实际制品、版本及SHA-256，不能只交diff代替打包。构建与验证不自动授权替换用户现有安装、收费canary、推送或外部发布；缺签名/硬件/现场资格时准确标注内部候选和缺项，不伪称stable。

## T12 — 可选新后端影子实验（L，默认暂缓）

**依据：** R2-M01与projects-review。先评估已有stable-ts底层适配或CT2原生align的改动成本，WhisperX CTC作为必要时的第二候选；不把faster-whisper.transcribe识别文本替换原文。先可信短窗口和给定原文，后长文调度。

同模型/设备/文本窗口下分别控制batch、dtype、线程与编码复用，报告时间边界误差、漏字、原文覆盖、P50/P95、RAM/VRAM、冷/热启动、离线和取消恢复。五语种+德语、重复句/数字/混语和真实长音频；模型/词典许可及Windows干净安装确认。只有性能与质量/维护收益同时有证据，才提出独立迁移ADR和生产工作包；研究HEAD不直接投产。
