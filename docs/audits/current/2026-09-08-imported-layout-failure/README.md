# 3.1.3 导入时间成功、排版门禁失败的调查

## 已确认根因与修正（取得现场文件后更新）

用户补充 `C:/Users/30869/Desktop/results (2).zip` 与 `C:/Users/30869/Desktop/My_Husband_Collapsed_in_Her_Apartment_Story.txt` 后，已完成真实输入回放。ZIP 内没有 sentence.json，词时间足以完成此任务。

ZIP summary 提取原文 111474 字符，音频 6056208ms，词时间 17992 项，与现场日志完全一致。第 1468 条字幕（2629648–2631660ms，源文范围 48523:48563）被排成 `Trevor replied that family assets were "`，开引号留在上一条末尾。实际 TXT 为 111321 字符，在相同音频位置出现同一错误；两份原文并非字节相同，均单独验证。

**根因：排版候选和局部重排只检查语言配置中的开闭标点集合，没有采用最终校验中识别 ASCII 直引号的规则。局部重排因此能够重新选中原来的非法边界。** 两次局部修正均未改变该处切分，最终门禁拒绝整份字幕。此案例不是前一轮合成样本里的开头省略号问题，也不是缺少词时间、源文对不上音频或 GPU 故障。

修正内容：

- 初次分段、局部重排和双行换行采用最终校验相同的边界判断，避免再次选择已知非法的直引号边界。
- 新的内部 SubtitleLayoutError 保留失败 cue 序号、源文范围和时间范围，仍兼容 ValueError 捕获。布局失败不再标为映射失败，不再为它无理由启动全音频对齐。
- 已有可信时间但布局被拒时保留 provider/trust，并报告 subtitle_layout / layout_boundary；将具体位置写入 first_failure 和 hard_issues，任务详情的门禁字段可以显示该原因。
- 成功复用导入候选时移除不适用的普通 Azure 文件缺失提示。
- 未降低校验阈值、删除原文标点或关闭源文覆盖、时间顺序、SRT 回读门禁。
- 布局版本升为 2，管线升为 3.5.4，使旧布局缓存失效，同时继续复用独立保存的词时间。

## 验证结果

- `replay_field.py`：两份完整源文在旧代码下均失败于同一位置，记录见 field-before.jsonl；修改后均生成 3357 条字幕，源文覆盖 1.0、硬性问题 0，见 field-after.jsonl。
- `minimal-field.json`：现场缩减为 85 字符、13 个词时间，保存为 `sidecar/tests/fixtures/imported-quote-layout.json`。在现有 SubtitleService.generate 入口先运行回归，首次生成和修复入口各失败；新增诊断测试也先失败。修正后 4 项均通过。
- `replay_service.py`：真实 ZIP 音频在临时隔离目录中分别验证首次生成与 relayout_only 修复。包括 SRT 原子发布和回读，耗时分别 **6.960s / 7.095s**，各 3357 条、229979 字节，source_coverage=1，hard_issue_count=0，inference_executed=false。脚本明确禁止调用对齐，并在结束后清除临时副本；未改动用户原包或任务。
- 字幕全部测试、ZIP API 导入、字幕修复响应测试共 **242 passed**，36.82s，见 regression.xml。包含中、英、西、日、韩现有 fixtures。仅有现存 Starlette/httpx 弃用警告。
- Ruff 与 git diff --check 通过。与 3.1.3 构建源码快照比较，已有文件仅 pipeline.py、service.py 及对应两个测试文件发生变化；新增一份小型回归 fixture。受保护 rescue 脚本及其测试哈希未变。

性能数字是本机隔离回放测量，不能视为所有电脑的保证。旧代码 1–2 秒停止在失败门禁，新代码完成发布，不能直接把两者当作同等工作量的性能比较。

**交付状态：按用户要求保留版本号 3.1.3，已完成同版本重打包与发布检查。** 新包字幕管线为 3.5.4，新 Build ID 为 `3.1.3-d9cc9867df6e-20260908T075440621Z`，具体安装包和完整验收见 [重打包记录](../../../releases/3.1.3/rebuild-20260908/README.md)。真实已安装任务库、音频、字幕均未改写，未自动安装。

---

## 以下为取得现场文件前的初步调查记录

现场任务 `job_request_68479067ac03883cd75603a0`（results (2)，111474 字符，6056.2 秒）提供的日志表明，导入词时间已经被选中并标记 trusted，但生成字幕时被 `dangling punctuation or quote` 门禁拒绝。失败层是布局校验；不能据此说 ZIP 缺少 word.json、音频不匹配或 GPU 失败。

初步调查时尚未取得这一任务的实际原文与时间候选，当时没有定位现场触发的具体字符或字幕序号。此限制已由上方真实文件回放解除。

## 已核实的程序行为

1. `sidecar/supeiyin/subtitles/pipeline.py:2349`：只要一条字幕被判定以闭合标点开头或以开放标点结尾，整个 build 抛出 ValueError；报错没有携带 cue 序号、源文位置等定位信息。
2. `sidecar/supeiyin/subtitles/recovery.py:108`：trusted timing + layout_boundary 会选择 relayout_only。虽然计划使用名称 language_aware_relayout_v2，service 并未据此切换不同布局算法，最终仍走同一 SubtitlePipeline/SubtitleLayoutSolver。对确定性布局错误，重新执行可能重复同一失败。
3. `sidecar/supeiyin/subtitles/service.py:937`：document 构建失败且 relayout_only 时，不论是否已有可信时间，统一报 requires complete trusted timing anchors。这把“时间存在但排版被拒”混成“缺少可信时间”。此外行 864 的 Azure word boundary files are unavailable 描述普通 word_paths，在后面成功复用 imported candidate 后仍留在回退原因中，容易误导用户。

## 可重复证据

在仓库根设置 PYTHONPATH=sidecar 后运行：

```powershell
.\sidecar\.venv\Scripts\python.exe -B docs/audits/current/2026-09-08-imported-layout-failure/probe_layout.py
```

结果见 probe-results.json。管线 3.5.3 下，完全匹配的合成词时间输入：

- `...Then she left.`：连续三次报相同 dangling punctuation or quote。
- `Then she left.`：连续三次成功，source_coverage=1。
- `He left the door open (`：连续三次报相同错误。

前两项只改变省略号，证明该门禁也会拒绝合法原文中的开头省略号。第三项说明同一错误还能来自未闭合标点，**报错字符串不足以区分原因**。这些是公共管线的合成复现，不是现场文件回放。

## 现场材料核对

只读打开 `%LOCALAPPDATA%/com.inkforge.supeiyin/sidecar/jobs.db`，未查到该任务 ID。本机 Downloads/results (2) 的 summary 原文为 72685 字符，词边界末端约 4280.8 秒，明显不符合此次日志。不能仅凭同名目录将它当成现场样本。已请求用户提供实际 ZIP 或目录完整路径。

## 初步拟定的修改与验收步骤（已按上方记录实施验证）

1. 用实际源文和候选回放完整 pipeline，捕获具体失败 cue，区分原文固有标点、误切引号和修正失败。
2. 对已验证的具体模式先写公共入口回归，再修布局：保留原文，正确处理省略号和引号归属；不能统一删除标点或关闭门禁。
3. 保留可用词时间；布局修正不应无理由重新运行全音频对齐。修复策略必须实际改变失败的布局处理，不能只换计划名称。
4. 失败诊断区分候选缺失与布局被拒，记录 cue 序号、源文范围和时间范围，保留 timing provider/trust。
5. 实际样本首次生成和修复入口均需验证，同时运行中、英、西、日、韩相关 fixtures；源文覆盖、时间有序、SRT 回读等门禁保留。

初步调查阶段仅新增调查脚本、结果和报告。用户补充真实文件后才实施上方经复现确认的产品修正，随后按明确要求完成 3.1.3 同版本重打包。
