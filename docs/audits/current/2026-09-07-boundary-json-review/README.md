# 网站 Batch 边界 JSON 与字幕转换专项核验

日期：2026-09-07。用户提供 `C:/Users/30869/Desktop/results` 与 `C:/Users/30869/Downloads/1788785329432.srt`。只读结构化解析、现有字幕公共接口实验与公开网页/官方文档核验；未上传素材、登录、调用收费服务、解码音频、启动模型或修改产品。全部输入复验SHA-256未变，原稿不复制进报告。

## 核心判断

有很高借鉴价值。**本例的快速生成可以完全由“合成时已有时间边界，随后直接格式转换”解释，无须假设独有声学算法。** 这里仍未读取网站后台源码，不能断言其所有字幕路径都只是格式转换。公开页面将音频地址、sentence.json、音频上传列为三个独立入口；本次只分析用户的sentence.json路径。[网站页面](http://new.text-to-speech.cn/getSrt/)

微软官方Batch合成结果定义了 `[nnnn].sentence.json`、`[nnnn].word.json`，通过 `sentenceBoundaryEnabled`、`wordBoundaryEnabled` 请求生成；记录字段 Text、AudioOffset、Duration，时间为毫秒。用户样本的summary、debug和边界文件结构与之相符。不能据文件格式推断网站全部后台实现或拥有何种授权。[官方结果说明](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/batch-synthesis#batch-synthesis-results)、[官方属性](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/batch-synthesis-properties)

## 本地对照证据

summary记录音频时长2922240ms，约48分42秒，MP3为70152671字节。sentence文件926条，word文件9340条。summary中的一个SSML输入经结构化解析只有speak/voice两个元素，提取文本46712字符；不是把一般复杂SSML随意去标签作为原文恢复方案。

用户SRT有926条。与sentence.json逐条比较：文字相同926/926，开始毫秒相同926/926，结束毫秒相同926/926。关系是：

```
SRT文字 = Text
开始时间 = AudioOffset
结束时间 = AudioOffset + Duration
```

在临时目录用独立脚本读取JSON、转换时间格式、写出SRT，五次耗时3.705/3.048/4.586/3.063/4.518毫秒；统一换行和末尾空白后，与用户SRT全文一致。不读取MP3、不推理。该数值为本机小文件转换，不含网站上传、网络、排队、鉴权或浏览器下载，也不代表配音本身只需要几毫秒。

长字幕成因也得到直接证据：926条句边界原样成为926块字幕，没有在长句内部重新分段。最长228字符；132块超过84字符，14块超过10秒，最长14.562秒。84字符和10秒仅为本报告描述统计口径，不冒充统一质量标准。

## 现有 SuPeiYin 已具备什么

当前commit `d9cc9867df6ef4279c400ba168fa99f03f2d89fe` 的 [Batch请求](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/engine/batch_job.py:1028) 已开启wordBoundaryEnabled和sentenceBoundaryEnabled；现有 [SubtitleService](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/subtitles/service.py:383) 解析词边界并经Timing Broker评估，合格时优先使用。因此不能说产品尚未采用“合成顺带取得时间”的思路。

当前 [仅字幕导入API](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/supeiyin/api/app.py:259) 是外部音频/文稿入口。把外部Batch结果包的word/sentence/summary作为可复用候选导入，是值得新增的产品路径；本轮没有实现或修改API。

主代理用现有 `parse_azure_timings→evaluate_timing_trust→SubtitlePipeline.build` 直接验证这份word.json，文稿来自本例summary的SSML文本，duration来自summary，语言en-US。没有mock、monkeypatch或模型调用，也没有用上一轮的性能实验优化。输入解析在build计时之前。

| 指标 | 网站sentence直转SRT | 现有产品词边界+布局build |
|---|---:|---:|
| 字幕数 |926|1455|
| 最大块字符数 |228|48|
| 最长块时长 |14.562秒|3.538秒|
| build结果 | 已有SRT | 成功返回document |
| 映射置信度 / 原文覆盖 | 本轮仅核对canonical文本一致 | 1.0 / 1.0 |
| flash_count | 未用产品门禁重新评估该SRT | 0 |
| 本机耗时 | 直接转换3–5毫秒 | build单次6.296秒 |

现有trust结果trusted，9340锚点，span_ratio=0.9999，无信任拒绝理由。现有build仍提示121块超过行宽/偏好字符指导值、47块超过阅读速度指导值；不能说质量完美。没有执行完整Service产物发布/回读，没有试听或人工时间边界评测，表中成功只表示build成功。

句边界/词边界各自拼接文本与summary原文，在NFKC/casefold、仅保留字母数字后的规范形式完全一致。这不等于全部标点/空白完全保存；原文仍应来自固化SourceDocument。word文件83条duration=0，均不含字母数字；句边界尾比summary时长多8ms，提醒导入需要格式/单位、标点、时长容差和真实媒体身份校验，不能无条件信任JSON或把句时间按字符平均摊给词。

## 推荐借鉴方案

1. **支持导入外部配音结果包。** 读取原文、MP3、word、sentence和summary，并验证其属于同一音频/输入。优先使用词级时间；句级作为段落时间范围和回退信息。所有解析只在本机完成，用户无需再上传文稿。
2. **把保存时间候选作为配音产物的一部分。** 内部Batch已有此基础，完善持久化、导出、输入身份和重启恢复；只有候选缺失或拒绝的范围才进入局部模型对齐。不能因只有MP3的任意旧音频也希望1秒生成，就承诺同样速度。
3. **将时间获取与字幕排版独立计量、独立重试。** 已有合格timing时只做原文映射、布局和质量门禁，换行宽/字号/显示档位不触发重新配音或全文模型推理。
4. **词级时间解决长句分段。** 在词间及标点候选边界选择合适切分点，结合阅读速度、行宽、最短/最长显示时长和停顿。不要照搬“一句一块”，也不要用平均分配时间来伪造精确词边界。

这份样本把“先优化现有候选复用路径”提升为很值得优先实施的方向。具体建议为：外部Batch结果导入 + 仅排版流程 + 上一轮已验证的布局去重。模型后端替换可继续作为缺少或损坏时间候选时的补充路线，不需要先整体换引擎。

## 证据与边界

[数值及输入hash](C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/docs/audits/current/2026-09-07-boundary-json-review/results.json)。临时调查脚本 `C:/Users/30869/AppData/Local/Temp/supeiyin-boundary-review-20260907/analyze.py`，现有Python3.11虚拟环境、`-B`、`PYTHONDONTWRITEBYTECODE=1`；临时direct-conversion.srt只用于与现有SRT等价核对。网页经内置浏览器只读访问；未向网站提交任何本地文件。
