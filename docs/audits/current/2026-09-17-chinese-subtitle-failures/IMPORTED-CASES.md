# 追加两例网站ZIP失败：复现与根因

日期：2026-09-17。按用户要求暂停修复，只读取提供文件、运行隔离诊断脚本，未修改生产源码、安装包或原任务。没有调用收费合成、下载模型或上传文件。

## results (1)：同一中英文分词缺陷，当前版本仍可复现

任务 `job_request_1811a7d908bdfc612d088010`。用户提供原始results (1).zip与诊断包，无任务内部目录。通过当前生产导入入口恢复原稿和18114条词级时间，得到26791字符，与诊断记录相符；规范化文字映射覆盖100%。两次运行SubtitlePipeline.build均复现同一错误：cue966，source10333:10357，2338634:2344574ms。

原文包含：

> 我花了三年时间，把她从A轮到C轮所有做过手脚的账目和融资节点全捋了一遍。温越，你知道她这些年从投资人手里拿了多少钱吗？

中文分词入口在ASCII字母A处调用可吞入汉字的通用词扫描器，把`A轮到C轮所有做过手脚的账目和融资节点全捋了一遍`整体视为一个词（10309:10333）。上一条无法在长度约束内接纳句号，下一条形成`。温越，你知道她这些年从投资人手里拿了多少钱吗？`，触发结束标点位于字幕开头的拒绝规则。与“离婚前夫”的英文标识符吞入中文是同一代码根因。

仅在诊断进程中限制ASCII词扫描边界，保持原文和时间数据完全不变，整篇构建通过：mapping_confidence=1，source_coverage=1，hard_issue_count=0。此对照不是完整多语言修复，也未发布字幕。

诊断包证实同事安装构建为`3.1.5-d9cc9867df6e-20260913T132143485Z`、任务管线3.5.8。当前3.5.9仍可复现，不能把失败仅归因于旧包，不能保证升级现有安装包即解决。

## results (34)：连续零时长词被折叠，异常漏检后时间轴压缩为1毫秒

任务 `job_request_aef280685d1a72f2eb669bdd`。原始results (34).zip包含三个输入；003.zip是对应内部任务副本，原稿46373字符、英语、音频2872392ms、8199个归并后锚点。保存候选的文字映射覆盖100%。两次运行SubtitlePipeline.build均复现short_cue，cue933，source31698:31733，1969949:1969950ms。

原始0001.word.json存在如下连续事件：

- thinking：1969949ms开始，510ms。
- 随后25条事件均在1970460ms开始且Duration=0；其中22条是词，另3条为标点。
- His：1971557ms开始，170ms。

零时长词串为`about a woman who saw a room full of predators and still made sure one of them ate I wanted another morning`。

`group_instant_words`将这一串与前后thinking/His合成一个120字符（规范化97字符）的锚点，范围1969949:1971727ms，仅1778ms。没有限制零时长词串规模，也没有为下游保留足够的异常来源信息。

现有`imported_timing_repair_windows`只识别规范化长度大于120，或长度大于40且每字符不足5ms的锚点。此处97<120、1778>485，故返回空窗口。通用时序结构检查也未拒绝。因此显示trusted，但不代表真实词级时间有效。

排版将一个长锚点切成多条字幕，多条共享同一时间范围；首次`_optimize_timeline`消除重叠时，第二条被压成1ms：

| 内容 | 调整前 | 调整后 |
|---|---|---|
| I kept thinking about a woman who saw | 1968971:1971727 | 1968971:1969949 |
| a room full of predators and still | 1969949:1971727 | 1969949:1969950 |
| made sure one of them ate. | 1969949:1971727 | 1969950:1970450 |

后续合并/重平衡不能同时满足相邻长度和时长约束，最后500ms检查拒绝。故根因不只是最末端“短字幕合并不够”：需要先识别并修正不可信的导入时间，不能仅把35字符强塞进500ms或禁用检查。

任务副本还记录同事已执行修复，06:35:32.222至06:35:33.056 UTC，失败；恢复计划为reuse_trusted_timing、language_aware_relayout_v2。异常被当作纯排版错误，又执行相同算法，与前述同名策略未实际改变布局的缺陷共同导致重复失败。

### 音频核对范围

使用003.zip内音频在1958秒开始切取30秒，以本机已存在base模型独立识别（未提示原稿）。识别结果包含`I kept thinking about a woman who saw a room full of predators and still made sure one of them ate. I wanted another morning.`，支持原时间元数据异常而非直接认定这些词没有发声。ASR只是辅助证据，不等于逐词人工听辨，也不能把它的粗时间当成已验证新字幕。没有重新对齐整篇。

## 修改建议与边界

1. 两个中文标点案例使用同一套脚本边界修正，并验证重音字母、英文撇号和中英西日韩原文保真。
2. 导入时保留连续零时长事件的数量、文字和范围；以词数量/局部时长/同锚点拆分可行性联合识别异常，不只依赖120字符门槛。
3. 这类错误应回到时间修复阶段，使用可信邻近锚点创建有足够上下文的局部音频窗口；如果无法验证音频对应关系，报告具体范围，不伪造均匀分配时间。
4. 时间轴优化不能把一个拥挤的锚点伪装成多条1ms字幕，应输出结构化的不可排版范围给上游恢复。
5. 排版恢复策略必须对应实际不同的操作，不只改变计划名称。

## 证据与复现

- `imported_replay.py` / `imported-replay-evidence.json`：两例各重放两次；第一个单变量分词对照；第二个原始25条零时长事件、缺失窗口、时间压缩前后、修复计划与输入ZIP哈希。
- `imported_audio_probe.py` / `imported-audio-evidence.json`：第二例30秒独立识别，临时音频路径记录在JSON中。

仓库根目录PowerShell：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'sidecar'
$env:PYTHONIOENCODING = 'utf-8'
.\sidecar\.venv\Scripts\python.exe -B docs/audits/current/2026-09-17-chinese-subtitle-failures/imported_replay.py
```

本次结果：两例原错误均稳定复现；中文分词对照通过；英文异常检测返回空窗口。没有交付修复后的生产代码或安装包。
