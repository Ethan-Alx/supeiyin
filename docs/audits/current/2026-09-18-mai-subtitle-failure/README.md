# 2026-09-18 MAI 长音频字幕失败调查

当前只诊断，未修改产品代码、清理缓存或重新打包。

证据：Desktop/001 中诊断 ZIP、114750 字符原稿及完整 MP3。ZIP 包含任务摘要、设置与日志，不包含逐词时间候选、scoped-repair 检查点或任务输入分段。

## 已确认

- 诊断包中 3.6.0 管线共 3 个任务，2 个 needs_repair、1 个 completed。这只是该包样本，不是总体成功率。
- 两个失败任务最后都为 unavailable_timing_gap，局部匹配分别约 95.99% 和 96.59%，并非低于 95% 阈值而失败。
- 81be 任务此前整篇候选匹配约 98.96%/99.00%，但某处左右锚点相接，缺失原文字词可分配时长为 0ms；对应原稿位置 70589:70613 为 looked surprised. "That 。这定位的是候选时间数据异常，尚不能判断音频是否实际漏读。
- 修复执行共 4 轮。最终局部窗口 3878500:3937600ms，source 70078:71181；局部扩展次数 2，最终仍 unavailable_timing_gap。最终 scoped run 3.734s，而整个操作 909.484s；不能把十五分钟归因于这一局部模型运行。
- 保留下来的整篇重跑记录耗时 461.734s，6373560ms 完整音频，结果 98.33% 低于旧候选 98.96%，因此保留旧候选。该次粗识别 205.968s；加速路径在 model_download 阶段 FileNotFoundError(errno=2)，回退到 whisper。当前导出无具体缺失路径及相关堆栈，不能确定下载失败原因。
- 第二次点击被恢复计划指纹去重拦截。此处并没有实际启动新的算法运行。

## 代码对应

- subtitles/pipeline.py: _map_timings 在缺失原文无法获得正毫秒时间时拒绝，不仅校验总匹配覆盖率。
- subtitles/scoped_repair.py: 局部验证重用 pipeline；最多扩展两次，窗口上限 60s，另受相邻窗口和预算限制。
- subtitles/service.py: 手动修复在局部失败且不具备完整已执行证据时可能转为全篇 robust，随后再做局部修复。
- engine/job_manager.py + subtitles/recovery.py: 同条件失败计划拒绝重跑。
- alignment/worker.py: 加速模型完整性校验失败时尝试下载，异常后外层回退。

## 待补证与优化方向

缺少逐词候选，尚未本地重放真实失败或进行声学验证，不声称根因已完整复现。需同事内部任务目录 job_request_81be4d4a6dd223d36a766bdf，保留 timing、scoped-repair、repair-execution、alignment checkpoint 及 source 文件。

优先验证缺失词是否被邻接锚点吞占、局部音频与文本边界是否配对正确；修复应依赖真实声学证据，不降低整体阈值或硬塞时间。局部失败不应无区分触发昂贵全篇重跑。加速模型下载/完整性检查需独立可诊断、可恢复。恢复按钮应支持有依据的新策略，避免同一方案反复执行，也不能用无下一步的拦截替代恢复。最终以真实任务及旧案例通过验证，不能用四个旧样本推断普遍可靠性。

## 补充时间候选包后的验证

已收到 timing-candidates.zip，包含候选、检查点、输入、source-document、Batch summary 和 18 段 MP3。上文“缺少缓存”是此前调查阶段的限制，现在已解除。

- replay_mapping.py 通过真实 SubtitlePipeline.build、0.95 阈值及 256 连续未匹配上限，重现最终局部候选的 unavailable_timing_gap，缺失文本为 `looked surprised. "That `，0ms 可用时长。整篇 robust 候选与此前局部候选也复现同一处缺失。
- raw_text/speech_text/alignment_text/subtitle_text 均保留 `He looked surprised.`，Batch summary 第 11 项 contents 同样保留，不支持文本预处理删除此句的解释。
- 截取完整音频 3898–3920 秒，以本地 Whisper base、英语、temperature=0、无原稿提示独立转录；结果从 About the cat 直接到 that we can，未识别出 He looked surprised。该结果支持合成音频漏读的假设，但不能单靠同模型家族 ASR 认定声学事实，尚需听音确认或独立模型交叉验证。未调用云服务。音频片段 fault-context.wav，转录 independent-transcription.json。
- 原自动修复检查点记录 5 轮、30.423 秒；手动修复记录 4 轮、908.672 秒、relocated=true。两个数字仅对应各自恢复执行，不等于完整首次任务耗时。
- 当前确认代码恢复流程无法处理此类持续零间隔缺词，且会昂贵地整篇回退后再次失败。未修改产品源码或重新打包。不要把“强行插入缺词时间”作为修复；如果确认音频漏读，需要将音频/原稿不一致与字幕排版/对齐失败分开处理，并给出明确路径。
