# 桌面、对齐运行时与媒体边界审查

日期：2026-09-07。只读源码审查及隔离验证；未修复、安装运行时、下载模型、执行真实任务或调用收费服务。

基线：commit `d9cc9867df6ef4279c400ba168fa99f03f2d89fe`；源码版本 3.0.1；`packaging/build-identity.json` 同一 commit、internal、构建时间 2026-08-31T17:23:40Z。本报告不能仅凭版本号证明同事安装二进制与当前工作区逐字一致。已读 AGENTS.md、CONTEXT.md、docs/README.md；无 Accepted ADR 作为额外产品契约。

## 结论及现场反证

本子审查确认模型缓存目录脱节、准备阶段取消不完整、外部下载器取消遗漏清理、WAV 截断漏检以及不必要的整文件内存分配；另有命名管道超时后阻塞线程未回收的静态风险。均与当前实现有关，不能自动解释五个现场字幕失败。

主调查提供的 `field-metadata.json` 显示五例已有对齐结果，实际设备是 RTX 5060、CUDA 可用且通过内核探测、Torch 2.11.0+cu128、sm_120，存在实际对齐耗时。因此“没有执行对齐”“5060 不受支持”“必须重装运行时”均没有现场证据支持。模型目录和启动问题是其他用户/首次安装的独立风险，不应优先拿来修复这些已取得候选的案例。

## 已验证缺陷与风险

### RT-01：预下载模型与实际 worker 使用不同缓存目录

- 严重度：P2；类型：已验证缺陷（公共接口、依赖替身验证）。适用：当前 3.0.1，首次在干净用户目录使用运行时修复/预下载，随后离线或网络不稳定时对齐。用户影响：界面可报告运行时/模型准备完成，但实际对齐仍重新下载，重复占空间并可能再次失败。
- 位置：`sidecar/local_subtitle_aligner/runtime.py:788`（preload）、`:795`（runtime/models）、`:814`（显式 download_root）；`sidecar/supeiyin/alignment/worker.py:429`（实际 load_model 仅传 model_size/device）；`sidecar/supeiyin/alignment/runtime.py:256`（repair 调用 preload）。
- 隔离复现：运行 `reproduce_runtime.py`，mock 预下载生成 runtime/models/base.pt，然后通过 `align_manifest` 捕获 stable_whisper.load_model 参数。实际只有 `('base', device='cpu')`，没有 download_root，现存 runtime 模型没有传入。预期：实际 worker 使用经过预下载的同一模型。
- 根因与置信度：高。仓库附带 stable_ts-2.19.1 wheel 中 `stable_whisper/whisper_word_level/original_whisper.py:883–934` 确认 download_root 默认 None，原样转交 whisper；锁定的 Whisper 20250625 默认位置是用户 `.cache/whisper`（或 XDG_CACHE_HOME/whisper）。已联网核实官方源码，见下方来源。
- 反证/边界：用户默认缓存已经存在有效模型时不会二次下载；开发机通常恰好满足该条件。没有真实离线机器/模型加载实验，替身只证明目录参数脱节，不测下载耗时。preload 对已有文件只检查大于 1MiB，也不能替代真正加载/哈希验证，但不另列同源发现。
- 修复方向：统一模型定位器及模型指纹，显式传给 worker；兼容旧默认缓存迁移/复用；prepare 成功应包含模型可用性结果。回归：干净 HOME、仅 runtime/models 有模型、离线运行、损坏模型、旧缓存、XDG_CACHE_HOME。风险低至中，工作量 S–M。

### RT-02：准备阶段取消后仍继续工作，安装步骤没有整体超时

- 严重度：P2；类型：已验证缺陷（准备阶段线程隔离模拟）及静态扩展风险。适用：3.0.1，runtime 缺失/失效、首次安装或探测较慢期间取消字幕任务。用户影响：任务取消返回后下载/安装线程仍占资源，后续还构造 worker；再次操作可能遇安装锁等待。安装进程卡住时没有统一结束期限。
- 位置：`sidecar/supeiyin/alignment/runner.py:87–112`（to_thread、shield、取消等待 15 秒）、`:129`（prepare 不接 cancel_event）、`:181–203`（无进度 callback 分支用 subprocess.run，也不检查 cancel_event）、`:654`（直到 worker 循环才检查取消）；`sidecar/local_subtitle_aligner/runtime.py:1160–1200`（安装步骤阻塞读 stdout、process.wait 无 timeout）。
- 复现：替换 manager.prepare 为受事件控制的准备过程，其余走 LocalAlignmentRunner.align_job。取消后 **15.015 秒**返回 CancelledError，此时 prepare 仍运行；放行 prepare 后仍调用 `_command`，之后模拟 worker 才观察到取消。后台任务异常随后产生 “Task exception was never retrieved”。没有真实安装或下载。
- 预期：取消覆盖探测、准备、下载、安装、模型加载及对齐；返回终态时所有拥有的工作已收敛，或明确表达准备为独立共享任务、任务取消不取消共享安装并可观察其状态。
- 根因/置信度：高。取消信号只进入 worker 监控，不能终止同步线程中的 prepare；15 秒是调用方等待预算，非工作停止保证。安装 stdout 循环没有取消/总时限，网络单次 timeout 也不能保证整个安装期限。
- 反证：常规带 progress_callback 的 worker 子进程已有取消及 24 小时超时，现有取消测试通过；运行时已有跨进程/线程安装锁、staging 激活和回滚，降低同时破坏环境的概率。不能声称取消必然损坏环境。显式运行时修复属于独立维护任务，需另行定义用户可取消语义。
- 修复方向：统一拥有子进程的 supervisor，向各阶段传递取消/期限；已启动共享准备需引用/订阅语义；等待超时后仍注册并回收任务结果；安装步骤有心跳、截止时间和进程树回收。回归：prepare 前/中、模型下载中、模型加载中、worker 中、退出/重启；取消后无意外启动和未回收异常。风险中，M。

### RT-03：外部下载器取消未杀进程

- 严重度：P2；类型：已验证缺陷（公共 downloader 接口、mock 子进程）。适用：3.0.1，Batch 原生下载失败后落到已安装 aria2c/azcopy，再取消任务。纯原生下载或未安装这两项工具不受该路径影响。
- 位置：`sidecar/supeiyin/media/downloader.py:474–529`；`:514–517` 只处理 TimeoutError 并 kill，`:526–528` 的 BaseException 分支只 unlink；`:630–637` 默认策略在发现外部工具时加入；`sidecar/supeiyin/engine/batch_job.py:130` 为调用入口。
- 复现：通过 ExternalCommandDownloader.download，替换进程为阻塞 communicate 的替身并取消 asyncio task；观察 `process.kill_called=false`。预期取消也应终止并等待外部进程，然后清理临时产物。
- 根因/置信度：高。CancelledError 不进入 TimeoutError 分支。Windows 下仍打开的临时文件还可能使 unlink 抛错，遮盖取消；实际文件锁影响未实机注入。
- 反证：正常超时已 kill；外部下载器是回退条件而非所有 Batch 必经步骤。主进程退出时桌面 taskkill 树可能补清理，但不能替代任务取消。
- 方向：finally 中按所有退出原因终止/等待进程树，保留原始错误；安全清理不可掩盖取消。回归：原生失败→外部下载→取消，进程存活检查、Windows 打开文件、超时、错误消息与断点文件。风险低至中，S。

### RT-04：WAV 仅靠头部时长通过校验，完整数据缺失仍被接受

- 严重度：P2；类型：已验证缺陷（真实合成文件、公共 validate_audio）。适用：3.0.1，导入/下载/恢复含合法 WAV 头但数据区截断的文件。影响：错误音频被当作已验证，可能进入合成结果、字幕输入或恢复判定，直到后段才失败。
- 位置：`sidecar/supeiyin/media/audio.py:57–65`；仅打开 wave 并用 `getnframes()/getframerate()`，未检查数据区是否可读完；`sidecar/supeiyin/engine/job_manager.py:323` 是仅字幕预检入口；其他完成/恢复路径 `:609`、`:635`、`:700` 复用校验。
- 复现：`reproduce_audio.py` 构造 **44 字节** RIFF/WAV 头，声明单声道 16kHz、16bit、60 秒 data，实际无任何音频帧。validate_audio 成功返回 **60.0 秒**。预期 AudioValidationError，而非完成音频。
- 根因/置信度：高；wave.getnframes 来源是头部元数据，不代表数据完整性。不是性能推测，已由实际文件实证。
- 反证：后续 FFmpeg/对齐/合并可能再次失败；这不消除公共音频验证器把截断音频放行的问题。现场文件是未入包的实际音频，不能认定五例存在 WAV 截断。
- 方向：流式验证 WAV 数据 chunk、frame 对齐和实际可读帧量，兼容合法扩展 chunk；不用仅以固定44字节头计算。回归：数据为空、末帧截断、合法附加chunk、损坏大小、正常WAV及现有MP3路径。风险中，S–M。

### RT-05：读取 256 字节前缀却整读音频，长音频验证内存与文件大小线性增长

- 严重度：P2；类型：已验证性能缺陷。适用：3.0.1，大 WAV/MP3 的导入、校验和恢复。内存不足时影响正确性和可用性；不是承诺固定优化百分比。
- 位置：`sidecar/supeiyin/media/audio.py:52` 的 `path.read_bytes()[:256]`；`:80` MP3 验证还会再次整读。合并还使用 validator 多次，见 `:265–320`。
- 测量：Windows、本仓库 Python 3.11.15、独立临时目录，人工生成单声道16kHz PCM WAV，tracemalloc 只围住一次 validate_audio，不包括文件创建。

| 输入大小 | Python 分配峰值 | 单次墙钟时间 |
|---|---:|---:|
| 1,048,620 bytes | 1,057,991 bytes | 0.0054s |
| 67,108,908 bytes | 67,118,282 bytes | 0.0388s |

- 实际结果：即便 WAV 校验只读取头部，Python 分配峰值接近整个文件。预期前缀检查固定小缓冲；不能以此两次测量预测现场99分钟音频耗时或总进程RSS。文件缓存/磁盘速度没有控制，本证据重点是分配量。
- 根因/置信度：高。完整 bytes 构造在切片之前。与 RT-04 修复宜合并设计：边验证完整性边流式读取，避免引入另一份整读。
- 反证：峰值对象通常较快释放，64MiB 本机没有性能故障；真实现场峰值未测，不能声称必然 OOM。
- 方向：前缀使用 read(256)，MP3逐帧/分块校验；共享一次验证结果须考虑文件变动。回归：长短MP3/WAV，数据完整性不退化，峰值有明确上界，取消可达。风险中，S–M。

### RT-06：命名管道超时只结束等待者，底层同步 I/O 线程可能无限存留

- 严重度：P2；类型：静态风险。适用：3.0.1 Windows，命名管道连接成功后服务不再返回完整响应，用户继续请求/诊断。影响：UI看见超时但线程和句柄仍卡在读取；重复请求可能累积资源。
- 位置：`src-tauri/src/lib.rs:971–990` 为每次请求创建 thread 并 recv_timeout；`:1022–1060` 同步句柄、write_all/read_exact，没有取消或读取期限。5 秒 WaitNamedPipe 只约束连接等待，不约束连接后响应。
- 证据/预期：控制流清晰，receiver 超时没有访问/关闭 worker 所拥有的流，也没有 CancelSynchronousIo。预期超时能够收敛正在进行的I/O及线程，或通过有限并发、受控进程/连接生命周期限制资源增长。
- 置信度中高；没有向真实服务注入挂死、没有运行 Rust/Windows pipe 压力实验，因此不能说现场已泄漏。服务正常返回、关闭连接或退出会使线程释放；帧大小有8MiB上限，连接有等待期限。这些是有效防护，但不覆盖已连接后无响应。
- 方向：具有明确取消所有权的异步/overlapped I/O，或可取消同步I/O并 join；限制未完成请求数。回归：连接不响应、只返回部分头/正文、服务器退出、正常慢响应和重复超时后的线程/句柄数。风险中高，M。

## 调用链、缓存与开发/安装差异

- AlignmentRunner：prepare/status → 内容哈希缓存 → 生成 manifest → 外部 Python worker → GPU 内核探测 → load_model → align_manifest/adaptive strategies → 原子写 timing → runner补cache元数据/共享缓存 → 上游 Timing Broker 校验。写出候选不等于通过字幕门禁。
- `runner.py:385–401` 的 key 包含 source/input SHA、完整合并音频 SHA、语言、模型名、pipeline版本及scope；因此不是仅按文件名命中。缓存缺少 stable-ts/whisper/torch/worker指纹：升级/修复运行时而不清缓存可能继续拿旧候选，应作为后续缓存策略设计项（不把缓存复用本身判为缺陷）。
- `worker.py:585–588` 的 details.duration_ms 优先 manifest；manifest为0时取最大锚点end，不探测真实音频长度。whole_document及兜底manifest在 `runner.py:491` / `:517` 写0。因此现场A/D的3518320ms只能在确认manifest后解释为候选覆盖尾端，不能直接认定源音频截断/仅58.6分钟。
- worker策略 `worker.py:256–287` 使用 stream=True、token_step442/100，日/韩增加25；“manifest只有1项”不等于 Whisper 内部只处理一个完整长音频块。外层checkpoint仍按manifest item保存；若whole_document仅一项，长任务中断前通常没有完整item检查点。继续优化需按稳定音频/文本边界设计，不可简单切断语音。
- 开发环境直接运行源码worker；PyInstaller环境会把 `_MEI` 下worker复制到runtime/tooling（`runner.py:704–711`），清理PYTHONHOME/PYTHONPATH并调整Windows DLL搜索（process.py）。当前 worker `external_python_dll_context` 覆盖整个运行期间，锁影响并行探测的风险需测量，未列确定缺陷。
- runtime默认在 `%LOCALAPPDATA%/InkForgeSubtitleAligner/runtime`，模型默认又在用户缓存；Tauri通过 SUPEIYIN_FFMPEG_PATH 指向安装包 FFmpeg。安装脚本没有内嵌完整 Torch/模型，当前五种profile是managed_local；CPU/GPU依赖首次仍需联网，bundled stable-ts/whisper wheels只解决部分依赖供应。
- Torch能力探测不只看is_available，还运行16×16矩阵核；低于7.5算力选择CPU，CUDA探测失败也选择CPU。该矩阵不能证明真实长对齐不会OOM；load_model或align发生CUDA OOM后的CPU重试未见实现。不建议根据矩阵探测成功承诺所有显卡都稳定；本次未执行硬件矩阵。
- Tauri单实例插件先注册、Exit事件显式shutdown、stale lock使用进程启动时间/路径/父PID核对，属于当前有效防护（`lib.rs:168–178`、`:218–221`、`:714–731`）。没有把旧的“退出仅依赖Drop”问题继续报告为现存缺陷。
- Runtime压缩包解包有总展开体积、symlink、绝对路径/..和resolve边界验证（runtime.py:383–415）。安装有锁、staging/回滚；不能泛称任意zip路径遍历。Tauri CSP=null与广泛本地打开路径是防御纵深不足，未发现可利用输入注入链，暂不作为已验证安全漏洞。
- 安装/卸载hooks使用按映像名taskkill /F；其影响大于正常Exit优雅关闭，应在安装体验明确正在终止任务，并通过真实安装生命周期验证恢复；未运行安装器，不能认定现有恢复失败。

## 验证记录与局限

实验目录：`C:/Users/30869/AppData/Local/Temp/supeiyin-audit-20260907/runtime-agent`。

持久脱敏结果已复制到本报告同级 `evidence-runtime/`；额外复现脚本只保留在上述 `%TEMP%` 目录，位置和哈希见 `reproduction-scripts-index.json`。脚本输出也固定在临时目录，不向仓库写合成样本；运行前设置 PYTHONPATH 为仓库的 sidecar、PYTHONDONTWRITEBYTECODE=1。模型/进程全为替身，不下载、不执行安装。

| 方法 | 对象 | 结果 |
|---|---|---|
| 现有测试 | test_runner.py、test_resource_runtime.py、test_downloader.py、test_ffmpeg.py | 78 passed，4.25s |
| 现有测试 | test_audio.py | 5 passed，0.95s |
| 隔离模拟 | reproduce_runtime.py / reproduction-results.json | RT-01/02/03 信号如上；准备取消等候15.015s |
| 隔离真实文件验证 | reproduce_audio.py / audio-results.json | RT-04/05信号如上 |
| 只读验证脚本 | tools/check_release_consistency.py | RELEASE_CONSISTENCY_OK version=3.0.1 |
| 静态审查 | Rust壳、运行时安装、媒体及发布配置 | 见覆盖与RT-06 |

测试使用现有 sidecar/.venv/Scripts/python.exe，`-B`、PYTHONDONTWRITEBYTECODE=1、`-p no:cacheprovider`，basetemp均指定上述目录。已检查选定测试使用tmp_path、下载/安装/服务替身；唯一真实取消worker是测试创建的短暂Python sleep进程。没有调用账户服务、收费API、真实对齐或下载模型。脚本run通过mock测机制，不是现场音频重放；实际例子的音频未提供，所以无法验证99分钟GPU内存、音文真实性、音频尾部或神经模型根因。

发布校验器只读版本/manifest和Git；未跑可能生成SBOM、manifest、打包或替换工件的聚合命令。非strict通过只证明内部一致性；当前updater空端点、公钥空、internal build及managed_local策略不构成签名stable发布认证。本子审查没有运行 cargo 构建、签名、安装器、维护恢复及真实显卡矩阵。

报告发现建议的回归测试仅写为设计，未改仓库现有测试或产品代码。诊断技能用于已建立隔离信号之后的证据/反证组织；用户只审查授权优先，因此未执行技能中修复或提交阶段。

## 官方依据

联网核验日 2026-09-07，仅发送公开技术URL。

- [OpenAI Whisper 20250625 官方源码](https://github.com/openai/whisper/blob/v20250625/whisper/__init__.py)：download_root默认值、模型SHA检查与下载行为；精确版本与锁文件一致。
- [stable-ts 官方 load_model 实现](https://github.com/jianfch/stable-ts/blob/main/stable_whisper/whisper_word_level/original_whisper.py)：公开main交叉参考；**精确版本结论以本仓库附带 stable_ts-2.19.1 wheel 的代码为准**，没有用当前main代替已锁定版本。尝试公开2.19.1标签URL返回404，故不伪造固定tag引用。
- [Microsoft：Canceling Pending I/O Operations](https://learn.microsoft.com/en-us/windows/win32/fileio/canceling-pending-i-o-operations)：同步I/O需要显式取消，取消本身也需要同步设计和后续收敛验证，支撑RT-06建议。
- [Python asyncio tasks 文档](https://docs.python.org/3/library/asyncio-task.html)：任务取消、shield与to_thread边界的一般官方说明；RT-02直接以本机Python3.11.15的隔离行为为证据。

下一阶段应先处理主报告字幕发布/恢复问题，再把RT-01/02/04作为运行时可靠性批次；RT-04/05联合设计流式验证，RT-03与Batch取消回归一起做，RT-06在Windows故障注入下证实后实施。无需以这些局部问题支持全面重写。
