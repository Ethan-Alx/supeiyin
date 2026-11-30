# 3.1.0 全量实施记录

## 2026-09-08：最终审计补漏、布局身份与最终内部交付

本轮先按逐条审计复核，再补真实缺口；没有按旧待办重复实现。详见completion-audit.md。

- H-05/T01：worker记录过滤原因、有效时间跨度/时长、非有限值及毫秒舍入计数；不把有效锚点时长称作媒体/发声时长。增强失败回归已扩展，23项策略集合通过。
- T02/T04：Service首次ENOSPC红→绿；临时/持续检查点错误不永久拒绝窗口，未执行预留不计声学预算。Manager公开入口进一步复现错误分类和范围丢失；保留原计划/清理执行身份，storage_unavailable使用interrupted恢复语义和中文提示。取消/磁盘×clear_cache四组合通过，已完成窗口不重算，音频/用量不变。
- T05：审计发现独立布局身份缺失，Pipeline测试AttributeError红→绿；Service质量报告KeyError红→绿。layout_identity使用逐锚点hash，绑定原稿、候选、时长、显示/语言档位、管线/solver及映射限制；档位改变但时间身份保持、模型0。旧构造文档默认无身份，不伪造legacy事实。
- 后端最终790通过、2项冻结条件跳过；实际最终冻结sidecar/guardian两项均通过，新增HTTP布局身份和SRT回读。静态检查通过。此前789及265集合是不同实施时点，不相加。
- 最终布局中位1.272秒（旧基线4.915秒）；完整导入2.374秒，SRT hash不变。100k相等约27–29ms；重复不匹配超过3秒进程期限并回收子进程，依T06b实验条款明确保留性能限制。
- 最终Build ID `3.1.0-d9cc9867df6e-20260907T202239967Z`，安装包SHA-256 `11252b54619bbdb2531fe1671ec1fe6a1e2e3ea9eeade97f6360c9a4db32cb1a`。前端→sidecar→Tauri/NSIS顺序重建；release:check、SBOM、provenance、artifact verifier、两个冻结入口及两轮桌面生命周期通过。85份受保护文件构建后未变，rescue原hash不变。
- T00–T11内部交付完成；原五例实际声学恢复、原生交互/硬件矩阵与签名stable资格仍按原方案单列，T12暂缓。未替换用户安装、上传素材、收费调用或提交发布。历史记录保持其时点，当前状态以execution-status.md及completion-audit.md为准。


## 2026-09-08：状态展示、发布写盘边界与实际3.1.0制品

本轮从当前工作树继续实施，未提交、安装替换或外部发布；旧方案复核属于文档任务，本轮恢复全量代码与打包目标。

- T01/T10：App以jobId/revision隔离所选任务证据，两个端点独立读取；同版摘要保留完整详情，显式null清空。API未记录质量指标不填0；阶段与本次是否执行模型使用明确事实。此前后端257、前端70、E2E26项记录已复核。
- T10：公开浏览器回归先复现空localStorage导致默认60%变42%，修复后再复现最小面板的操作按钮完全在视口外。SplitPane正确处理缺失/无效值；按容器宽度排列搜索、筛选与表格，三尺寸最小列表均保留主要操作。阶段事实滚入视口截图；六张列表/详情截图已人工查看。最新前端70、E2E26项通过，见evidence/frontend-3.1.0.log及e2e-3.1.0.log；上一套ui-final-*是版本更新前证据。
- T01/T04：Publisher成功发布SRT后，内部质量报告ENOSPC原会抛出并否定成功；现质量报告原子写入，存储错误进入返回quality的诊断警告，已提交的SRT/ledger保持成功，旧报告不截断。失败报告ENOSPC原会覆盖原文回读错误；现保留原始SubtitlePublicationError并附加报告写入错误。两项均红→绿；Publisher及ArtifactPublisher14项通过。
- T11：version.json同步到3.1.0及包/锁/手册；字幕管线身份3.5.0，重放测试验证运行管线身份而非写死旧值。核心673项是上述报告修复之前的集合；最终后端785通过、2个冻结入口按环境变量跳过，见evidence/integration-3.1.0.xml。后续指定实际制品重跑两个冻结入口均通过，且扩展冻结sidecar测试为结果包导入、HTTP查询及SRT回读，未启动模型/收费服务。
- 首次安装包已真实构建，依赖检查发现Browserslist4.28.2两个高危公告；定向更新4.28.9及其五个传递数据依赖，未改应用依赖与字幕模型。npm/Python/Rust审计通过，Rust只沿用已有审查例外。更新后重新构建前端并重新打包，不使用旧锁对应制品。
- 最终NSIS构建成功，安装包97292139字节，SHA-256为06a415ccc03e213c7cfe59826b7319ff2142c670c4c5719e348e7654fb4d48ee。代码/制品身份见docs/releases/3.1.0/build-checkpoint.json。首份构建两轮桌面生命周期通过，最终构建的同项检查由release:check执行；最终冻结测试见docs/releases/3.1.0/frozen-tests.xml。
- T06/T07：新增可重复的隔离完整导入基准evidence/bundle-final-benchmark.py。先前与前端E2E竞争的四次记录保留为bundle-3.1.0-with-frontend-contention.json，不作为最终速度。无其他构建/测试竞争时三次2.413861/2.359685/2.539428秒，中位2.413861秒；均1455块、原文覆盖1、hard0、模型/TTS/usage0、SRT哈希与既有证据相同。独立tracemalloc样本Python峰值33850171字节；无插桩三次进程峰值工作集约108.5–109.9MiB，插桩样本约126.0MiB。四次输入hash未变，临时目录已清理；不将插桩耗时计入速度。仍为review，未试听/无P95/无声学吞吐承诺。

本轮收尾：release:check整体退出0，含版本一致性、三生态依赖、SBOM、制品验证及最终两轮桌面生命周期；provenance已生成，artifact-verification.json无failures。最终两项冻结测试通过，82份非文档差异文件在构建检查点后hash未变，两份rescue原hash未变，git diff --check通过。后续依据acceptance.md对T00–T11逐条做完成审计，缺项补测/补实现，不能因为安装包存在就把整体目标标为完成。T12仍暂缓；真实现场音频、硬件、签名及付费canary限制保持。

目标：T00–T11 全量完成并构建、验证 3.1.0 安装包。T12 默认暂缓。当前整体未完成，禁止将局部测试记录用作发布签收。

## 2026-09-07：恢复、检查点与候选保留

- T02：真实 Repository + JobManager.start/wait 复现外部稿修改会换 hash、删除会恢复失败；修改为复用原子发布的输入快照，检查源文/chunk/音频身份，并将本地字幕来源固定到快照。两种重启回归由失败转通过。
- T02：队列取消及回调异常都会遗留等待计数，两个失败用例转通过。取消/中断/运行中等未完成计划可再次接续；缺少 outcome 的历史记录仍按未知保守处理。
- T02：每次新恢复写入独立 execution ID，runner 为每个执行/缓存范围记录清理完成；同执行重启保留新检查点，新的执行仍按请求清理。删除前核对解析后的绝对目录，删除失败不写完成标记。
- T03：检查点字段、有限置信度、词时间单调性、词数和原文范围验证；缺 start、NaN confidence、错 source span、非对象根结构四个复现由失败转通过。修正增强异常的阶段上报为 strategy_failed。
- T01：发布失败携带本次 alignment runtime、策略明细与时间信任结果；保存候选早于排版与门禁，候选按源文/媒体 hash、语言和时长匹配。重建 Service 后，原布局/发布失败任务可在模型调用为零时重排版并完整发布。

本组运行记录（隔离 pytest 临时库/音频和假模型，无 Azure 调用）：

| 运行 | 结果 |
|---|---|
| recovery + concurrency + job_manager（当时版本） | 55 passed / 18.27s |
| 全 alignment（新增检查点验证后） | 75 passed / 2.12s |
| 全 test_service（候选保存与重排版后） | 21 passed / 0.87s |
| runner 同恢复只清理一次 | 1 passed / 16 deselected |

这些数字是对应时点的结果；后续跨模块修改后需重跑适用集合。T01 尚需候选身份版本与异常/诊断容量约束，T02 尚需准备过程崩溃及篡改扩展验证，T03 尚需安装环境目录验证；T04–T11 均未完成。候选缓存读取会重新经过 Broker 和最终门禁，不能因已有 JSON 就直接发布。

两份既有 rescue 文件保持独立，不自动并入本次产品变更。旧审查报告和素材不改写。新候选 JSON 只写本任务内部目录，未向外部上传。

## 2026-09-07：继续实施 T08、缓存校验、响应性与导入预检

- T08：修正当前scheduler未完成改动的持久化参数和重复成功记录。REST每次实际尝试使用独立ID，跨恢复周期不会覆盖；分块补救也保存精确原文范围、独立尝试及已收到字节的“可能计费”事件。两个补救周期的旧实现仅留下3条记录，新实现保留4条。
- T08：Batch确认提交、丢响应后接管、重启继续轮询共用按远端ID幂等补记的用量路径。真实Repository回归由接管后0条事件转为1条，重复恢复仍为1条，PUT仍仅一次。
- T05/T03：worker检查点加入schema、内容校验和及音频内容hash；同大小/mtime换音频、修改timing、未知schema均拒用。worker最终输出和检查点改为唯一临时文件、fsync、原子替换。runner完整结果缓存命中先于runtime.prepare；不再从未校验身份的旧output偷取局部修复基线。
- T06b：coverage diff先跳过共同前后缀；精确匹配限制工作量，超限返回明确未精确计数的范围；文本预览、操作条数和上下文有上限，不改变发布质量判定。100k完全不同文本的旧诊断约401KB，新诊断小于12KB。长共同前后缀仍准确定位60000处的单字符替换。
- T06c：增加恢复/预览的异步协调入口，保留原HTTP格式；校验和计划计算进入独立的2线程、有容量限制的执行器，回主事件循环核对revision后接受任务。300ms读延迟旧实现造成约328ms停顿，新的HTTP回归通过；准备期间修改job或audio返回409，未创建恢复计划。命名管道临时循环的恢复请求交给manager主循环，避免请求返回即取消任务。
- T06/T09交叉：实际复现取消等待者会提前释放executor容量，导致后台任务仍运行时超额提交；容量改为实际future完成后释放，回归通过。
- T02补漏：真实首次导入API会把外部稿路径填入快照字段，旧改动误将TXT视为已固化文件，DOCX则UnicodeDecodeError。现首次统一经文档读取器发布job内部input.txt；有旧hash的旧路径只在hash一致时迁移。TXT/DOCX两条HTTP回归通过，原文件不变。
- T07第一步：新增只读POST /subtitle-imports/preview，支持已知目录及含单一summary的ZIP；读取词/句时间、原稿来源、媒体hash与时长，使用明确毫秒单位，零时长标点单独统计。创建、持久化完整导入任务和前端入口尚未完成。路径越界、大小写重名、时间单位错误、缺音频返回422，均不建job。

| 检查时点 | 实际结果/证据 |
|---|---|
| scheduler + Batch | 26 passed / 17.93s |
| 两周期REST补救 | 2 passed / 39.27s |
| engine + persistence | 141 passed / 79.99s；evidence/orchestration-current.xml（后续又有executor改动） |
| worker检查点/策略 | 19 passed / 0.48s |
| canonical + publisher | 11 passed / 0.26s |
| runner缓存/运行时 | 17 passed / 1.01s；其后新增无身份基线拒用回归 |
| subtitles/text/alignment/engine/persistence/api/media集成 | 510 passed / 118.29s；evidence/integration-current.xml（先于首次导入快照补漏及T07新接口） |
| 首次导入快照补漏后Manager + API响应性 | 40 passed / 21.58s |
| 临时循环异步恢复 | 1 passed / 0.50s |
| T07预检含无效包 | 6 passed / 1.23s |

真实results目录仅做本地只读预检，单次0.207秒（含媒体完整性检查和hash）：46712源字符、9257条非零词时间、926句，音频测得2922216ms。原word文件9340条，计数差来自零时长标点，后续DTO应同时呈现原始/可用计数；不能将预检耗时当生成SRT耗时。

整体T00–T11仍未完成。特别保留：模型权重语义身份、候选存储并发索引和容量、完整局部恢复预算与扩展、T07创建/重启/完整发布/页面、共享runtime生命周期、T10状态/界面、T11实际3.1.0安装包。当前还没有构建3.1.0制品。

## 2026-09-07：导入闭环、并发候选、时间精度及状态版本

本节更新前述时点的剩余项，不把整包标为完成。

- T07：目录/ZIP创建接入真实JobManager、候选存储、Service及Publisher；任务内部保存导入身份和时间记录。相同client_request_id重复提交只创建一项，配音/模型/用量事件均为0。首次准备之后模拟退出，删除原ZIP仍可从内部快照恢复；篡改时间记录被拒绝，音频不受影响。
- T07/T02：Windows粘贴原稿的CRLF在首次落盘时被误判身份变化，两条目录/ZIP失败回归修复；预检、创建、快照共用换行规范。目录新增与ZIP一致的2048成员、单项1GiB、总4GiB上限及链接检查。过期预检、原文/音频/时间文件改变和错误条目均在接受任务前拒绝。
- T07/UI：增加输入方式、目录/ZIP选择、预检、原稿来源/候选预览和单项创建。结果包路径框原来仅30像素宽，三尺寸测试先失败后通过；输入变化立即使旧预检失效。只读预检加入命名管道回退白名单；没有把超时非幂等创建列为可重发。
- T10：真实Repository复现启动恢复改变状态但revision不变、旧对象仍可CAS写入；恢复和停止仅对实际变化的任务推进revision，重复恢复不改时间戳，制品/用户意图投影同步。普通元数据save也推进任务revision，避免同修订下替换阶段/诊断。
- T10/UI：真实React+延迟HTTP复现旧详情和旧列表覆盖新版任务；合并先比较revision，再处理同版详情完整度和显式空值。列表应用改为对收到响应时的最新React状态合并，避免请求发出时的闭包覆盖已到达详情。
- T03：worker与ResourceManager使用相同模型目录优先级；受管模型缺失且用户Whisper缓存存在时使用已有缓存根目录，受管模型存在时优先受管目录。测试使用隔离假模型文件，未下载模型，未声称真实权重/离线机器验收完成。
- T05：16线程并发保存旧实现只留下1条索引；加线程及自动随进程退出释放的文件锁，读改写/原子发布在锁内。16线程、4进程12次保存均保留全部候选。每任务保留最多32项/128MiB，单候选32MiB；淘汰索引同时清理对应有效命名文件，用户其他文件不动。崩溃遗留未索引文件清理和模型权重身份仍待补。
- T01/T06：约十万字符发布失败报告原637426字节，现小于32KiB；每份原文保留长度/hash和256字符预览，时间/字幕范围最多20项，不再把完整cue列表复制到任务诊断。完整原文和失败SRT仍在独立产物中，精确单字符差异定位保留。
- T04：新增1ms正缺口/多缺词回归，旧代码将零时长插值强行补为1ms；现检查毫秒分辨率可行性并报告修复范围。整个缺口使用原有时间锚点，插值结果不再作为下一个词的可信锚点。足够时间的正缺口仍可插值，两侧可信时间保留；有限局部恢复预算和扩展闭环仍待做。

| 检查时点 | 结果与限定 |
|---|---|
| API导入（新增重启前） | 17 passed / 3.72s |
| ZIP删除/时间记录损坏后重启 | 2 passed / 1.74s |
| Repository版本/恢复/元数据 | 35 passed / 2.34s |
| 状态/导入/三尺寸浏览器 | 14 passed / 9.5s |
| 全浏览器E2E | 19 passed / 17.5s；真实React，接口为隔离mock，不代替真实Tauri验收 |
| frontend集合（新增pipe预检前） | 69 passed；新增transport集合5 passed |
| 候选并发/容量、Service、策略 | 47 passed / 2.02s；其后补跨进程覆盖 |
| 发布/差异/候选跨进程 | 15 passed / 1.55s |
| 跨模块最终集合（正缺口新改动前） | 542 passed / 127.09s；evidence/integration-current.xml |
| 正缺口与原锚点改动后字幕/文本集合 | 171 passed / 6.38s |
| npm run build | 通过；仍为3.0.1开发元数据；有既存动态/静态重复import提示 |

真实results只读、隔离数据库和输出下完整创建至发布回读连续三次：2.424855、2.428287、2.452409秒，中位2.428287秒；均1455块、覆盖1.0、硬问题0、review阅读提示、模型/TTS/用量0。evidence/bundle-e2e-repeated.json保存三个结果。与旧完整生成SRT相比文本变化0、13块有时间边界变化、最大1ms，源于原锚点插值舍入修正；evidence/bundle-interpolation-diff.json记录差分。此为温热文件缓存下三次本机测量，不代表P95、声学精度或所有输入。

截图：output/playwright/bundle-1366x768.png、bundle-1200x800.png、bundle-1080x720.png。内置浏览器已打开本地预览，最终界面由项目Playwright流程检查；未操作用户已安装客户端或真实任务数据库。

接续重点：模型权重语义身份与缓存崩溃清理；T04局部恢复预算/有限扩展；T09共享runtime所有权、取消/截止、无进度回调worker取消及Windows pipe实证；T08部分恢复结果复用；T10同版完整度/显式清空更多交互和阶段事实展示；T11实际3.1.0版本、安装包与制品验证。完整范围保持，3.1.0尚未构建。

### 同轮继续：T09对齐子进程取消及输出容量

- 通过公开LocalAlignmentRunner.align_job运行真实Python子进程：不带progress_callback时，原取消会等待3秒工作自行结束；现同样走可终止的Popen管理路径，在1.5秒测试限额内返回，子进程不会写入完成标记。
- 准备期间取消的回归证实旧流程准备完成后仍启动worker；现准备之后及启动之前复查取消信号，worker启动次数为0。共享准备本身的所有权、截止和即时退出尚未解决，不能将此局部修复称为共享runtime完成。
- 原2MiB单行stdout被完整塞入AlignmentResult.message；stdout/stderr现在只保留末尾16段、每段2048字符，读取单行最多64KiB，进度队列上限128项。取消时读线程脱离满队列，Windows taskkill调用增加2秒截止及失败后的直接回收路径。
- 现有假进程测试从run适配为Popen边界替身，真实子进程取消测试独立验证实际执行行为。完整alignment+Service集合107 passed / 3.74s；相关ruff检查通过。前端最终集合70 passed。未生成或替换安装包。


## 2026-09-08：共享运行时、权重身份和候选崩溃恢复

本轮按存续的T00–T11全量实施及3.1.0打包目标继续修改代码；没有把上一轮方案交付当作目标完成。未使用真实Azure、下载模型、修改真实任务库或替换已安装客户端。

### T09共享准备与退出

- 真实prepare公共入口复现两个同时调用进入两次资源准备；现在按规范化runtime根目录共享一个owner。每个等待者独立取消/截止，先进入者的较短等待期限不截断其他等待者；最后一个退出时发出后台停止信号。最多8个独立根目录同时准备，owner总截止30分钟；调用者可缩短自己的等待期限。
- prepare.lock覆盖探测、资源下载和安装；进程内有界锁与OS文件锁配合，两个真实Python进程只执行一次准备。安装锁仍独立，锁打开失败也释放线程锁，取消后下一次准备可重试。RLock条带允许同一owner嵌套准备/安装时哈希碰撞而不死锁。
- 安装子进程改为持续检查取消/截止并回收的执行路径。stdout/stderr分别只保留64KiB，读块8192字符、队列64项，安装错误仅保存8条2048字符诊断。运行时探测参与owner截止；DLL目录锁在启动后释放，推理不再长时间持有进程全局锁。
- 下载使用可分段返回的HTTP read1，在每块检查取消和截止；托管准备的socket等待至多5秒，保存可续传part。真实localhost持续逐字节发送的服务在调用者到期后停止，只有一次请求，未将半文件发布为完整资源。解压/hash阶段也检查停止，主动停止不进入CUDA/镜像重试。
- ASGI退出会取消运行环境修复、等待后台清理并保存interrupted，供下次启动接续。先复现未向线程发出取消，再修复。另补线程自身以TimeoutError结束的竞态：按worker是否已经终止区分其错误与等待清理超时，避免把已回收线程错误报告成仍在运行。
- 验收范围包括真实静默Python子进程、两个进程的准备锁、慢HTTP、回调/等待者及ASGI生命周期；没有实际安装Torch或运行GPU。父进程先退出且后代继承管道、重复取消、磁盘/硬件矩阵及Windows pipe还需要独立验证，不能以普通子进程通过替代整包T09完成。后代进程所有权的后续对照依据为[Microsoft Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)，本轮未实施Job Object机制。

### T03/T05权重身份

- 原cache将依赖锁hash当作model_revision，同名实际权重变更仍命中旧结果。已在公开align_job复现；现将依赖锁和权重内容hash分离，缓存身份schema3，worker检查点schema3。相同文件名/大小/mtime下改变权重，结果缓存和分块检查点均重新计算。
- 官方权重固定revision取自现有随包openai_whisper-20250625 wheel；用AST只提取14个模型的URL hash和文件名，测试逐项与源wheel比对。large/turbo别名使用实际下载文件名。没有升级任何依赖。
- 原始worker继续可独立运行；模型目录解析、权重revision和内容身份由该自包含模块统一提供。准备器和worker优先使用校验通过的受管模型，其次有效Whisper home缓存；损坏受管文件不会遮住有效home模型。预下载完成后也验证hash，不再只以大于1MiB判断可用。测试权重为隔离假文件，相关expected hash明确在测试中替换。
- 缺失官方权重仍有固定revision，因此完整有效缓存可以在不安装模型时恢复。未知旧身份不静默升级认证；worker或权重语义改变使旧候选失效。模型加载实际修复权重后，最终缓存以新身份保存，并核对worker报告的加载身份，避免推理期间权重变化后贴错标签。
- Service仅在本地候选比较/保存时获取模型身份。外部Azure候选不扫描本地权重；目录/ZIP完整创建回归和真实样本均加入禁止调用candidate_identity的断言。

### T05候选文件收敛

- 复现候选文件已原子写入、index写入失败后无法找回。现在在排他的写锁下扫描专用目录的保留命名空间，恢复索引；读取时仍逐份验证内容hash、schema、scope和输入身份。
- 清理已退出写入者留下的规范part文件；保留其他命名文件及链接。扫描限制4096项，永久候选仍最多32项/128MiB，单候选32MiB。
- 写新候选之前预留容量并淘汰旧文件。淘汰被文件锁阻止时不再继续写入扩大占用，返回明确容量清理错误，下次保存重新尝试；已有音频不受影响。崩溃恢复、文件占用、16线程及4进程的索引完整性均有回归。

### 当前验证与制品状态

| 验证时点/范围 | 结果与证据 |
|---|---|
| runtime、模型、Service及API集成 | 225 passed / 38.15s；evidence/runtime-model-api-current.xml |
| 候选崩溃/容量、Service、导入 | 49 passed / 7.70s |
| 核心后端集成（最后TimeoutError区分前） | 605 passed / 137.18s；evidence/integration-runtime-model-current.xml；涵盖accounts/alignment/api/config/diagnostics/domain/engine/media/persistence/subtitles/text/transport/usage，包含共享字幕多语言fixture；不含packaging/release或两份既有rescue工具测试 |
| 最后TimeoutError区分后的完整API文件 | 70 passed / 22.00s；evidence/runtime-shutdown-final.xml |
| 本轮改动文件ruff | 通过；没有全仓格式化 |

全套记录只有既存Starlette TestClient/httpx弃用提示；没有为消除提示升级依赖。前端/UI未改，上一轮70项frontend与19项E2E是历史结果，不冒充本轮重跑。

当前真实外部results样本再做三次隔离数据库/输出的完整创建至发布回读：2.455133、2.448288、2.416461秒，中位2.448288秒。均1455块、覆盖1.0、硬问题0、review阅读提示、TTS/模型/用量0，SRT SHA-256仍为cc35ef5fd809fe15d55b5bd80e4ee3204d9c8d050dcd4e2038452a0475f9827c。证据evidence/bundle-e2e-20260908.json，原始上轮文件未覆盖；三次热文件缓存测量不构成P95或试听结论。

实际版本仍3.0.1/pipeline3.4.1，没有3.1.0安装包。继续优先完成T04有限局部修复/扩展/接续闭环、T08已完成恢复子块复用，随后收敛T09余留故障/RSS、T10同版完整度与阶段事实、T07复杂输入与真实桌面，最后执行T11版本、构建和制品资格。T12保持默认暂缓，目标保持active。


## 2026-09-08接续：REST子块复用、计数修订与局部窗口缓存

本轮按已有T00–T11实施授权继续修改；上一轮方案复核记录仍作为历史保留。没有收费调用、真实用户库改写、依赖升级、提交或安装包替换。

### T08完成子块复用与尝试事实

- 通过公开RestJobRunner入口复现：第1恢复子块成功、第2失败后，重新运行还会重发父块3次和第1子块。新完成凭据绑定精确source span、原文/父块/SSML hash、语言、输出格式、实际账号快照区域和音频内容/大小/时长。
- 凭据沿既有stage attempt safe_details扩展receipt_schema=1，无新增表或DDL。请求前持久化物理attempt ID，先校验音频再记录completed；恢复时同时核对字段和文件内容。相同大小/时长但PCM变化、source span或SSML凭据损坏均拒用；外部原稿被改写仍保留已固定的原任务输入。
- Repository.list_stage_attempts新增兼容的可选stage/status/recovery_identity过滤。身份查找按最新尝试排序，不依赖第一页200条历史；普通调用保持原排序和限制。查询值使用SQL参数，不拼接用户数据。
- 调度器按已验证凭据排除可接续父块，再计算首波屏障；恢复器只执行缺失子块。全排除、部分排除及5并发屏障均有测试。
- 逐子块文件在父块合并/提交前保留。完成凭据写入后、账本前退出可以使用相同物理ID补记一次；合并后、父块保存前退出也能零重发接续。后续子块取消记录interrupted，收到字节时保留possibly_charged估算。
- 另复现HTML无效音频及非TtsError传输异常会让尝试停留running；现在明确记录失败，收到数据或已返回无效响应的尝试保留可能计费事实，不发布为成功凭据。远端处理完成但本地没有确认凭据的REST请求仍不能承诺绝对零重发/零二次计费。
- 本次测试曾尝试直接修改job.voice和chunk.text，但Repository公开保存路径有意保留既有配置/原文，前提不成立；没有因此修改产品契约。最终使用损坏的SSML/source-span凭据及外部原稿变化分别验证拒用和快照保护。

### T10块计数revision

- 公开Repository回归确认完成数变化后revision仍不变。refresh_job_counts现在仅在三项计数发生实际变化时更新revision和updated_at；同事务同步产物投影。
- 旧对象CAS写入被拒绝，列表与详情使用同一新revision；重复刷新不制造新修订或时间戳。相关REST、Batch和Manager调用路径已核对，并由后端集成覆盖。同版字段完整度、显式空值和界面阶段事实仍不是本轮完成项。

### T04/T05局部窗口缓存前置修复

- 公开align_job复现：同一窗口复用时，窗口外after锚点已经从4000–4900ms更新到4100–4950ms，旧缓存却把它恢复成4000–4900ms。根因是共享窗口缓存保存了合并后的全文结果，而cache key不含调用方的baseline。
- 改为先缓存窗口原始时间，再与本次baseline合并；命中缓存也按本次baseline重新合并。窗口key增加raw_timing_v1负载身份，旧的合并缓存不当成原始窗口复用；不删除旧缓存。整段对齐缓存路径不变，显式low_confidence_only重试语义保留。
- 回归要求窗口外较新时间保留、窗口结果复用且推理次数保持1。该修复仅解决局部修复的缓存前置问题，有限扩展、累计预算和完整恢复循环仍需继续实现。

### 验证时点

- REST/Batch/调度/Repository/usage集合：86项通过，125.64秒，evidence/rest-recovery-current.xml。此记录早于最后的通用异常分类和计数revision改动。
- 最后通用异常分类和计数revision之后，核心后端集合620项通过，198.01秒，evidence/integration-rest-recovery-current.xml；覆盖accounts/alignment/api/config/diagnostics/domain/engine/media/persistence/subtitles/text/transport/usage，包括共享字幕多语言fixtures。不含打包/发布、前端或两份用户既有rescue测试。此记录早于本节窗口缓存修复。
- 窗口缓存修改后的alignment/subtitles/text及bundle导入API集合290项通过，19.58秒，evidence/scoped-window-cache-current.xml；代码身份记录在evidence/implementation-rest-recovery-checkpoint.json。不同集合不相加为唯一测试数。
- 既有Starlette/httpx TestClient弃用提示保持；未升级依赖。改动文件Ruff通过，没有全仓格式化。

版本仍3.0.1/pipeline3.4.1；3.1.0安装包未构建。下一步接续T04有限局部恢复/扩展预算和取消接续，再补T07复杂输入/真实桌面、T09资源边界/RSS/Windows pipe、T10字段完整度与阶段事实；T11仍须实际构建并验证安装包。T12默认暂缓，目标保持active。

## 2026-09-08 接续实施：有限窗口恢复、原文坐标与裁剪取消

本轮是实际实施进展，非再次制定方案。接续已有ScopedRepair开发代码，通过现有Service.generate、Runner.align_job、Manager恢复及恢复计划入口复现并修复。此次相对最近方案快照变更8份代码/测试文件；当前共61份已变更或未跟踪代码/测试/工具文件，完整hash在evidence/implementation-scoped-repair-checkpoint.json。两份用户既有rescue文件内容不变；未修改依赖、版本、真实数据库或原始审查证据，未调用Azure、下载模型或上传素材。

### T02/T04/T05 原文坐标及合并

- Runner窗口用外部subtitle_source_path取文，而Service以保存的SourceDocument为准，导致同一窗口从“repaired”变成“external”。公开align_job回归先出现4失败/2通过；修复后legacy、保存文本、独立subtitle_text三种来源均通过，改变保存JSON字幕文字会使窗口缓存失效。
- source_document.py新增内部共用读取规则：保存JSON的subtitle_text → 保存文本 → 外部字幕文；Service保留原有最终chunk兼容回退，Runner保留原有input_path兼容回退。原文、合成文、对齐文仍独立。损坏SourceDocument的历史回退规则尚未在此轮改变，不声称T02全部完成。
- 重叠窗口中，较晚音频窗口可能包含更早的原文起点；旧合并只取最大end，丢弃了起始原文。中英西日韩五个Service生成用例均先在全文门禁失败，修复为完整区间交集、合并最小source_start，并拒绝原文/音频顺序不一致；五例随后通过完整字幕发布。
- 恢复计划派生同样补最小source_start；不成对的旧mapping_window不再让函数提前返回、绕过已有可信gap窗口的合并。相关4组合先3失败/1通过，修复后恢复文件22项通过。没有按字数推算新音频边界。

### T04 持久化的有限修复与运行事实

- 现有Service/Manager已接入scoped_repair.py：逐窗口先保留尝试及额度，再执行单一精确窗口；候选先留证，再做局部信任及原文映射，合格窗口立即保存。所有窗口完成后仍经过完整原文、时间、Publisher及SRT回读，局部成功不能绕过全文失败。
- 成对可信上下文才允许扩展，最多2轮；其他已安排/完成窗口拥有的时间与原文范围不被扩展覆盖。常量默认：最多16合并窗口、64尝试、1800秒执行预算、32MiB状态；累计音频预算为min(总时长,max(60秒,min(600秒,总时长/4)))。请求窗口含重复上下文，执行前保守计入预算。额度耗尽、运行错误或无可靠扩展停止，不自动全文重算。
- 预算数值纳入计划身份；变更截止时间前，旧失败状态仍被直接复用，定向回归复现后修复。重启本身不改变身份、不重置额度。新时间证据或新策略身份可形成新计划。进程异常退出留下active_since时保守计入离线间隔，不能宣称未报告耗时已被精确测得。
- 原运行汇总丢失窗口GPU事实，新增回归先出现alignment_device缺失；当前执行保留实际runtime，已完成窗口保留带window编号的历史runtime。纯接续不将历史cuda标成本次推理。窗口映射诊断明确offset_basis=window_canonical_source。
- 首次准备修复损坏权重后，旧ScopedRepair仍按准备前身份保存，取消第二窗口后重启会出现调用[6,19,6,19]。现在首个已验证窗口绑定实际模型身份，调用为[6,19,19]；已有窗口完成后再换模型则停止，不能给历史窗口统一贴上新模型标签。无真实模型下载，测试在外部对齐边界注入身份变化。
- 覆盖：第二窗口取消后重建Service接续、Manager重建接续及clear_cache两种模式、局部全部成功但全文仍失败、预算/扩展/截止、输入候选改变、初次权重修复、后续权重改变和损坏checkpoint。截断状态文件会明确拒绝、不会自动重复模型调用或发布SRT，原音频保持。写盘中间时刻及长文上下文搜索资源仍列后续验证，未宣称整包T04已完成资格。

### T09 裁剪阶段取消与超时

- 使用实际隔离Python进程代替FFmpeg执行边界复现：单次取消等待完整3秒裁剪后才返回；连续取消则提前返回但进程仍活着。不是仅通过mock调用计数推断。
- 裁剪改用已有run_controlled与RuntimeOperation机制，传递同一取消事件和裁剪截止；默认最多300秒，并受Runner配置上限约束。主动取消/超时先回收进程，删除本次半成品WAV，再传播对应错误。不会删除原音频。
- 外层align_job等待清理时吸收连续取消信号，维持原有15秒清理上限；三种实际子进程用例（取消、连续取消、超时）通过，确认进程终止、未完成全部裁剪、半WAV移除且未启动推理。父进程先退出的后代所有权、其他生命周期阶段及Windows pipe仍需独立核验。

### 验证与交付状态

| 时点与范围 | 结果 |
|---|---|
| 原稿/窗口/预算/runtime/crop改动后，最后模型身份绑定前 | alignment、subtitles、text、engine、media、persistence、api：605通过，CLI195.98秒；evidence/integration-scoped-repair-current.xml |
| 模型身份绑定与损坏状态新增用例后的最终代码 | alignment、subtitles、text、Manager、全部api、accounts/config/diagnostics/domain/transport/usage：487通过，CLI61.39秒；evidence/scoped-repair-final.xml |
| 最终8份改动文件 | Ruff通过；无自动全仓格式化 |

两组集合有重叠、时点不同，不相加；第一组也不与历史同名605数量混为同一版本。已有Starlette/httpx弃用提示未升级依赖处理。未重跑未受本轮改动影响的前端，也没有把浏览器、真实桌面、GPU或打包描述成已验证。

版本仍3.0.1/pipeline3.4.1，无3.1.0安装包。后续从当前diff补T04写盘故障与长文资源、T02损坏快照、T06最终性能/RSS、T07复杂输入/真桌面、T09后代/媒体/Windows资源、T10完整度/显式清空，最后实际完成T11的3.1.0制品。原五例声学效果仍需原始音频，不能用这些合成回归替代。全量目标保持active，未缩小为本轮修改范围。

## 2026-09-08：T07 导入边界与 T09 后代进程所有权

本轮继续执行已授权的 T00–T11 和 3.1.0 安装包目标。修改8份产品/测试文件（含新增 windows_job.py），无依赖升级、DDL、真实素材写入、收费调用、安装替换或发布。上一轮方案复核的67文件清单作为本轮起点；当前共有68份已变更或未跟踪代码/测试/工具文件。两份既有subtitle_rescue文件校验值未变。

### T07：预检不能把明显错误的结果标为可以生成

- HTTP入口复现：原稿为Hello world，词时间来自Another manuscript时，原预检仍返回can_relayout=true。新增校验复用现有规范化和有序映射，在预检/创建前阻止明显错配；逆序词也有回归。保持现有95%映射门槛，恰好95%的可映射样本仍允许进入后续完整质量检查。规范化相同走快速路径，不另行推理或排版。
- 仅标点的原稿/时间原来也返回可生成，新增回归先失败，再补可匹配文字检查。预检不代表声学配对验证，仍明确acoustic_match_verified=false；正式生成仍由Broker、Pipeline与Publisher检验。
- 部分成功的Batch包，失败项缺音频名原会使整个预检HTTP422。目录/ZIP、原稿默认/覆盖四种组合均先复现失败，再保留原始entry_id并展示不可创建的失败项，成功项可独立创建、发布与幂等重试。没有读取失败项任意错误详情或执行外部URL。
- 补证复杂SSML：sub、phoneme、break、audio、DTD/entity均要求用户明确原稿，不从发音别名或标签内容猜原文；提供匹配原稿后可预检。仅sentence或空word数组只提供粗时间预览，不创建假词级任务。中/英/西/日/韩及组合字符回归保持原文。
- 最终导入文件39项纳入最终516项集合；此前独立38项记录属于加入纯标点回归之前，不能当最终数量。

### T09：父进程退出后仍能清理后代

- 通过AlignmentRuntimeManager.prepare启动隔离Python父/子进程。父进程已确认退出、子进程持有stdout时，取消后runtime所有者仍等满子进程约4秒；新增用例先失败。通过LocalAlignmentRunner.align_job亦复现：父进程先退出后取消耗时约2.984秒，超过1.5秒定向门槛。
- 新增内部WindowsProcessJob。创建KILL_ON_JOB_CLOSE的Job Object，进程以CREATE_SUSPENDED创建，加入Job后才恢复主线程执行；使用已持有的进程句柄及Tool Help线程身份，不以可能已退出/复用的父PID追杀后代。关闭Job可清理同属该任务的后代。启动/归属失败时不放行未受管进程。
- runtime安装/探测、FFmpeg窗口裁剪及实际对齐worker共享启动所有权。取消/超时先清理Job，再等待进程和输出线程；DLL搜索路径锁仍只覆盖启动阶段。保留原有对齐进度、输出容量和取消错误契约。
- Windows真实隔离用例验证runtime取消/截止、父进程先退出、实际对齐入口取消；既有单次/连续取消和裁剪超时仍通过。测试中的输出模拟改用真正的Python进程/管道，模拟模型输出，不模拟Windows句柄；2MiB噪声经临时文件传递，避免超过Windows命令行长度。
- 官方依据：[Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)、[AssignProcessToJobObject](https://learn.microsoft.com/en-us/windows/win32/api/jobapi2/nf-jobapi2-assignprocesstojobobject)、[线程枚举](https://learn.microsoft.com/en-us/windows/win32/toolhelp/traversing-the-thread-list)。不新增第三方包。真实冻结sidecar、安装和硬件矩阵仍单列，不能由开发解释器的测试替代。

### 验证时点

| 时点 | 范围与结果 |
|---|---|
| 初次集成，Runner所有权接入和模拟桩更新之前 | 核心7目录：646通过、6失败，207.85秒；失败均为原CompletedWorker没有真实_handle/stdin；evidence/integration-bundle-runtime-current.xml保留失败原始记录 |
| 更新真实进程测试并接入Runner后 | Runner/共享runtime/资源runtime 85通过，15.01秒 |
| 最终代码，加入纯标点预检之后 | alignment/subtitles/text/api/Manager/transport/accounts/config/diagnostics/domain/usage：516通过，72.54秒；evidence/bundle-runtime-final.xml |
| 最终8份改动 | Ruff通过；受控文件git diff --check通过；两份rescue hash未变 |

两次集成范围和代码时点不同，不相加。最终集合覆盖全部本轮修改的产品模块和共享字幕五语种；REST/Batch等未改变模块的先前通过记录保留，最终制品仍需T11统一验收。已有Starlette/httpx弃用提示未通过依赖升级处理。

另补充登记此前已存在的证据：原稿准备/损坏SourceDocument的631项Python集合、Windows管道修复的23项Rust集合和WAV14次资源测量均已在方案复核中核对，本轮没有重跑Rust或媒体基准。它们不属于上述516项计数。

版本仍3.0.1，尚未构建3.1.0。接续重点：剩余写入失败/发布恢复边界，T10同版完整度/显式空值和阶段事实，T07真实桌面及更完整输入组合，最终布局/导入性能与资源复测，最后执行T11实际安装包和制品检查。已完成的复杂SSML、句级限制和父进程退出机制不再重复列为从零实现。五例现场声学恢复仍缺原始音频，不据此缩小全量实施目标。
