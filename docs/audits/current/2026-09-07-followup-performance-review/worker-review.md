# Worker 策略、检查点与维护边界复核

审查基线：2026-09-07，commit `d9cc9867df6ef4279c400ba168fa99f03f2d89fe`，产品 3.0.1 / pipeline 3.4.1。全部为当前源码及隔离合成实验；未加载模型、解码真实音频或调用 Azure。三个发现不是五个现场案例根因的新增断言。

## R2-W01 / P2：后续策略抛异常时，先前有效候选也丢失

- **类型与影响：已验证缺陷，高置信度。** fast 策略已产生可以进入最终字幕管线的候选，但未达到 worker 的提前退出阈值，robust 策略随后抛异常时，整个 adaptive 调用失败；没有机会让管线验证此前候选。
- **源码：** `sidecar/supeiyin/alignment/worker.py:291–321` 的 `best_result` 只在循环正常结束时返回，`model.align` 无逐次异常边界。worker 早停要求 confidence≥0.98、最长未匹配≤48；service 本地候选 build 使用 0.95/256，见 `sidecar/supeiyin/subtitles/service.py:645–653`。两种阈值用途不同，不能简单统一。
- **实验：** 100 个确定性随机词，移除中间 3 个词的 timing。真实 `assess_alignment` 得到 confidence=0.97；真实 `SubtitlePipeline.build` 使用 service 的 0.95/256，得到 25 cues、source_coverage=1、hard_issues=[]。假模型首次返回该候选，第二次抛 `RuntimeError`，真实 `align_chunk_adaptively` 直接抛异常，调用序列 `[442,100]`。
- **预期：** 后续增强失败应记录 attempt 与错误；已产生的候选仍可交给现有质量门禁判定。取消、进程终止、不可恢复资源错误应有明确分类，不能笼统吞掉全部异常。
- **反证与范围：** 首轮已满足早停条件不会触发；没有首轮候选时仍须失败。实验未证明现场发生过第二策略异常，亦未验证合成候选的真实声学质量。
- **修复设计与验收：** attempt 有独立成功/失败记录，返回最佳候选及失败诊断；分别测首轮有效/无效、第二轮异常、取消及 OOM，仍通过最终覆盖、时长和发布门禁。工作量 M，风险在错误分类与候选资格。

## R2-W02 / P2：检查点全部命中仍必须加载模型

- **类型与影响：已验证恢复限制及优化机会，高置信度。** 完整 output 缺失，但各块检查点有效时，worker 仍需成功加载模型才能汇总产物；多付一次冷启动成本，模型暂时不可用时有效检查点也无法恢复。
- **源码：** `worker.py:410–436` 先探测设备、导入 stable_whisper、调用 load_model；`worker.py:475–490` 才读取检查点。runner 已有完整 output cache，**完整 output 命中的正常路径不属于此发现**。
- **实验：** 真实 `align_manifest` 在临时目录生成检查点，删除临时 output，再运行相同 manifest。总计 load_model 2 次、每次模型的 align 次数分别为 `[1,0]`；第二次 `checkpoint_reused=true`、timings 完全一致。再仅删除 output，把 loader 改为抛错，仍有有效检查点却无法恢复 output。
- **修复设计：** 先校验 manifest 和检查点，首次真正需要推理时才探测/加载模型；若全部复用，明确 runtime 字段表示本次未执行推理，并保留原候选 provenance。不要跳过签名、源跨度和质量验证。
- **验收：** 全命中时 loader=0；部分命中时 loader=1 且仅缺失项 align；强制重试及不合格检查点仍推理；加载失败不损坏原检查点。工作量 S–M。没有测量真实模型加载耗时，不给出节省秒数。

## R2-W03 / P3：第二策略从头处理时进度已卡在 99%

- **类型与影响：已验证体验缺陷。** `worker.py:494–521` 用音频位置估算总进度并单调取 max；adaptive 每次重跑都回调相同进度接口，没有 strategy/attempt 维度。第一策略到末尾后，第二策略刚开始也显示 99%。
- **实验：** 真实 `align_manifest`，假模型两次回调音频位置 `[0,10,80]` 秒。实际进度为 `[0,12.5,99,99,99,99]`，stage 始终 `chunk_aligning`。没有运行前端实机，结论限定为 worker 上报。
- **设计：** 显示“快速对齐完成，正在加强对齐第 1/1 块”，同时呈现阶段进度；预计剩余时间应按已观察到的策略耗时调整。避免把音频遍历百分比当全部工作完成率。
- **验收：** fast→robust→日/韩修复的阶段、尝试序号、音频进度可区分；取消及检查点复用也可解释。工作量 S–M，跨 worker/诊断/UI 字段契约。

## R2-O02：减少重复声学工作比盲目调线程更值得先验证

`worker.py:255–321` 的 fast/robust 每次调用都接收同一个 item 的完整 audio/text。最终 detail 只有被选中的 strategy 与总 alignment_seconds；**strategy=fast 不证明只执行过 fast**。现场 detail 中 B/E 的最长未匹配 199/132，超过当前早停阈值 48；在当前控制流下不会首轮提前退出。不过没有逐策略日志，不能据此还原安装包每次调用次数和各自耗时。

建议先增加 attempt 级耗时、输入跨度和拒绝理由，保留首轮候选，再让坏窗口进入增强对齐。项目已有 scoped repair 和窗口清单，宜完善已有边界；不要声称需要从零开发局部修复，也不要把按字数等分音频当作可信定位。窗口长度、上下文重叠和批量上限必须通过五语言边界测试。

## R2-M01：stable-ts 维护风险与可用接口

截至检索日，官方仓库已于 **2026-05-30 归档**，README 表示开发无限期暂停。这是后续维护风险，不能解释为当前版本立刻不可用。官方 main 固定在 `e312072cc024ae9fceb25b057d7d18524873a02b`；本产品实际 wheel 是 **stable_ts-2.19.1**，必须区分两个版本。[官方仓库](https://github.com/jianfch/stable-ts)

本次只读提取本地锁定 wheel 的源码发现：`stable_whisper/alignment.py:172–211` 已识别 faster-whisper 模型并接到独立推理函数。因此可先比较“保持现有 stable-ts 对齐层、替换底层模型后端”的小范围适配，与直接接 CTranslate2 原生 align 的工作量及维护成本；这仍需新增依赖、模型制品与兼容测试，本轮没有实施。

同一锁定文件 `alignment.py:217` 的 `align_words` 接收已有 start/end/text 段，把搜索限制在可信时间窗；其接口适合研究局部修复，但前提是时间窗与原文跨度已经可靠。不能将 ASR 识别文本替换用户原文，也不能假定一个 API 改名就能提速。官方对应接口见 [固定 alignment 源码](https://github.com/jianfch/stable-ts/blob/e312072cc024ae9fceb25b057d7d18524873a02b/stable_whisper/alignment.py)。锁定 wheel 源码摘要的 hash 与临时路径见 evidence-index.md。

维护建议是固定可复现运行时、补对齐契约测试、将原文映射/质量门禁留在产品自有层，然后影子评估可替换时间提供者。暂不支持全面重写或直接升级到第三方 HEAD。

## 证据

`evidence-main/worker-probe-results.json`：候选质量、后续异常、全检查点命中、模型加载失败、阶段进度完整数值。临时脚本 `C:/Users/30869/AppData/Local/Temp/supeiyin-audit-round2-20260907/main/worker_probe.py`，使用现有 Python 3.11 虚拟环境，`PYTHONPATH=sidecar`、`PYTHONDONTWRITEBYTECODE=1`、`-B`。没有修改产品或现有测试。
