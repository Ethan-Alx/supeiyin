# 问题总表与审查覆盖

严重度：P1为阻断核心用户目标、应先处理；P2为重要正确性/恢复/资源问题；P3为局部体验或防御改良。本轮无已证实P0。所有确定缺陷适用当前源码3.0.1/d9cc986；现场二进制完整身份尚缺。分报告包含每项触发、准确行号、实际/预期、反证、置信度、设计、回归与工作量，本文作统一入口。

## 归并后的问题清单

| 编号 | 级别/类型 | 用户影响及证据 | 实施量/主要风险 | 详细记录 |
|---|---|---|---|---|
| SUB-01 | P1 已验证缺陷 | B/E零或负时间缺口被插值为1ms，剩2/3条flash阻断整份字幕；真实重放+合成对照 | M–L；局部窗错位、虚构语音时点 | [字幕](subtitle-review.md) |
| O-01（含SUB-02） | P2 已验证缺陷 | 候选实际执行、GPU耗时存在，build失败却丢runtime/details，顶层none/unknown | M；字段兼容、历史与当前尝试混淆 | [编排](orchestration-review.md) |
| O-04 | P2 已验证缺陷 | 用户取消的相同恢复计划被当成确定性失败拒绝再执行 | S–M；须保留对真正相同失败的保护 | [编排](orchestration-review.md) |
| O-02 | P2 已验证缺陷 | REST跨手工恢复周期2次物理请求仅1账本/1尝试历史 | M；历史账本兼容、不能伪造Azure费用 | [编排](orchestration-review.md) |
| O-03 | P2 已验证缺陷 | Batch直接接管远端已接受操作，零重复PUT但漏本地账本 | S–M；幂等补记、provider回填 | [编排](orchestration-review.md) |
| RT-01 | P2 已验证缺陷 | 预下载runtime/models与worker默认模型目录不一致，首次离线可能失败 | S–M；旧缓存兼容 | [运行时](runtime-review.md) |
| RT-02 | P2 已验证缺陷/扩展静态风险 | 准备期间取消15s返回后线程继续，安装无整体截止 | M；共享准备任务所有权、进程树收敛 | [运行时](runtime-review.md) |
| RT-03 | P2 已验证缺陷 | Batch外部下载回退取消不kill子进程 | S；文件锁、保留原始错误 | [运行时](runtime-review.md) |
| RT-04 | P2 已验证缺陷 | 44字节无音频帧WAV被validate_audio判60秒有效 | S–M；兼容正常chunk与流式完整性 | [运行时](runtime-review.md) |
| RT-05 | P2 已验证性能缺陷 | 读256字节前缀却整读；64MiB WAV校验Python峰值约64MiB | S–M；与完整性验证联合设计 | [运行时](runtime-review.md) |
| SUB-03 | P2 已验证性能缺陷 | worker全局SequenceMatcher处理100k相同重复字符超过30秒 | S–M；匹配分数/策略排序不能变松 | [字幕](subtitle-review.md) |
| RT-06 | P2 静态风险 | Rust管道超时没有取消底层同步读线程，异常服务下可能累积 | M；Windows取消/句柄所有权，需实机证实 | [运行时](runtime-review.md) |
| O-05 | P3 已验证缺陷 | 取消等待者后下一唯一任务queue_position=2 | S；只修计数，不破坏semaphore | [编排](orchestration-review.md) |
| UI-01 | P3 静态风险 | 异常subtitle_only+cancelled/pending组合显示等待；正常后端路径已反证可达性 | S；低优先防御性状态表 | [前端](frontend-review.md) |
| UI-02 | P3 优化建议 | 1080详情展开后任务操作列被内部滚动区裁剪；仍可横向滚动操作 | S–M；窄窗/键盘和表格语义 | [前端](frontend-review.md) |

SUB-02与O-01同根因只计一次，主审统一P2。A/C/D覆盖不足是已验证现场结果，不自动记为字符串映射算法缺陷；其声学或稿音根因尚待证实。当前有12项已验证缺陷（含机制模拟/性能测量），不等于12项现场根因。

## 补充风险登记（不作为已验证缺陷数量）

| 编号/级别/类型 | 触发、位置和用户影响 | 证据/置信度/反证 | 下一步、工作量与风险 |
|---|---|---|---|
| H-01 / P2 静态风险 | repository.py:4411进程恢复SQL改变状态而未增revision；与同revision详情优先组合可能显示旧态 | 代码可见；中；新会话重载详情可消除，未复现页面回退 | 隔离DB+API+重连验证后再定修复；M，事务兼容 |
| H-02 / P2 静态风险 | recovery.py:145与app.py:2778同步哈希大音频，慢盘可能阻塞API主循环 | 静态高/性能未测；preview已to_thread是反证 | 模拟慢读测heartbeat p95，再将计划计算异步化；S–M，文件变动身份失效 |
| H-03 / P2 静态风险 | runner.py:385缓存含音频SHA和pipeline但不含worker/依赖版本；运行时变化可能仍取旧候选 | 高；cache内容相同本身合法，clear_cache可绕开 | 升级身份差分测试，明确哪些变动使缓存失效；M，过度失效会重算 |
| H-04 / P2 静态风险 | canonical.py:106失败coverage diff用全局匹配并保存全文规范化副本，大重复输入可能让失败诊断更慢 | 静态中；本次五例未到writer，不能作为根因 | 失败注入并测有界摘要；S–M，诊断不能泄露全文 |
| H-05 / P2 待验证假设 | worker.py:545过滤非正时长词，长文模型输出遗漏/音频不匹配均可能造成A/C/D候选短缺 | 文件字符数学上限高置信；上游具体原因未知；GPU确实运行 | 本地真实音频+未过滤模型结果补证，不调低95%；M，避免把模型结果当真实稿音判决 |

## 全软件覆盖矩阵

这是工作覆盖，不是代码行覆盖率，也不声称穷尽所有组合。

| 模块/风险 | 静态 | 现有测试/隔离验证 | 结论及本轮限制 |
|---|---|---|---|
| 输入导入/原文分离/SSML/分块 | 已审 | text全组，五例文件表示逐字比较 | 五例无派生丢字；格式/跨语言合成fixture，无真实Office原文重现 |
| 时间候选/Broker/映射/布局 | 深审 | 五例真实build；五语种+德语测试；缺口对照 | SUB-01/O-01；神经模型输入输出未重跑 |
| SRT回读/发布 | 已审 | publisher/service/回读与原子性测试 | 五例未到发布；锁定目的地已有恢复路径，未跑真实桌面文件锁 |
| REST编排/重试/取消/恢复 | 深审 | scheduler/rest/job_manager/recovery tests，2周期故障注入 | O-02；完成chunk跳过；未收费canary |
| Batch创建/协调/下载/恢复 | 深审 | mock GET/PUT/poll/部分下载/取消，直接adopt复现 | O-03/RT-03；没有重复PUT证据，不评真实费用 |
| 仅字幕/音频复用/修复 | 深审 | public manager+NeverTTS、取消重建、现有tests | 音频与字幕独立；O-04；原音频路径移动仍影响恢复 |
| SQLite/CAS/revision/摘要详情 | 已审 | Repository/Coordinator/API/frontend tests | 主动检查现有保护；H-01未获端到端复现 |
| 账号/凭据/用量/voice能力 | 已审 | accounts/domain/API/usage、credential替身 | ledger为估算；O-02/O-03；未查询真实账户 |
| 诊断/敏感信息 | 已审 | redaction/bundle、failure模拟；现场日志必要元数据 | O-01；无已证实高危泄露链，非渗透测试 |
| 本地对齐runtime/模型/GPU | 深审 | runner/resource/strategy tests；prepare与模型目录替身 | RT-01/02；现场RTX5060已运行；未模型下载/安装/显卡矩阵 |
| 媒体/FFmpeg/文件路径 | 已审 | audio/downloader/ffmpeg，真实合成WAV | RT-03/04/05；未对真实99分钟音频做解码或峰值测量 |
| Tauri/Rust/IPC/生命周期 | 已审 | Python Windows pipe roundtrip通过；Rust静态 | RT-06待注入；现有单实例/退出/stale lock保护有效；未cargo/安装运行 |
| React/TypeScript/流程 | 已审 | 69 tests、tsc；内置浏览器三尺寸关键页面 | UI-02体验改良；mock不代表真实服务；UI-01主动降级 |
| 安装/依赖/版本/发布 | 已审 | 非strict release consistency；Ruff源码无问题 | 版本一致不等于现场构建一致；未签名/完整artifact verify/发布；已有发布说明的584/18/14不冒充本次结果 |
| 性能/并发资源 | 已审 | 5k–100k评分、1/64MiB音频、队列取消、15s准备取消 | SUB-03/RT-05/O-05；慢盘API、Rust句柄/真实GPU/OOM另补测 |

## 高风险组合的证据边界

中文、英文、西班牙语、日语、韩语使用仓库现有fixture；英文长文使用本次五例。数字/标点/重复文、跨块映射和source span由现有测试覆盖；重复文本性能另有100k合成样本。无法把“短五语种测试通过”推成“99分钟五语种真实对齐都可靠”。

超时、取消、重启恢复、部分响应和运行时缺失已覆盖模拟或现有公共接口；磁盘满、GPU显存耗尽、真实断电、安装器中断与真实收费接口未执行。资源不足仅有内存分配测量和静态分析，不伪称完成故障注入。
