# 速配音 2.7.1 发布说明

## 重点修复

- 工作台布局改为任务输入、预检摘要、活动任务三层结构，核心字段在 1366x768、1200x720 和 1080x680 下优先可见。
- 工作台主表单与参数面板支持可拖拽分栏，窄屏自动上下堆叠，避免“新建任务”被挤到不可用。
- “生成字幕”复选框接入真实后端语义。取消勾选时任务只生成音频，后续仍可点击“仅匹配字幕”补字幕。
- 任务列表默认展示活动任务和最近 50 条历史，支持搜索和状态过滤，避免长列表撑破页面。
- 任务详情复制按钮保持在 sticky toolbar 内，窄面板下不再被长标题挤掉。
- 创建任务、试听、音色列表等 Azure 动作统一以保存账号为执行源；停用或缺失账号会被阻止。
- Batch 能力缓存增加不同状态的 TTL，避免一次 404 或认证失败永久阻止后续重测。
- 诊断页增加本地服务 PID、端口、运行时长、数据库 quick_check/WAL 状态、磁盘余量、日志路径、字幕运行环境和发布资源 manifest 状态。
- 设置页改为真实本地偏好设置，支持刷新间隔、系统通知、任务详情默认展开和 Batch 能力缓存清理。
- 前端任务中心、诊断页、设置页和音色工具函数拆分为独立模块，降低 `App.tsx` 维护风险。
- 发布准备脚本生成 `resource-manifest.json`，记录 sidecar、FFmpeg 和用户手册的大小与 SHA-256。
- 文档明确账号页展示的是本地估算账本，不等同于 Azure 门户账单。
- 新增数据库级 `audio_artifacts` / `subtitle_artifacts` 产物表，并在旧任务启动时自动回填，任务详情、诊断包和 API 都能独立展示音频与字幕状态。
- Batch 成功后会读取 Azure 返回的 `billingDetails`，写入 `provider_reported_chars` 作为官方回报字符参考；本地估算仍保留用于 REST、试听和补段。
- 诊断页增加 Batch 能力缓存、账号额度预警、音频/字幕产物状态统计，便于远程判断失败发生在账号、Batch、音频还是字幕层。
- 任务列表增加搜索/过滤后的“加载更多任务”，避免默认截断 50 条历史后没有入口。

## 发布门禁

- 前端构建：`npm run build`
- 前端测试：`npm run test:frontend`
- 后端测试：`uv run pytest`
- 发布一致性：`python tools/check_release_consistency.py`
- 打包准备：`powershell -NoProfile -ExecutionPolicy Bypass -File .\packaging\prepare_tauri_build.ps1`

## 已知边界

- 当前安装包仍未代码签名，可能被 SmartScreen 或企业安全策略提示。
- Azure 官方账单仍需在 Azure 门户或 Azure Monitor 中核对；软件内只做本地估算。
- JobCoordinator 的全部状态修改入口仍在逐步收敛中；本版已完成产物表和诊断闭环，但代码签名、自动更新、干净 VM 发布矩阵仍属于外部发布工程事项。

