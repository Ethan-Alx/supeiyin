# 速配音 2.9.1 发布说明

发布日期：2026-07-15
发布级别：受控内测修复版

## 修复内容

- 修复 SRT cue 边界位于闭引号或附着标点之前时，回读校验无条件插入空格而误报 coverage 变化的问题。
- Source Mapper、SRT writer 和 readback validator 现在通过同一 canonicalizer 处理 NFC、空白与语言规则；标点不做单侧降级。
- 发布失败保留 `.srt.part`，并在内部 `subtitle_failure.json` 中记录四类 source text、timing source spans、writer/parser cue、完整 canonical diff、首个 Unicode 差异、编辑计数及文本特征分析。
- Azure word boundary 与本地 forced alignment 均通过同一个 Publisher；100% canonical coverage 仍是发布硬门禁。
- 仅字幕恢复始终重新运行 Publisher，不复用已知失败的最终 SRT；恢复报告记录旧失败、新验证、既有音频复用和同 job 用量差分。
- 启动时先返回本地账号和按账号/region/credential revision 隔离的非敏感音色缓存，再在后台执行 Azure voices/list 校验。
- UI 区分“本地数据已加载”“Azure 正在验证”“Azure 已验证”和后台验证失败；慢 region 的迟到响应不能覆盖新选择的账号。
- 支持诊断和诊断包新增数据库、账号、解密、缓存、Azure 健康、voices/list、首个前端 API 的阶段耗时。

## 真实任务恢复

同一 3.2.0 失败批次的 7 个任务已从现有音频和 timing 证据恢复：

- QQK E06-E08：3 个任务复用 Azure word-boundary 文件并执行 relayout-only。
- HHT 06-09：4 个任务复用本地 forced-alignment timing 缓存。
- 结果：7/7 SRT 可由标准 parser 回读，canonical coverage 100%，共 10,892 个 cue；独立标点、英文断词、hard issue 和残留 `.part` 均为 0。
- 恢复报告中的新增用量事件和 Azure 计费字符差分均为 0；恢复路径没有调用 TTS runner。

## 启动耗时证据

- 旧实现会等待 jobs/诊断 Promise barrier；模拟 1.5 秒依赖时，本地账号在 500ms 门槛内仍不可见。真实 voices/list 的 8 秒连接/20 秒读取超时可放大为约 30 秒体验。
- 修复后本机实测：数据库打开 34.1ms、本地账号读取 0.85ms、`/accounts` 24.9ms、缓存读取本体 0.05ms、完整缓存 API 3.31ms、首个 API 服务端响应 1.49ms。

## 验证与发布限制

- Python、前端、字幕、浏览器和发布回归均需在本版本发布记录中通过。
- 安装包：`src-tauri/target/release/bundle/nsis/速配音_2.9.1_x64-setup.exe`。
- 安装包 SHA256：`e7bac95356986d9b2a170e4eb8798a37fcd5379a559a89ef1380706e330ee8d3`。
- 最终验证：Python `363 passed, 1 skipped`，冻结 sidecar/FFmpeg 资源补测 `2 passed`，前端 `39 passed`，Playwright `8 passed`，Ruff 和 release artifact check 通过。
- 安装包和 sidecar 仍未进行 Authenticode 签名；默认 release check 的通过只代表版本、hash、资源和 SBOM 一致，不代表公开分发签名门槛已通过。
