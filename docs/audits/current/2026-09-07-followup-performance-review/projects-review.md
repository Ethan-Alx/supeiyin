# 相关项目实现与迁移价值：强对齐性能专项

检索时间：2026-09-07（Asia/Shanghai）。范围：WhisperX、faster-whisper / CTranslate2、whisper.cpp、Montreal Forced Aligner（MFA）。普通 Serper 搜索发现候选，再阅读官方仓库、官方文档和论文；未上传本地素材，未安装依赖、下载模型或执行第三方代码。这里没有本机声学性能对比结果。

## 适用前提与结论

SuPeiYin 的任务是“现有音频 + 已知原文 → 原文对应时间”，最终文字必须来自 SourceDocument。当前锁定 `stable-ts==2.19.1`、`torch==2.11.0`；worker 使用 `stable_whisper.load_model(...).align(...)`，先 token_step=442 / fast，再 token_step=100 / robust，日/韩还可进入 token_step=25。它不是先重新转写再采用识别文本的 ASR 产品。[本地依赖](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/requirements-local-subtitle-runtime.in)、[worker](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/alignment/worker.py)

**最值得研究的是短段、可信文本跨度、可复用声学特征与有界批处理；其次是给现有 Timing Broker 增加实验性 CTranslate2 或 CTC 时间候选。没有证据支持直接换整套引擎即可获得网络宣传的倍数。** 下列迁移优先级是基于接口与实现的工程判断，不是已批准的产品要求。

| 路线 | 官方实现中与本任务相关的部分 | 可迁移价值 | 不适用或迁移代价 | 建议顺序 |
|---|---|---|---|---|
| CTranslate2 原生 Whisper.align | 接收原文 token 的 batch；音频输入可为 mel 或已 encode 的 features；底层通过 worker pool 执行 | 同一音频窗口在重试中复用编码；长度相近的窗口小批执行；CPU int8 / GPU 混合精度成为待测选项 | 必须实现原文分块、窗口选择、token→原文映射、词时间整合及异常恢复；不能把 faster-whisper.transcribe 换进去就算完成 | 候选后端第一顺位，先短段影子对比 |
| WhisperX 对齐组件 | 语言专用 wav2vec2/CTC emissions + trellis/backtrack；接收已有 start/end/text segments | 可跳过 ASR；作为现有候选失败窗口的第二声学证据 | 仍需要可信粗时间段；当前源码逐段推理，不是对齐阶段天然 batch；每语言模型与词表管理；长段 trellis 内存随 frames×tokens 增长 | 局部失败补充候选 |
| whisper.cpp | 原生 C/C++、量化、多种硬件后端、DTW token timestamps、取消回调等底层设施 | Windows 轻量部署或非 CUDA 硬件专项评估；原生生命周期可供参考 | 已核查公开 header 中未见与 CT2 一样的“给定整段原文直接 align”高级接口；initial_prompt 是上下文提示，不是保证逐字采用原文的契约；需单独验证/实现适配 | 后续硬件覆盖路线，非首轮替换 |
| MFA | 发音词典 + 声学模型；支持 corpus/single-file 对齐及 JSON/CSV/TextGrid；多进程 | OOV 预检、词典可解释性；稳定单说话人、清晰配音的独立对照 | 新增 Kaldi/Conda 运行环境、词典/G2P/语言和模型管理；需要输出映射；不应直接采用其清洗后的文本 | 离线质量对照，暂非默认引擎 |

以上实现依据：[CT2 固定源码](https://github.com/OpenNMT/CTranslate2/blob/d44d2d069eb88c7b7804da864c10c201501cb4a9/python/cpp/whisper.cc#L91-L114)、[CT2 API](https://opennmt.net/CTranslate2/python/ctranslate2.models.Whisper.html#ctranslate2.models.Whisper.align)、[WhisperX 固定对齐源码](https://github.com/m-bain/whisperX/blob/2cfd7b7c5c7bba144954364db747319b50e8232b/whisperx/alignment.py)、[whisper.cpp 固定 header](https://github.com/ggml-org/whisper.cpp/blob/52a939a2a762224e255d366c1182b2af4dd1a032/include/whisper.h)、[MFA 官方对齐工作流](https://montreal-forced-aligner.readthedocs.io/en/latest/user_guide/workflows/alignment.html)。

## 不能照抄项目介绍的三个细节

### 1. WhisperX 对齐当前仍逐段执行，且数字限制的 README 已落后于源码

固定 commit `2cfd7b7…` 的 `alignment.py:214–292` 对 transcript 逐段执行模型，将 emission 搬到 CPU，再构建 trellis；`431–451` 分配 `(frames + 1) × (tokens + 1)` 张量并逐帧迭代。因此，把两小时文稿和两小时音频做成一个 segment，并不能获得 batched ASR 的好处。应先有受控的音频窗口和对应原文跨度。[源码](https://github.com/m-bain/whisperX/blob/2cfd7b7c5c7bba144954364db747319b50e8232b/whisperx/alignment.py#L214-L292)

README 仍举数字、货币词无法对齐的例子；但此 commit 的 `195–198`、`278–287` 已把未知数字、符号或外语字符保留为 wildcard，并用逐帧非 blank 最大分数形成额外列。**不能再将“所有数字必然无时间”写成该快照的事实。** 另一方面，通配符得到时间不证明其对应了真实读法；“2014”应读成哪些音、几个单位，仍须产品的可逆规范化和质量验证处理。这是基于实现的局限推断，未运行声学实验。[未知字符实现](https://github.com/m-bain/whisperX/blob/2cfd7b7c5c7bba144954364db747319b50e8232b/whisperx/alignment.py#L174-L198)、[wildcard emission](https://github.com/m-bain/whisperX/blob/2cfd7b7c5c7bba144954364db747319b50e8232b/whisperx/alignment.py#L278-L289)、[README 限制](https://github.com/m-bain/whisperX#limitations-️)

其默认对齐模型表包含 en/es（torchaudio）、zh/ja/ko（不同 Hugging Face 模型）；这只是已配置语言，不是 SuPeiYin 五语言的质量验收。默认模型、词表与许可证应逐个锁定。[模型表](https://github.com/m-bain/whisperX/blob/2cfd7b7c5c7bba144954364db747319b50e8232b/whisperx/alignment.py#L30-L69)

### 2. CTranslate2 的 align 与 faster-whisper 的 transcribe 是两个不同评估对象

`Whisper.align(features, start_sequence, text_tokens, num_frames)` 允许给定文本 token，且支持批量。`encode()` 的输出可作为输入，意味着相同窗口、相同模型和预处理时，存在复用 encoder 输出的接口基础。对 SuPeiYin 应测“原文条件下的时间候选质量与耗时”，而不是把 ASR 转写吞吐当强对齐指标。[API](https://opennmt.net/CTranslate2/python/ctranslate2.models.Whisper.html#ctranslate2.models.Whisper.align)

CT2 还暴露 worker 数、批次队列长度及 `load_model/unload_model`，可以作为常驻但可释放模型的设计参考。其 Python align 包装层最终等待 futures 返回；支持批次不等于自动具备 SuPeiYin 的取消、检查点和持久化语义。[固定 Python 包装源码](https://github.com/OpenNMT/CTranslate2/blob/d44d2d069eb88c7b7804da864c10c201501cb4a9/python/cpp/whisper.cc#L91-L114)

### 3. MFA 的单说话人与短段设计很贴近配音，但并非零成本切换

MFA 官方建议段落小于 30 秒，并用呼吸/静音处分界。对既有长任务，不能按等比例切文字后就假定它与 VAD 段对应；音频段的文本分配仍需独立证据。[分段建议](https://montreal-forced-aligner.readthedocs.io/en/latest/user_guide/corpus_structure.html#textgrid-format)

`--single_speaker` 让多进程按 utterance 而非 speaker 分配，同时关闭说话人自适应；`align_one` 也跳过一些大语料处理。配音中值得评估这些分工，但开关会改变对齐流程，须比较边界误差。[工作流](https://montreal-forced-aligner.readthedocs.io/en/latest/user_guide/workflows/alignment.html)

词典查找包含大小写/标点规范化，OOV 会产生诊断并可能成为 `<unk>`；可用 G2P 补充。对产品应保留原文，只用其 timing，预检 OOV 后说明缺口。数字、专名、中英混排需按选定词典/模型实际验证。[词典规则](https://montreal-forced-aligner.readthedocs.io/en/latest/user_guide/dictionary.html#text-normalization-and-dictionary-lookup)

## 官方速度数据的正确读法

| 来源 | 实验配置与公布结果 | 可以说明什么 / 不能说明什么 |
|---|---|---|
| faster-whisper README，13 分钟音频转写 | RTX 3070 Ti 8GB、CUDA 12.4、large-v2、beam=5：fp16 非 batch 63s；batch=8 为 17s，显存 4525→6090MB | 批处理有明显吞吐/显存权衡；测的是 ASR，且实现版本为 v1.1.0 等固定旧版本，不能推出本项目 align 快 3.7 倍 |
| 同一 README，CPU 转写 | i7-12700K、8 threads、small、beam=5：faster-whisper int8 非 batch 102s；batch=8 为 51s，RAM 1477→3608MB | 批处理可能通过更多内存换吞吐；不能推断用户当前机器、base 模型、原文强对齐的端到端耗时 |
| WhisperX 2023 论文 Table 1/3 | NVIDIA A40；large-v2，greedy；wav2vec2 BASE_960H；VAD Cut & Merge 30s、batch=32：相对 Whisper 转写速度 11.8×；论文相应表未列 dtype | 有分段及批处理的研究证据；不是本机强对齐、中文配音或冷启动基准。不能把旧论文 11.8×、当前 README 70× realtime 混成同一实验 |
| whisper.cpp 自带 whisper-bench | 官方 README 说明主要运行 encoder；还有另一个可修改的音频 bench.py | encoder 数字不能代表模型加载、解码、DTW、原文映射与字幕发布总耗时 |
| MFA | 此次未找到与本项目相同输入、硬件、模型和质量门槛的官方速度基准 | 不给出替换后提速百分比 |

来源：[faster-whisper 固定 README 的 Benchmark](https://github.com/SYSTRAN/faster-whisper/blob/ed9a06cd89a93e47838f564998a6c09b655d7f43/README.md#benchmark)、[WhisperX 论文 v2](https://arxiv.org/html/2303.00747v2#S3)、[whisper.cpp 基准定义](https://github.com/ggml-org/whisper.cpp/blob/52a939a2a762224e255d366c1182b2af4dd1a032/README.md#benchmarks)。这些材料未充分拆分下载/首次加载/热运行，本产品评估必须自行拆开记录。

## Windows、硬件、首次启动与许可

| 路线 | 实施约束 |
|---|---|
| CTranslate2 / faster-whisper | 官方提供 Windows x64 wheel 和 CPU/CUDA。CT2 安装页仍出现 cuDNN 8，而 faster-whisper README 要求当前 CT2 使用 CUDA 12/cuDNN 9；这是文档差异，应锁定实际 wheel、动态库和显卡组合做干净 Windows 验证。int8 也要观察边界质量与实际 compute_type。当前 `.pt` 模型缓存不能直接当转换模型目录使用。 |
| WhisperX | 当前 README 引导 CUDA 12.8，也支持 CPU 路线。完整 ASR+align 会增加模型装载；本任务只试 align 时不需主动加载 ASR/diarization。多个语言模型的首次下载、缓存完整性和离线探测应分别管理。 |
| whisper.cpp | Windows MSVC/MinGW，支持 CPU、CUDA、Vulkan、OpenVINO 等；后端列在项目中不等于每张显卡都已验证。量化模型及 OpenVINO encoder 为独立制品；OpenVINO 首次运行会编译并缓存设备 blob，冷/热须分开。Apple Core ML/ANE 的宣传性能不适用于当前 Windows 产品。 |
| MFA | 官方主安装路径是 Conda，依赖 Kaldi；Windows 安装有专门路径。现有独立 Python 运行时无法默认复用为 MFA 环境。官方提供普通话/日语入门示例，不等于五语言模型字典已全部验收。3.4 文档正引入 HF 打包格式，后续 CLI 接口有迁移计划，应固定发布版本。 |

来源：[CT2 安装](https://opennmt.net/CTranslate2/installation.html)、[faster-whisper GPU 要求](https://github.com/SYSTRAN/faster-whisper/blob/ed9a06cd89a93e47838f564998a6c09b655d7f43/README.md#gpu)、[WhisperX 安装及用法](https://github.com/m-bain/whisperX#setup-️)、[whisper.cpp 平台/后端/冷启动说明](https://github.com/ggml-org/whisper.cpp/blob/52a939a2a762224e255d366c1182b2af4dd1a032/README.md)、[MFA 安装](https://montreal-forced-aligner.readthedocs.io/en/latest/installation.html)。

所读源码许可证为：WhisperX [BSD-2-Clause](https://github.com/m-bain/whisperX/blob/2cfd7b7c5c7bba144954364db747319b50e8232b/LICENSE)；faster-whisper [MIT](https://github.com/SYSTRAN/faster-whisper/blob/ed9a06cd89a93e47838f564998a6c09b655d7f43/LICENSE)；CTranslate2 [MIT](https://github.com/OpenNMT/CTranslate2/blob/d44d2d069eb88c7b7804da864c10c201501cb4a9/LICENSE)；whisper.cpp [MIT](https://github.com/ggml-org/whisper.cpp/blob/52a939a2a762224e255d366c1182b2af4dd1a032/LICENSE)；MFA [MIT](https://github.com/MontrealCorpusTools/Montreal-Forced-Aligner/blob/d2dc283bd79667e086b1f93050a1855349f63f1f/LICENSE)。这是源码许可识别；具体声学模型、词典、转换权重及依赖仍需逐项记录许可与分发信息，此次没有完成模型制品许可审计。

## 可执行的下一轮比较，不改变原文契约

1. 固定当前 stable-ts 基线、机器、设备、线程数、模型及材料身份。分别记录 runtime/model 冷启动、音频预处理、声学推理、时间提取、映射和发布，不把模型下载并入热性能。
2. 先做“同一可信短窗口 + 同一原文跨度”的 CT2 align 与 WhisperX align 影子比较。保留原音频坐标，批次按时长/token 预算组装；失败只返回候选诊断。
3. 每语言包含自然长文、重复句、数字/日期/金额、英文缩写、专名、静音、跨句边界和混语。既有五案例需真实音频才能声学复验。
4. 报告端到端 P50/P95、峰值 RAM/VRAM、原文覆盖、未对齐长度、边界人工误差及取消恢复成本。batch=1/2/4、CPU int8 与 GPU fp16 作为实验变量；不得在同一比较中同时换模型大小、量化和质量门槛后只归因于框架。
5. 只有质量门槛通过，才考虑将实验提供者接到现有 Timing Broker。先测局部重试是否减少总工作量，再评估常驻模型或批处理是否值得其内存成本。

## 源码快照身份

通过 GitHub 官方 commits API 在检索日解析默认分支，仅用于研究固定链接，不表示这些 HEAD 都是可投产稳定发布。

| 项目 | commit | commit 时间（UTC） |
|---|---|---|
| WhisperX | `2cfd7b7c5c7bba144954364db747319b50e8232b` | 2026-07-13 08:30:07 |
| faster-whisper | `ed9a06cd89a93e47838f564998a6c09b655d7f43` | 2025-11-19 14:40:46 |
| CTranslate2 | `d44d2d069eb88c7b7804da864c10c201501cb4a9` | 2026-08-31 15:43:06 |
| whisper.cpp | `52a939a2a762224e255d366c1182b2af4dd1a032` | 2026-09-04 10:40:00 |
| MFA | `d2dc283bd79667e086b1f93050a1855349f63f1f` | 2026-08-20 00:17:07 |

少量只读源码副本存于 `%TEMP%/supeiyin-audit-round2-20260907/projects-agent/`，没有执行。当前源码核查仅覆盖上述接口及相关实现，不能把“未见高级接口”解释为该项目全部代码绝对不存在某种实现。
