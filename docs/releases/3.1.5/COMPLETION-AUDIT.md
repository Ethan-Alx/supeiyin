# 3.1.5 最终逐项验收复核

日期：2026-09-16。用户目标为汇总方案、实施源码修正、验证并打包3.1.5。目标没有缩减为仅修ZIP。审查方案A1–A20及其回归均纳入本次核对。

用户现已明确确认原稿重复姓名段是文稿错误。原方案从一开始就不承诺任意错稿/损坏音频成功，不得以删字、改稿、编造时间通过发布；因此A12以真实输入核查、错误位置保留、正常长任务通过和异常输入拒绝验收，不能把该错误原稿写成字幕生成成功。此前等待确认和标未完成的记录保存在 `rebuild-20260916-recovery/previous-completion-audit.md`，不是当前状态。

最终构建 `3.1.5-d9cc9867df6e-20260916T093136557Z`；包97,359,363字节，SHA256 `db17c7c777c680794c6332a24b1c115122be055cd865bc0d45d9506408d8bd23`。四项二进制与226项源文件均经最终哈希核对；最终三任务重启恢复、release:check/provenance已通过。方案、源码实施、回归与3.1.5内部包均有证据，阶段目标完成，不推定任意输入或所有同事硬件成功。

## 方案逐项证据

| 项目 | 当前证据 | 结论与范围 |
|---|---|---|
| A1 首次/复用政策一致 | `test_reliability_contract.py::test_successful_local_candidate_relayouts_and_repeats_without_alignment`；服务首次、复用、重排版回归 | 已实施并通过回归 |
| A2 时间有效性参与策略选择 | `test_alignment_strategy.py::test_fast_strategy_continues_after_complete_text_with_collapsed_timestamps` | 已实施；不凭文本齐全接受塌缩时间 |
| A3 长文高频词定位 | `test_long_relocation_retains_common_words_and_sparse_asr_errors`；真实 87 分钟首次通过 | 已实施；真实 104 分钟仍有局部声学问题 |
| A4 无效局部范围 | `test_implausibly_short_seed_window_expands_before_model_execution`；service 成对原文/音频扩展回归 | 已实施 |
| A5 合并冲突恢复 | `test_merge_boundary_conflict_expands_then_preserves_outside_timing`；`test_repair_escapes_drifted_context_with_bounded_final_expansion` | 已实施；不变更窗口外正常时间 |
| A6 较强候选保留 | `test_timing_store.py` 容量淘汰保留更强证据；104 分钟失败实测仍保留较好粗定位候选 | 已实施；保留候选不等于已发布字幕 |
| A7 同条件失败与局部成果复用 | service 的取消/检查点/重复失败/身份变化回归 | 已实施；确定性失败不靠新操作编号绕过预算 |
| A8 部分时间文件 | `test_partial_boundary_files_realign_only_unavailable_chunk` 参数化缺失/坏文件 | 已实施；局部损坏不会直接升级为全音频重算 |
| A9 ZIP 与模型调度分离 | `test_imported_layout_bypasses_busy_model_and_model_jobs_remain_serial`；先前冻结候选 ZIP 三条首次通过；最新用户ZIP直接复用词级成功 | 已实施；这些真实 ZIP 有局部异常锚点，耗时不是纯排版一两秒 |
| A10 布局错误定位 | `test_short_cue_failure_identifies_layout_and_source_range`、service 布局失败保留时间回归 | 已实施；共享测试覆盖中英西日韩 |
| A11 状态与诊断 | 前端与浏览器阶段事实/复制详情回归；冻结结果分别记录映射、质量、发布 | 已实施；不把 trusted 等同发布完成 |
| A12 长音频声学与输入核验 | 用户确认连续33个Zhou/46个Zhu是原稿错误；真实原输入定位拒绝；正常40/87分钟样本通过 | 已核实该案例为错误原稿，按拒绝不可信发布验收；不宣称已修好原稿或异常配音 |
| A13 取消/中断/重启/进度 | 最终冻结三并发中断恢复通过；真实服务 415 条进度无倒退；相关调度/REST/Batch 回归 | 已验证这些场景，不推定所有机器现场行为 |
| A14 后台身份与启动 | Rust 24 项及最终 release desktop lifecycle；借用实例身份保存修正 | 已确认代码路径完成；同事 DLL 权限故障未现场复验 |
| A15 定位加速与自动准备 | 默认 base 固定加速组件；组件故障/低可信输出回退测试；真实托管环境安装、先前冻结87分钟137.454秒、同日中间候选184.110秒 | 已实施并实测；首次环境准备约 23.4 分钟，不能隐藏 |
| A16 环境回滚 | 空/缺失/外部路径移动前拒绝回归；最终冻结 API 返回 409 / runtime_rollback_unavailable 且环境未变 | 已实施并在最终程序验证 |

| A17 修复入口一致性 | JobManager公开预览/执行回归，数据库和旧checkpoint覆盖；包含在908项中 | 相同失败计划预览与执行一致，保留核对位置 |
| A18 可选句级隔离 | HTTP预检/加载、词级仍拒绝越界；最终用户ZIP直接word.json生成 | 句级越界不连带拒绝有效词级数据 |
| A19 发布依赖 | rustls精确0.23.45；Rust24回归及最终release:check | 无新增漏洞豁免 |
| A20 重复全篇修复 | 五种执行证据的公开服务回归；真实180.703s重复对照及3.907s检查点验证 | 完整证据时跳过相同回退；保留早停、临时异常、局部与更好候选的正确语义 |

## 交付物、验证范围和边界

- 方案：`docs/roadmap/active/2026-09-14-subtitle-3.1.5/PLAN.md`；本轮新发现与实测因果：`rebuild-20260916-recovery/FINDINGS.md`；原综合审查与后续审查沿docs/README.md可追溯。
- 最新完整后端908 passed、2个冻结测试独立运行；最终冻结smoke/guardian2 passed。共享字幕中英西日韩fixtures、首次/复用/局部/失败/取消/恢复都在该测试集。没有拿测试条数推算用户成功率。
- 前端74、三分辨率浏览器19、Rust24为相关源码未再变化部分的本日证据；A20只改Python服务和回归，未冒充重新执行所有浏览器验证。
- 最终真实用户ZIP3.750秒，无本地推理；同音频原稿42.438秒。均SRT存在、覆盖1.0、硬错误0、发布通过。87分钟样本184.110秒属同日中间候选，之后A20只影响手动修复回退，不把该实测绑定到新Build ID。
- 104分钟异常原稿第二算法574.922秒停止在27:29–28:29，重复两项算法180.703秒被A20去除；修改后真实检查点重放3.907秒、2轮、full_fallback_already_evaluated=true、拒绝发布。该重放是缓存证据，不能宣称首次匹配3.9秒。
- 内部未签名构建，不等于正式stable或完整同事硬件/杀软矩阵。首次运行环境约23.4分钟属于此前冷安装测量；不与已准备模型的匹配时间混算。
- 本阶段保留原稿、音频、真实任务库和用户未提交修改；不调用收费合成、不上传用户文件、不安装覆盖现有应用。既往共享暂存环境误触发及修正隔离的经过保留于PROGRESS，未隐瞒。
- 高覆盖时首次整篇备选仍可能增加时间；这是保留备选的已知取舍，不用放宽发布门禁消除。没有声称所有输入和电脑都保证成功。

最终门禁日志：`rebuild-20260916-recovery/release-check.log`，版本一致性、npm/Python/Rust漏洞0、SBOM、制品及桌面生命周期均通过；`provenance.json`身份匹配。三任务关闭重启均有完整SRT，见同目录`frozen-restart.json`。无备份回滚被安全拒绝；原环境文件不变。当前没有未结束的验证进程。
