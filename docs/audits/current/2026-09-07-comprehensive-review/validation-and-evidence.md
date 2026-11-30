# 验证记录、证据索引与限制

## 环境与基线

- 分支 `codex/v3.0-reliability-recovery`；commit `d9cc9867df6ef4279c400ba168fa99f03f2d89fe`；源码版本3.0.1，字幕管线3.4.1。
- Windows build10.0.26200，Intel i5-13400F（10核16逻辑线程），物理内存34,206,048,256 B。验证产品使用现有 `sidecar/.venv/Scripts/python.exe` 3.11.15；包清单/JSON整理使用系统Python3.14.4，两者角色分开。Node24.15.0，Vite6.4.3。
- 现场运行时来自timings：RTX5060，CUDA可用且usable，Torch2.11.0+cu128，CUDA12.8，device capability12.0，supported arches含sm_120，runtime_profile=cuda_blackwell。不是本机重新跑模型得到的结果。
- 初始未跟踪2个rescue文件已记录SHA，未执行其脚本/测试，未将它们当发布代码。[baseline.json](baseline.json)是原始快照。

## 测试与静态检查

| 验证 | 结果 | 解释 |
|---|---|---|
| 字幕/text目录 | 141 passed，7.50s | 原文、字幕、五语种及德语fixture；合成输入和假对齐 |
| alignment strategy | 8 passed，0.13s | 模型策略替身，无Torch模型调用 |
| 编排/持久化/恢复/usage/诊断组 | 113 passed，66.56s | 其中subtitles/recovery与前一目录重叠 |
| API/domain/transport/accounts及REST/Batch/scheduler组 | 143 passed，30.19s | Windows named-pipe真实kernel roundtrip，其余隔离服务/DB |
| runtime runner/resource/downloader/FFmpeg/audio | 83 passed | 78项4.25s，audio5项0.95s |
| 后端唯一用例去重 | **474项均已通过** | 以上文件集合`pytest --collect-only`为474；不是488个不同用例，也不是全仓584历史基线 |
| 前端现有测试 | **69 passed**，约0.426s | node --experimental-strip-types --test tests/frontend/*.test.ts |
| TypeScript | exit0 | node_modules/.bin/tsc.cmd --noEmit，不写构建产物 |
| Ruff生产Python目录 | 0 findings | check sidecar/supeiyin sidecar/local_subtitle_aligner --no-cache --output-format json；未lint用户未跟踪rescue |
| release consistency | RELEASE_CONSISTENCY_OK version=3.0.1 | 只读、非strict；不代表安装/签名/制品发布签收 |
| 内置浏览器 | 三尺寸工作台/仅字幕/任务详情检查完成 | mock前端，见frontend-review；未真实创建任务 |

测试副作用审查：选择的测试使用tmp_path、MemoryKeyring、ASGI测试客户端、MockTransport/假Azure、假模型/下载器。环境PYTHONDONTWRITEBYTECODE=1，pytest关闭cacheprovider，basetemp位于独立临时目录。没有运行收费API、全局安装、修改真实DB或清缓存。未跑会重写SBOM/provenance/manifest的release聚合命令；未打包/签名/发布。

已披露非产品失败：两位代理首次pytest因basetemp父目录不存在分别41/98 setup errors，建立目录后同组全过；主审临时TypeScript脚本首次使用Windows路径代替file URL导致ESM加载错误，修正临时脚本后得到了行为证据；一次结果整理的UTF-8编码名拼写错误已纠正。测试组有Starlette关于httpx TestClient的弃用warning，不是本轮产品失败。没有为消除warning升级依赖。

## 复现与主审复核

| 证据编号 | 类型/入口 | 实际结果 | 主审复核 |
|---|---|---|---|
| E-FIELD | 真实导出原文+timings → SubtitlePipeline.build | A/C/D精确mapping错误；B/E精确flash错误 | 主审另跑A，0.380s同0.4515/offset80；核对B/E阶段JSON及源码 |
| E-GAP | 合成缺口→公共build，补齐候选作对照 | 缺失→flash；完整→206cue/confidence1.0 | 亲自执行，同结果 |
| E-DIAG | SubtitleService.generate + 假对齐已成功 + build失败 | accepted候选保留，runtime/details丢失，顶层none/unknown | 亲自执行，同结果 |
| E-REST | public scheduler两周期部分响应失败，真实临时SQLite | worker2次，账本1条/阶段历史1条 | 新独立临时DB亲自执行，同结果 |
| E-BATCH | 假远端直接GET adopt，submit禁止 | submit0、usage0、已adopt | 主审读源码和复现脚本，确认与即时lost-response分支不同 |
| E-CANCEL | public manager.rebuild→cancel→同plan rebuild | InvalidTransition误阻断 | 新独立临时DB亲自执行，同结果 |
| E-QUEUE | public subtitle_worker_slot取消等待者 | 无等待者后queue_position=2 | 亲自执行，同结果；不是信号量死锁 |
| E-AUDIO | 实际合成44字节WAV→validate_audio | 无帧却通过60s | 亲自执行，同结果 |
| E-MEM | 1MiB/64MiB合成WAV，tracemalloc | 峰值1,057,991/67,118,282 B | 亲自复核同分配量；时间0.0074/0.0548s，差异不用于优化百分比 |
| E-RUNTIME | prepare/model/download接口与替身 | 目录参数不一致、取消未收敛 | 主审逐段读源码/最小脚本与JSON；非真实模型/安装实验 |
| E-PERF | worker.assess_alignment合成重复文本 | 5k0.151s、10k0.579s、20k2.516s；100k>30s | 核对源码、输入相等条件、超时与官方复杂度说明；无额外长轮重复 |
| E-UI | public label函数 + mock浏览器 | 异常状态组合文案不区分，但后端正常路径反证；小窗内部横滚 | 主审降级UI-01，UI-02为优化建议 |

没有新增证据时不机械重跑。主审复核既包括独立执行，也包括源码、原始结构证据和上游保护核对，表中明确区分。测试全绿不能证明这些未被断言的故障不存在。

## 交付文件与原始材料映射

| 文件/目录 | 内容 | 敏感边界 |
|---|---|---|
| archive-inventory.json | 原包SHA、成员路径、字节数及安全检查 | 不含素材正文 |
| field-metadata.json | 五案例输入/timing哈希、必要版本/runtime/策略/尝试字段 | 无完整文稿、音频或凭据 |
| evidence-subtitle/ | 五例重放、脱敏trace/map位置、最小对照结果、性能、Service probe | cue只留位置/长度，首次offset只留必要单词；无句段 |
| evidence-orchestration/ | 账本/取消/诊断结果及测试选择 | 全部合成作业，不含真实DB |
| evidence-runtime/ | runtime模拟、合成WAV/内存结果及验证记录 | 不含模型和音频文件 |
| evidence-parent/ 与 parent-replay-A.json | 主审独立复核结果 | 合成数据和脱敏错误字段 |
| reproduction-scripts-index.json | 额外脚本的独立临时目录位置及SHA | 脚本只放临时目录，不新增仓库可执行脚本或现有测试 |
| frontend-status-repro.json | 五种状态的函数输出 | 合成数据 |
| workspace-final.json / evidence-index.json | 最终工作区/原包核验、证据清单哈希 | 无secret |

原始提取目录为 `C:/Users/30869/AppData/Local/Temp/supeiyin-audit-20260907/extracted/`，包含真实文稿和timings，保持本地受控，不作为可随意外传的报告附件。原包可重新安全提取，临时目录清理后不会失去原始来源。额外脚本在同级subtitle-agent、orchestration-agent、runtime-agent、parent-review；报告只保存脱敏结果/索引。

## 尚未覆盖与不能声称的结论

- 没有真实音频，因此未验证音文真实一致性、模型滤前输出、实际99分钟GPU峰值/实时系数、部分音频解码或真实候选生成根因。
- 没有同事安装二进制SHA/构建身份，不能用版本号替代二进制等同性。没有运行安装器、cargo、冻结sidecar、签名/完整制品校验或真实桌面拖放。
- 没有真实Azure canary、账单核对、真实宕机/断电/显存不足/磁盘满注入。当前发现不包括已证实重复收费或高危安全漏洞。
- 前端mock环境证明页面布局与函数行为；不能证明真实账号可用、下载/打开成品成功或后台重连稳定。前端工具首次AX为空不等于产品白屏。
- 没有对未审查的docs/archive进行默认扫描，也未将历史审查缺陷直接当成现存缺陷。当前发布说明的历史全仓结果仅用于背景，不计本轮成绩。
