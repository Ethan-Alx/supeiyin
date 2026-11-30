# 速配音 2.7.3 发布说明

## 重点修复

- 继续落实 `2026-07-04-v2.7-comprehensive-product-architecture-audit.md` 中 P1/P2/P4 项，不只停留在 P0 布局修复。
- Job 增加持久化 `desired_state` 和 `revision`：暂停、取消、重启恢复不再只靠单个状态字段猜测用户意图。
- 进程重启恢复时会保留“当前段完成后暂停 / 取消后续段落”的意图，避免重启后把用户已取消的任务重新排队。
- Batch 能力缓存增加 `checked_at`、`expires_at`、`source`、`last_error_code` 和 `request_id`，并把真实成功缓存为 `live_supported`，避免把静态推断和真实探测混为一谈。
- 任务详情和复制详情加入用户意图与修订号，方便同事反馈时判断任务是否经历过暂停、取消、恢复或重试。
- 工作台表单从 `App.tsx` 拆到 `src/features/workbench/WorkbenchForm.tsx`，降低单文件维护风险，继续推进前端模块化。
- 新增 `docs/v2.7.3-implementation-audit.md`，逐项记录 P0/P1/P2/P4 的执行状态、验证命令和外部阻塞项。

## 发布门禁

- `npm run test:frontend`
- `npm run build`
- `sidecar\.venv\Scripts\python.exe -m pytest`
- `powershell -NoProfile -ExecutionPolicy Bypass -File .\packaging\prepare_tauri_build.ps1`
- `sidecar\.venv\Scripts\python.exe -m pytest sidecar\tests\packaging\test_frozen_smoke.py`
- `npm run tauri build`
- `npm run release:check`
- `npm run release:provenance`

## 已知边界

- 本地仍没有 Windows code signing certificate，因此普通 `release:check` 只把未签名列为 warning；正式分发必须使用 `release:check:signed` 并提供证书。
- Tauri signed updater 仍需要外部 HTTPS 更新地址、`.sig` 文件和 updater public key 配置。本版继续提供 manifest/provenance 工具，不伪装成自动更新已上线。
- Clean VM 安装/升级矩阵必须在实际 Win10/Win11 虚拟机或 CI runner 上执行，本地只能完成构建、冻结包 smoke 和制品一致性检查。
