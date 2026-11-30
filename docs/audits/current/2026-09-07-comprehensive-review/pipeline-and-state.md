# 字幕调用链、状态及故障传播

当前源码3.0.1，pipeline3.4.1；路径定位以各分报告的准确行号为准。本文件是审查所得事实图，不是新Accepted ADR。

```mermaid
flowchart TD
    I[文件或粘贴输入] --> R[read_document / SourceDocument]
    R --> S[保存原文快照及raw/speech/alignment/subtitle身份]
    S --> C[REST源跨度分块 或 Batch输入映射]
    S --> O[仅字幕导入已有音频]
    C --> A[REST或Batch音频产物与时间候选]
    O --> L[LocalAlignmentRunner]
    A --> T[Azure word boundaries候选]
    A --> L
    L --> W[运行时/模型 → worker策略 → timings与details/runtime]
    W --> B[Timing Broker与timing_trust]
    T --> B
    B --> M[原文canonical映射]
    M --> Y[分段/短cue合并/时间轴优化]
    Y --> Q[质量检查]
    Q --> P[SRT写part/回读/原子发布]
    P --> D[Job/Artifact/候选/尝试持久化]
    D --> U[列表摘要与任务详情/打开产物/恢复计划]
    M --> F[字幕失败诊断/needs_repair]
    Q --> F
    P --> F
    F --> D
    U --> H[复用音频的字幕修复]
    H --> B
    H --> L
```

## 关键真实接口

- `text/ingest.py`读取支持格式，`text/source_document.py:19`保存独立表示及哈希；五例这些文本一致，不能推断所有格式永远一致。
- API仅字幕入口`api/app.py:2026`即保存已有音频路径，不走Azure；`engine/job_manager.py:323`验证音频，`_run_subtitles`调用字幕服务。
- `alignment/runner.py:385`缓存身份含源文、音频内容SHA和pipeline版本；`worker.py:256`的stream/token_step策略是内部切分，“片段1/1”不能代表内部单块推理。
- `subtitles/service.py:651`为本地候选build显式传0.95、最大连续未匹配256；pipeline默认0.98/32，测试若只走默认值并不等同实际服务。
- `pipeline.py:405`映射、`:440`覆盖率、`:449`低置信度异常、`:560`缺失atom插值；`:2115`布局；`:2251`flash拒绝；`:2400`的write_srt回读与发布；`subtitles/publisher.py:88`外层发布服务。
- `engine/job_manager.py:1477`设置字幕needs_repair，`:1500`有音频时Job仍completed；并写入尝试/候选/恢复报告。failure_diagnostics固定none/unknown在`subtitles/service.py:58`，诊断缺失发生在成功元数据组装之前。

## 状态是两类产物加用户意图

```mermaid
stateDiagram-v2
    [*] --> 有音频待字幕: 仅字幕导入或合成音频完成
    有音频待字幕 --> 字幕处理中: generate或rebuild
    字幕处理中 --> 音频与字幕可用: 校验及发布成功
    字幕处理中 --> 音频可用字幕待修复: 映射/布局/发布失败
    字幕处理中 --> 音频可用字幕待修复: 取消字幕处理
    音频可用字幕待修复 --> 字幕处理中: 可执行的恢复计划
```

completed + needs_repair是保留音频的当前契约，不是应直接改成failed的证据。仅字幕任务的用户成果仍失败，需要前端用“字幕待修复”准确表达。取消恢复的指纹历史判断错误会阻断图中的再次进入（见O-04），是恢复实现缺陷。

REST补跑应只复用精确失败源跨度；Batch模糊创建应先GET协调，再决定PUT。独立音频已可用时，rebuild路径不调用REST/Batch合成runner。隔离复现使用NeverTTS替身验证取消/重建路径，未产生Azure调用。它证明本地路径设计可复用，不证明每份现场音频都完好。

## confidence、门槛与门禁含义

Timing canonical去掉空白及标点等非字母数字字符并处理Unicode规范化，具体由canonical.py维护；以匹配到的source字符位置计分，而不是timing字符作分母。详细规则和偏移见字幕分报告。

Timing Broker的trusted是时间候选结构与密度的检查结果，不能当成最终原文映射或SRT正确性认证。五例candidate均accepted，A/C/D仍不满足映射；B/E仍不满足时间布局。将UI全部写none会隐藏“哪个阶段已成功、哪个阶段拒绝”。应持久化候选结果和最终发布结果两套事实。

0.95是service给本地路径的实现参数，500ms是pipeline直接硬编码值；没有Accepted ADR将它们定义为产品不变契约。当前docs/product/known-limits.md明确把“短闪字幕”列为硬失败，把阅读速度和推荐时长列为warning，但没有定义500ms的定量来源。因此短闪拒绝是已记录的当前行为，不应当作纯风格偏好删除。对于现场2–4ms显然应阻止发布错误字幕；改进重点是先定位和修复局部证据/可行布局，不是关闭验证、整体降低阈值或生成超宽巨型cue。

## 首次失败的证据应保留什么

已有raw input、SourceDocument、timings和provider attempts本次极其有用，应保留。缺少的是失败阶段、来源指纹、实际runtime/策略耗时、canonical缺口范围、两端锚点、cue序号、结构化failure_class及尝试链。发布失败应保留已验证临时文件并只重试发布，当前代码已支持锁定目标的专门路径，不能再将它报告成完全缺失。

一份恢复计划至少需明确：输入/音频/候选身份、何种证据改变、只重排还是局部/全量对齐、缓存处理、成功验收、取消/暂态失败与确定性失败的区别。当前策略名和changed_dimensions文字并不自动证明算法实际改变；没有新证据时反复创建任务可能再次得到相同候选和错误。
