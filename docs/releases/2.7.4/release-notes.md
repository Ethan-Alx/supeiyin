# 速配音 2.7.4 Release Notes

本版按 `2026-07-04-v2.7-comprehensive-product-architecture-audit.md` 继续完成 P1/P2/P3/P4 项，不只处理 P0 布局问题。

## 修复与优化

- 工作台响应式布局继续收紧：1366、1200、1080 宽度下优先保证稿件、账号、音色、模式和开始按钮可见，参数面板在较窄窗口收敛。
- 任务列表改为分页 API：默认加载活动任务和最近任务，支持继续加载更早历史，避免长列表全量渲染。
- 任务、音频产物、字幕产物写入通过 Coordinator/CAS 管理，减少多线程状态覆盖。
- 账号快照、用量 attempt、音频/字幕 artifact 表进一步落地，旧任务不会因为账号 key/region 后续编辑而失去历史语义。
- 诊断页升级为支持工具：新增 GPU/CUDA、最近任务/分段错误、日志/数据目录入口、Batch 能力缓存清理。
- `App.tsx` 拆分账号页和音色页，降低后续 UI 修改互相污染的风险。
- 发布检查继续校验 `resource-manifest.json` 的大小与 SHA-256；签名和 updater 仍作为外部发布条件，不在本地构建中伪装完成。

## 验证

- 后端测试：`277 passed, 1 skipped`
- 前端测试：`32 passed`
- 前端生产构建：通过

## 仍需外部完成

- 可信 Windows code signing certificate。
- Tauri signed updater 的 HTTPS 发布地址、`.sig` 文件和公钥配置。
- 干净 Win10/Win11 VM 矩阵验证。
