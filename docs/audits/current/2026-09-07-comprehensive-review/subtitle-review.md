# 字幕、文本与性能专项审查（2026-09-07）

本报告是只读工程审查，不是修复交付。当前源码标识 3.0.1 / SubtitlePipeline 3.4.1；现场 timings 文件也声明管线 3.4.1。版本字符串一致不构成安装包与工作区逐字节一致的证明，构建身份以主报告为准。没有修改产品、现有测试、依赖或真实任务文件，没有运行未跟踪 `tools/subtitle_rescue.py` 或其测试。

## 结论与边界

五例全部通过真实导出原文和真实时间候选，在当前公开 `SubtitlePipeline.build` 接口精确重现同一错误。A/C/D 失败在原文映射；B/E 通过映射后失败在布局最终校验，尚未到 SRT 写入、回读或原子发布。因此这五例不是已经生成 SRT 后被前端隐藏，也没有证据指向发布文件锁。

A/C/D 的候选文本明显不足：即便把每个候选字符完美匹配，覆盖率上限仍只有约45.21%或65.85%，无法达到95%。这是候选结果已缺失大量原文的直接证据，不等价于音频本身缺失、用户选错音频或模型没有执行。

B/E 的直接传播链已查明：允许插值的连续原文缺口没有足够时间空间，映射产生大量1ms atom；布局多轮合并后仍留下2条/3条短 cue；任一短 cue 触发全局拒绝。无法仅靠降低500ms阈值解决2ms字幕，也不能无证据地把这段文字拉伸到附近音频。

现场包没有音频或模型原始未过滤结果。本报告不能确认模型为何给出缺失锚点、缺失内容是否实际存在于音频，或 A/D 的导出候选是否曾来自另一音频。所需最小补证见后文。

## 调用链与规则来源

| 环节 | 当前源码路径与定位 | 审查结论 |
|---|---|---|
| 原文与派生文本 | `sidecar/supeiyin/text/source_document.py:38` | `raw_text`、`speech_text`、`subtitle_text`、`alignment_text`独立存储，默认同源；五例实际四者均相同。 |
| 字幕原文选择 | `sidecar/supeiyin/subtitles/service.py:744` | 首选 input snapshot 同目录 `source-document.json` 的 subtitle_text，之后才回退 input/subtitle_source/chunks。 |
| 时间候选导入 | `sidecar/supeiyin/subtitles/service.py:301` | Azure 完整候选先评估；force_local 走本地对齐，不由界面 mode=rest 推断合成。 |
| 本地候选 | `sidecar/supeiyin/alignment/worker.py:248`、`:303`、`:545` | 两种自适应策略，日/韩再增加第三种；剔除空词及舍入后 end<=start 的词。缺少原始模型结果，无法知道剔除数量。 |
| Broker | `sidecar/supeiyin/subtitles/timing_trust.py:46`、`timing_broker.py:93` | 检查密度、跨度、重复时间、单调、单锚点规模；accepted只表示此阶段通过，尚未验证字符映射及布局。 |
| 原文映射 | `sidecar/supeiyin/subtitles/pipeline.py:405`、`:435`、`:451` | confidence=匹配成功的唯一 canonical 原文位置数 / canonical 原文总长度；不是音频识别概率，也不是原始输入字符数。 |
| 规范化 | `sidecar/supeiyin/subtitles/canonical.py:30` | timing映射双方 NFKC+casefold，仅保留 Unicode L/N；去除空白、标点及组合标记。原文到 SRT 覆盖则使用 NFC、统一空白且保留标点（`:14`），两种口径不可混用。 |
| 阈值 | `sidecar/supeiyin/subtitles/service.py:651`、`:710` | 本地候选显式95%，最长连续未匹配256，超过64仅映射警告；默认pipeline是98%/32（`pipeline.py:2071`、`:2087`）。95%来自实现参数，没有 Accepted ADR 将它定义为产品契约。 |
| 匹配算法 | `sidecar/supeiyin/subtitles/pipeline.py:592`、`:699` | 唯一6..16字符 gram锚点、单调链、4096窗口内 SequenceMatcher；完全相同文本有快速路径。 |
| 布局 | `sidecar/supeiyin/subtitles/pipeline.py:1986` | 分段→短cue合并→优化时间→扩展阅读时间→标点边界修复→再次优化/合并→最终flash修复→换行。 |
| 质量拒绝 | `sidecar/supeiyin/subtitles/pipeline.py:2251` | 任一cue<500ms抛无结构详情的ValueError。500ms由`:259`常量决定，语言profile的推荐最短时长另有500/900ms。没有查到 Accepted ADR 明定500ms。 |
| 发布 | `sidecar/supeiyin/subtitles/service.py:725`、`publisher.py:120`、`pipeline.py:2400` | build成功才publish；写临时SRT→回读覆盖检查→原子替换。五例均未进入此处。 |
| 失败诊断 | `sidecar/supeiyin/subtitles/service.py:58`、`:329` | 保存候选、attempts、mapping_failure，却未保存已取得的alignment_details/runtime；最终provider统一none/unknown。 |

```mermaid
flowchart LR
  S[原文快照] --> R[独立字幕文本]
  A[已有音频] --> L[本地对齐与候选缓存]
  L --> T[Broker结构可信度]
  T --> M[原文映射95%]
  R --> M
  M -->|A/C/D拒绝| F[SubtitleGenerationError]
  M --> G[插值与布局]
  G -->|B/E残留flash| F
  G --> Q[完整质量验证]
  Q --> P[SRT回读与原子发布]
  F --> N[音频保留 / 字幕needs_repair]
```

## 五个现场案例

错误与置信度用给定音频时长通过公开build重放；B/E又采用结果details中的精确毫秒5945140/5957060进行阶段跟踪，错误、cue数量和短cue位置一致。A/C/D的映射错误与音频时长无关。以下耗时仅指本机已缓存候选的build，不含模型加载和声学对齐。

| 案例 / 任务ID后缀 | 原文字符 / canonical字符 | timing数 / canonical字符 | 公开接口重放 | 时间 | 已知与缺口 |
|---|---:|---:|---|---:|---|
| A `605b422eea961abfdd05d6ca` |109495 / 84514|8175 / 38210|0.4515<0.9500，offset80|0.448s|无布局产物；首缺口canonical80对应原文108..113的`gaze`。候选长度覆盖上限0.452114。缺音频和原始模型结果。|
| B `37c6da69ef1f0eaa5063c740` |107831 / 83750|17621 / 82410|mapping0.984通过；3224cue中2条flash，全局拒绝|17.057s|首次最终短cue seq2111/2112，原文70359..70424。模型结果局部缺字已确认；为何缺字待听音频。|
| C `5b564e8d980505e1bf989dfe` |107831 / 83750|11799 / 55150|0.6585<0.9500，offset707|0.445s|首缺口canonical707对应原文901..907的`Gavin`。候选长度覆盖上限0.658507。与B输入哈希相同，但候选不同；音频并未证明相同。|
| D `99e4b464a299c84e70c92523` |109495 / 84514|8175 / 38210|与A相同精确错误|0.589s|主代理确认A/D输入与timing文件SHA分别完全相同。可确认相同数据重放导致相同错误；不能仅由此断言音频哈希也相同。|
| E `c66780cf955ad4458f98f6b9` |109249 / 84280|17984 / 83221|mapping0.987435通过；3312cue中3条flash，全局拒绝|18.775s|最终seq3093..3095，原文102061..102193；仍需音频核实缺口。|

offset是从零开始的映射canonical位置，不能直接在input.txt第80/707字符取上下文。报告只保留定位必要单词和范围，未附真实原文句段。

五例 results.details 已记录模型执行证据：A/D选 `paragraph_token442_fast`、175.391秒；B选 `paragraph_token100_robust`、254.578秒；C选robust、219.422秒；E选fast、303.906秒。A/D details.duration_ms=3518320，与界面5924200ms不一致；其输出末尾3518320ms也与此一致。B/C/E精确duration分别5945140/5926640/5957060。A/D需要补该次对齐输入manifest、音频哈希及当时文件长度；这是候选覆盖时长不完整的重要线索，不证明当前音频截断。

## SUB-01：局部缺字被插值为不可用时间，最终只报flash（P1）

- **类型 / 适用**：已验证缺陷；当前3.0.1/管线3.4.1；本地候选总体覆盖>=95%、连续缺字<=256，但相邻已匹配锚点时间重叠或相接。
- **用户影响**：近99分钟任务到最后因2或3条短字幕整份失败，用户拿不到字幕，也拿不到准确局部修复窗口。P1依据是直接重现两例主路径故障；拒绝2ms字幕本身保护了正确性，缺陷是更早的可行性检查和可恢复故障表达缺失。
- **源码**：`sidecar/supeiyin/subtitles/service.py:651`允许256/警告64；`pipeline.py:560`起插值，`:568`取左右时间，`:573`计算比例，`:582`将时间强制至少1ms；`:1414`顺次拆开重叠；`:1191`最终flash合并，`:1242`长度限制，`:1338`邻对不足1秒不能重平衡；`:2251`最终拒绝。
- **B现场证据**：raw70211..70458大段缺口，前侧原文`the`及缺口后一个atom都映射到同一候选11463（3891020..3891040ms）；左右锚点实际反向：left.end3891040 > right.start3891020。中间多个atom全部成为3891040..3891041ms。最终seq2111=3891048..3891050（2ms）、2112=3891050..3891053（3ms）。
- **E现场证据**：raw102016..102182缺口位于候选She.end5560580与sent.start5560580之间，时间空间为零；随后仍有另一个局部缺口。最终seq3093=5560582..5560586（4ms）、3094=5560586..5560590（4ms）、3095=5560590..5561040（450ms）。
- **阶段证据 / 证伪**：B初次短cue合并后19条flash→时间优化18→最终修复2；E为11→11→3。换行前后数量与位置不变，错误不是SRT舍入或写入造成；上游已有合并和重平衡，不能误报“未处理flash”。最终相邻合并受显示长度与时长约束，故不能保证局部修好。完整原文timing对照通过。
- **隔离复现**：临时目录的 `minimal_gap.py`使用合成英文、前后可靠文字、中间删去候选且相邻timing相接。公开build返回同一flash错误；恢复这些合成timing后206 cues通过、confidence1.0。该复现可证明机制，不代替现场音频核验。
- **根因置信度**：映射→布局→拒绝链高；模型为何缺候选尚未证实。缺字本身不应直接“容忍”或推导为语速异常。
- **修复设计**：在mapping结果保留连续缺口的source span、左右anchor身份、可用时长及插值可信度；对零/负时间窗口停止伪造1ms，形成可供现有局部对齐恢复使用的结构化错误。先验证该窗确有对应音频，再扩大有限上下文重新对齐并合并基线；仅对有足够时间、无需移动可信锚点的局部布局问题做可行性约束下重排。保留正确性验证，不关闭门禁或统一降阈值。
- **回归 / 风险 / 工作量**：公共Service/Pipeline覆盖零间隙、负间隙、共享单词锚点、256字符边界、重复段落以及五语种；回读无丢字/重复/重叠，未受影响锚点保持稳定。风险为把不存在的语音强行匹配、局部窗错位及边界重排；中等到较大，先做根因型诊断和窗口规划，再做局部修复验证。

## SUB-02：失败路径丢失对齐执行与门禁阶段信息（主审统一P2，归并O-01）

- **类型 / 适用**：已验证缺陷；本地对齐成功返回，但mapping/layout随后失败。
- **源码与触发**：`sidecar/supeiyin/subtitles/service.py:585`、`:586`已取details/runtime；`:329`失败诊断组装遗漏两字段；`:58`最终timing_trust固定none/unknown；`:659`抛异常。成功路径由`publisher.py:165`和`:169`保存两字段。`pipeline.py:2251`仅字符串，没有seq、duration、span、failed_gate。
- **证据**：五例timings文件有真实运行时和alignment_seconds，失败UI却空。公开`SubtitleService.generate`隔离stub返回12.5秒及cpu runtime，映射失败后异常diagnostics两字段均不存在，调用次数1；文件未发布。`evidence-subtitle/service-probe.json`记录返回结构。
- **语义反证**：最终provider none可表达“无候选通过所有门禁”，不直接说明Broker未运行；现有timing_candidates和attempts也没有被全部丢弃。因此准确缺陷是执行事实/最终采用事实未分开表达，以及失败字段遗漏，不能说所有诊断都没保存。Broker accepted随后layout失败也符合其现有阶段语义，但缺少后续gate状态更新导致用户难懂。
- **影响 / 修复**：用户误以为没用GPU或没执行对齐，无法定位局部失败；统一失败结构保留observed provider/runtime/elapsed、候选接受状态、最终采用状态、首个失败gate与局部span。敏感内容只保存最小脱敏上下文，原文另以受控快照定位。
- **验证 / 风险 / 工作量**：Service失败公共接口分别注入mapping、layout、writer及取消；检查已生成信息仍可用，未生成值明确unknown而非0。与编排持久化测试联动；中等，风险为字段兼容、把之前attempt误作当前attempt；置信度高。

## SUB-03：对齐后质量评估仍使用无界全局SequenceMatcher（P2）

- **类型 / 适用**：已测量性能缺陷；worker当前实现，长文/重复文字。不是基于文件长度的风格建议。
- **源码**：`sidecar/supeiyin/alignment/worker.py:203`的公开`assess_alignment`在`:212`全量SequenceMatcher(autojunk=False)，每个策略完成后`:303`执行一次；pipeline已有`:592`有界实现和相同文本快速路径，两层算法重复且性能性质不同。worker独立环境设计不能直接随意导入主sidecar，但不应因此忽略同步规则成本。
- **测量**：Python报告的平台字符串`Windows-10-10.0.26200-SP0`，Python3.11.15，Intel i5-13400F（10核16线程）；单进程perf_counter，从输入就绪到公开函数返回；合成重复英文source与aligned完全一致、无模型及网络。5000字符0.151s、10000字符0.579s、20000字符2.516s；100000字符单独子进程30秒超时，结束的仅是隔离测量进程。pipeline公开map_timings相同100000字符0.196s。见`perf_probe.json`。这是相同输入场景，不是拿输入不相等与相等做不公平比较；但两函数返回不同结构，数值不是承诺可直接获得同等整体加速。
- **解释**：增长趋势与平方复杂度一致。[Python difflib官方文档](https://docs.python.org/3.12/library/difflib.html)说明SequenceMatcher最坏平方时间；测量使用Python3.11.15，文档作为算法性质证据。源码管线注释已经认识到全局matcher的风险，但worker保留了它。
- **反证与边界**：普通短文本测试通过；现场已记录175..304秒是模型+评分总耗时，不能从本测量扣出其评分占比。真实全文build B/E为17..19秒也不能全部归因于该worker函数，因为重放未调用worker。
- **修复设计 / 收益**：先添加相同canonical快速路径；然后统一有界单调匹配的质量语义与独立worker可部署实现，对重复段落进行差分验证。可降低与声学推理无关的等待；不得承诺固定百分比。
- **验证 / 风险 / 工作量**：5k/20k/100k重复、随机、单一数字更改、局部删除、五语种；检查confidence和最长缺口不会因优化变得更宽松。小（相同快速路径）到中等（共享算法）；风险是质量排序变化及策略选择变化。性能结论置信度高，现场耗时归因置信度不足。

## 其他核实与风险，不另凑重复缺陷

1. **A/C/D门禁合理拒绝**：canonical source/timing长度上限已证明95%不可达；不能靠调阈值、重试layout或更换diff算法成功。`worker.py:545`会过滤零/负时长词，音频不匹配、模型零时长结果、声学困难、运行结果截断均是待验证原因。仅保存筛后timings不足以区分，应补每策略输入/输出/过滤字数、首尾时间和最长缺口。
2. **A/D重复结果的含义**：相同原文及相同timing哈希决定相同build结果；两份details亦相同且cache key相同。但checkpoint_reused=false保留在缓存内容中，不足以证明当前请求未使用上层缓存；应由主报告结合runner缓存和任务历史判断重复调用路径。
3. **长任务分块**：runner whole_document分支把整体文本/音频交给模型manifest，worker model.align内部采用stream和token_step。manifest一项和UI1/1不代表模型只执行一个声学长块。现场无未过滤模型分段，无法从单一detail精确重建内部窗口数量。
4. **质量门槛来源**：`quality.py:71`中的阅读速度及短文本长停留均是warning；它与pipeline的500ms硬拒绝是不同规则。不存在Accepted ADR时建议将它们明文区分为结构可用性和阅读偏好，不能因为没有ADR就发布2ms字幕。
5. **覆盖diff长文风险**：`canonical.py:106`在发布失败诊断使用全局SequenceMatcher，且返回完整canonical文本。静态风险：极长且重复文本在已失败时再产生长诊断等待及额外全文副本；本次未触发该分支，不能和已测worker问题混为同一现场根因。建议有界首差异摘要和受控证据快照。
6. **SRT原子性反证**：现有测试覆盖原子写入和回读完整性，141项通过；真实五例尚未进入writer，故不将发布风险作为案例解释。

## 验证记录与覆盖矩阵

全部命令使用仓库`sidecar/.venv/Scripts/python.exe`（3.11.15），进程内设置`PYTHONDONTWRITEBYTECODE=1`。现有测试未调用收费接口；字幕Service测试使用FakeAlignment和tmp_path；文本导入仅写临时合成DOCX/TXT；未运行rescue。额外脚本位于独立临时目录。

| 检查 | 结果与证据 | 范围限制 |
|---|---|---|
| `pytest tests/subtitles tests/text -q -p no:cacheprovider --basetemp <隔离目录>/pytest2` |141 passed in7.50s；`evidence-subtitle/test-baseline.txt`|含中文、英文、西班牙语、日语、韩语及德语现有fixture/语言保护、原文/SRT、Broker/Service/recovery测试；不是实机模型或真实Azure。|
| 首次同组测试 |100 passed /41 setup errors，因隔离basetemp的父目录尚不存在；建目录后完整重跑通过|这是审查命令环境错误，不是产品回归，也未隐藏。|
| `pytest tests/alignment/test_alignment_strategy.py ...` |8 passed in0.13s；`test-alignment.txt`|策略stub及质量评估；未加载Torch/下载模型。|
| 真实五例公开build重放 |5/5同错误；`replay-A.json`至`replay-E.json`|原始导出文件只读；精确定位到mapping/layout；不含声学复现。|
| B/E分阶段包装观察 |`trace-B.json`、`trace-E.json`|只在隔离进程临时包装函数，产品文件没有修改；公开入口build，内部trace作为原因探针。|
| B/E映射归属 |`map-probe-B.json`、`map-probe-E.json`|仅输出source范围和anchor编号/时间/字数，已去除真实句段。|
| 合成缺口负/正对照 |`minimal_gap.py`及`minimal_gap.json`|缺候选同flash，补齐通过；证明机制。|
| Service诊断丢失 |`service_probe.py`及`service-probe.json`|公开Service、stub本地返回；一轮调用，details/runtime未保留，SRT不存在。|
| 长文性能 |`perf_probe.py`及`perf_probe.json`|5k..100k；独立子进程30秒上限；无性能优化百分比推销。|

最小复现重跑（仓库根目录PowerShell）：

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
& sidecar/.venv/Scripts/python.exe 'C:\Users\30869\AppData\Local\Temp\supeiyin-audit-20260907\subtitle-agent\minimal_gap.py'
```

预期当前输出：`missing_adjacent`返回 `subtitle validation failed: flash cue below 500ms`；`complete`通过，206 cues，confidence1.0。额外脚本仅保留在隔离临时目录，其数据全部合成，位置与哈希见 `reproduction-scripts-index.json`。证据索引`evidence-subtitle/index.json`记录文件SHA256；现场包SHA和任务对应关系由主报告统一登记。

## 最小补证与分阶段方向

- **先行取证 / 不实施修复**：A/D提供当次manifest及对应音频文件SHA、实际时长、生成缓存标识；A/C在首缺口和最长缺口处提供本地可听音频窗口及关联原文，B约3891秒、E约5560秒各取带上下文的局部音频；保留原始模型词的start/end（含被过滤项）和每策略质量。材料保持本地，先判断文字是否在音频中。
- **阶段1可靠性（SUB-01）**：定义mapping缺口的时间可行性与局部修复契约；保留正确性门禁、复用已有音频，仅替换验证通过的timing窗口。验收：B/E真实候选可准确定位缺口，不再只抛裸flash；有音频时对局部恢复做听审及结构质量验证；A/C/D不足覆盖必须明确要求音频/输入核对，不能误称修好了。
- **阶段2诊断（SUB-02，归并编排项）**：失败也完整保留运行事实、候选状态、失败gate和局部范围；UI明确“音频已有、字幕需要处理”，修复动作解释会重排还是局部对齐。验收：失败前后详情字段不归零，snapshot与detail同revision不被摘要覆盖。
- **阶段3性能（SUB-03）**：统一评分语义、增加相同输入快速路径并按真实长文测量；先测worker评分耗时再评价模型/硬件替代。验收：固定100k样本评分有明确预算、结果与基线一致，不能通过降低匹配可靠性换速度。
- **架构判断**：当前有公开Service/Pipeline/Publisher及局部窗口接口，已足以建立复现和渐进改进，不支持仅因五例失败就全面重写。优先解决时间缺口可行性、结构化错误和恢复计划贯通；未来模块拆分以减少此故障传播为依据，不以文件长短为依据。

本阶段到报告和证据为止；上述方案均未实施。

