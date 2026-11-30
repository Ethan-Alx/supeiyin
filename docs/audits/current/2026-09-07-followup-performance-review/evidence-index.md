# 第二轮证据索引与验证边界

## 仓库身份和保护范围

`baseline.json` 保存分支、commit、原始Git状态，以及47个保护文件的SHA-256：首轮45个审查文件和用户已有的两份未跟踪subtitle_rescue文件。本轮只新增此目录。最终核对见 `final-integrity.json`；工作脚本仅存TEMP，报告目录不包含新增.py。

## 主要证据

| 文件 | 验证对象与类型 |
|---|---|
| evidence-profile/B-stage.json | B全build各阶段计时，现场原文/时间候选重放 |
| evidence-profile/B-partial-profile.json | 前4000 atoms的分段cProfile，累计时间不可相加 |
| evidence-profile/B-{baseline,both}-{1,2,3}.json | B三次独立进程对照、cue字段hash和同一错误；details时长口径 |
| evidence-profile/E-{baseline,both}-{1,2,3}.json | E三次同类对照；details时长口径 |
| evidence-profile/B-{ascii,cache}-1.json | 分离ASCII快路径与有限缓存的单因素实验 |
| evidence-profile/width-differential.json | 六语言6828次测宽差分；不是完整五语言端到端回归 |
| evidence-main/{B,E}-{baseline,both}-9.json | 主代理另进程复核，使用现场标称时长；同一口径的完整cue哈希一致 |
| evidence-recovery/results.json | Repository启动revision/CAS、公开align_job缓存、FastAPI慢读注入 |
| evidence-recovery/restart-options.json | 真实持久化计划与重启执行实参不一致 |
| evidence-recovery/external-source.json | 外部合成稿修改后，真实导入恢复覆写快照而chunk仍旧 |
| evidence-main/restart-options-main-review.json | 主代理新临时数据库独立复跑，确认参数丢失 |
| evidence-main/external-source-main-review.json | 主代理新临时数据库独立复跑，确认源文快照/块不一致 |
| evidence-main/worker-probe-results.json | 真实Pipeline/adaptive/align_manifest，假模型、假loader；候选丢失、懒加载缺口、99%进度 |
| evidence-main/stable-ts-source.json | GitHub官方仓库archive/commit/license元数据及固定源码hash |
| evidence-main/local-hardware.json | 本机CPU/内存环境，不作为同事电脑GPU性能 |
| temporary-artifacts.json | 临时复现脚本、提取的锁定源码及官方源码副本的路径/hash，未复制脚本入仓库 |

## 性能口径复核

profile-agent从现场timings.json的details读取到B duration_ms=5945140、E=5957060，它们恰与尾timing一致；主代理另用用户现场标称5945500/5957300分别重放。后者B哈希 `a43a70b1f7479e877f05dfcdd0afa2351d150f3bef5e69db9dfffc5e658252d2`，E哈希 `a4396fd6a239b9811d0632755ca0332099cb63e9fef095755898a65e7f230a82`，各自baseline/both完全相同。与profile-agent时长口径之间hash不同，不能跨口径宣称逐字段等价。性能趋势、cue总数、flash范围与错误在两种口径下保持。

硬件i5-13400F、10核16线程；Python 3.11.15、Windows10.0.26200。没有固定CPU频率或亲和性，三次只是工程验证样本，没有P95统计。所有优化仅内存替换，计时至同一拒绝点；未测成功发布、实际模型、下载和GPU。加速并未修复flash。

## 临时复现方法

使用现有 `C:/Users/30869/AppData/Roaming/Antigravity/User/supeiyin/sidecar/.venv/Scripts/python.exe`，设置 `PYTHONDONTWRITEBYTECODE=1`、PYTHONPATH为仓库sidecar，传`-B`。工作根目录：`C:/Users/30869/AppData/Local/Temp/supeiyin-audit-round2-20260907`。

- `profile-agent/compare_build.py B baseline 1`（或E/both/另一编号）：只读现场已解压JSON、执行build、写同目录数字结果；复跑应使用新编号，保留旧结果。
- `main/compare_build_field_duration.py B baseline 9`：主复核副本只改变传入音频时长；用both/E获得对应实验。
- `main/worker_probe.py`：合成文稿、假模型及临时checkpoint，真实worker和Pipeline。再次运行前宜另设全新临时输出目录，避免已有检查点改变首次计数。
- `recovery-agent/probe.py`、`restart-options.py`、`external-source.py`：用新`AUDIT_RECOVERY_ROOT`临时目录隔离SQLite。主代理复核使用当时脚本副本 `main-recovery-check/`，其中ROOT已改成新路径；两项结果与代理一致。故障注入边界及副作用检查见 recovery-review.md。

这些脚本是调查工具，不是可合并生产测试或修复。未调用真实模型和TTS，假音频除明确WAV验证样本外不会解码。额外现有大测试组未重跑，因为产品未修改且首轮已有基线；本轮检查针对新增可证伪机制。

## 外部资料

网络只发送项目名和技术检索词，未上传现场原文、音频、诊断。使用Serper发现资料、官方GitHub/API及官方文档/论文核验，不使用百度额度。研究快照与版本见 projects-review.md 的完整表；没有执行下载的第三方源码、下载模型或安装依赖。

stable-ts官方main：`e312072cc024ae9fceb25b057d7d18524873a02b`；alignment源码SHA-256 `ec17febfae9baf41c4c0776274e830c458a473bd5a7021701b27b2efe08d262e`。锁定2.19.1 wheel提取alignment.py SHA-256 `a5be8e099e018addfd20624021a064d2be230774312582e79e4c97415132e786`，non_whisper/alignment.py SHA-256 `5230ad41c17f600fe370443fa01aa6850bc8be65db791b17e603b1d58cfbb075`。官方main不等同产品锁定版本。

源码许可记录不是模型制品的完整分发许可审计。官方ASR数据不是本产品强对齐速度。没有声学实测证据时不承诺后端替换收益。
