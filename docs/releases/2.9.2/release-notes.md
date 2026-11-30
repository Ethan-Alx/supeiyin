# 速配音 2.9.2 发布说明

发布日期：2026-07-21  
发布级别：受控内测修复版

## 修复内容

- 修复 Windows 中文区域设置下，日文、中文、韩文等 UTF-8 子进程输出被父进程按 GBK 解码而导致本地字幕环境准备或匹配失败的问题。
- 所有受控本地字幕 Python/worker 文本边界显式使用 UTF-8；无法解码的第三方诊断字符会安全替换，不再中断字幕主流程。
- 修复 RTX 4060 因 Torch arch list 没有精确 `sm_89` 而错误退回 CPU 的问题。2.9.2 以真实 CUDA 矩阵内核为最终依据，本机 RTX 4060 已验证进入 CUDA。
- 当前 Torch 2.11.0+cu128 wheel 包含 `sm_120`，为 RTX 5060/Blackwell 提供对应执行路径；每台机器仍会先做真实内核探测，失败时自动回退 CPU。
- GTX 1060 保持安全 CPU 路径，不会因“检测到 NVIDIA 显卡”而强行运行不兼容 CUDA。
- 长音频仅字幕先执行 442-token、fast-mode、流式读取策略；只有原稿 mapping quality 不足时才执行 100-token 保守重试，避免默认重复两遍整段慢任务。
- stable-ts 的音频秒数和总时长现进入任务进度，长音频不再一直显示为 0% 后突然完成。
- 仅字幕任务新增明确类型；活动任务与任务页状态以字幕为主，导入音频显示“已就绪”，不再误导为刚完成语音合成。

## 语言与质量

- 中文、英文、西班牙语、日语、韩语继续共享原稿映射、Publisher、100% canonical coverage 和 SRT 回读硬门禁。
- 2.9.2 没有按字符比例硬切长音频与原稿，以免真实语速漂移造成字幕错位；后续若引入窗口化，必须先有可信粗对齐锚点。

## 验证与发布限制

- Sidecar 全量：`367 passed, 1 skipped`；跳过项为构建后单独执行的冻结 sidecar smoke。
- 五语字幕定向：`73 passed`；FastAPI：`49 passed`；前端：`41 passed`；Ruff 和 Vite production build 通过。
- Playwright CLI 已检查 1366x768、1200x800、1080x720，真实仅字幕任务语义正确且无页面级横向溢出。
- 安装包：`src-tauri/target/release/bundle/nsis/速配音_2.9.2_x64-setup.exe`，71,122,676 字节，SHA256 `59a5d370307cec841e5666e650578dee837d42da706c753d049825cb25143199`。
- 冻结 sidecar smoke：`1 passed`；仓库现有 Chromium E2E：`8 passed`；release consistency、SBOM 和 artifact hash 校验通过。
- RTX 4060 已完成本机真实 CUDA 内核验证；RTX 5060 具备 `sm_120` wheel 与自动化路径证据，但真实 5060 长音频 canary 尚未完成。
- 安装包、sidecar 和 FFmpeg 仍未配置 Authenticode；本版本仍是受控内测，不代表公开分发签名、updater 或 clean VM 门槛已经通过。
