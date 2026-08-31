# 速配音 3.0 发布工程 Runbook

本文件定义 3.0 的可复现发布流程。正式发布不是“在通过测试的源码上再构建一次”，而是先冻结一个已签名候选，再让全部现场证据绑定该候选，最后原样晋升同一批字节。

## 1. 发布前提

正式候选构建机必须具备：

- clean Git 工作树、可解析的候选 commit 与不可复用 build ID；
- 可信 Windows Authenticode 证书及时间戳服务；
- Tauri updater 私钥与对应客户端公钥；
- 已签名的 runtime manifest、可信 runtime 公钥和可用的 HTTPS 镜像；
- 能运行 Rust、Node、uv/Python、NSIS 与签名工具的固定构建环境。

私钥、证书密码、Azure key、SAS 和 token 不得写入仓库、候选目录或诊断包。

## 2. 阶段一：构建并冻结签名候选

在 clean commit 上运行：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\packaging\build_stable_release.ps1
```

脚本必须完成全量门禁、冻结 Sidecar 与 guardian、事务式 NSIS 构建、Authenticode、Tauri updater 签名、SBOM、provenance、候选清单签名和回读验证。成功标志为：

```text
SIGNED_RELEASE_CANDIDATE_READY
```

候选目录至少包含：

- `candidate-manifest.json`；
- `candidate-manifest.json.sig`；
- 安装包及对应 Tauri updater `.sig`；
- 主程序、Sidecar、guardian、FFmpeg、runtime manifest；
- SBOM、provenance、release notes、known limits 和构建身份。

`candidate-manifest.json` 记录除自身及其签名以外的候选文件大小和 SHA-256。签名后不得修改、替换或补写候选目录中的任何文件；需要修改时必须产生新 build ID 并重新开始。

Tauri v2 当前配置使用 NSIS 安装程序本身作为 updater artifact，并为该安装程序生成 `.sig`。只有启用旧版兼容格式时才会生成 `*.nsis.zip`；不要把 v1 形态写死在 3.0 发布脚本中。

## 3. 阶段二：对冻结候选做现场资格验证

现场矩阵中的每条 `field_matrix` 记录必须绑定：

- 候选的 build ID、Git commit、channel；
- `candidate-manifest.json` 的 SHA-256；
- Windows、CPU/GPU/驱动、安全软件、网络/代理；
- 语言、模式/音色系列、时长等级和恢复场景；
- 脱敏诊断包相对路径及其 SHA-256。

诊断包必须真实存在于资格证据目录内，不能是符号链接，哈希必须与记录一致。未知记录类型不能用于凑齐矩阵覆盖。验证命令由晋升脚本统一调用；单独核查时使用：

```powershell
uv run --project sidecar python tools\verify_release_qualification.py `
  --evidence-dir <qualification-directory> `
  --expected-build-id <candidate-build-id> `
  --expected-git-commit <candidate-commit> `
  --expected-candidate-manifest-sha256 <candidate-manifest-sha256>
```

真实 Azure、Win10/11、CPU/GTX 1060/RTX 4060/RTX 5060、安全软件、中英西德日韩六语言长音频、文件占用、断网/代理/睡眠、安装升级回滚和 24 小时门禁均须使用同一候选。模拟测试不能伪装成现场记录。

## 4. 阶段三：原样晋升 stable

现场门禁全部通过后运行：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\packaging\promote_stable_release.ps1 `
  -CandidateDir <signed-candidate-directory> `
  -QualificationDir <qualification-directory> `
  -OutputDir <immutable-stable-directory>
```

晋升脚本会重新验证候选签名、文件清单、clean build identity、资格记录、诊断包和候选清单哈希，然后将候选字节与资格证据复制到临时目录并原子改名。它不会调用 Tauri、Cargo、PyInstaller 或任何构建命令。

成功后不得覆盖 stable 目录。修复任何文件都必须提高版本或 build ID，重新走完整流程。

## 5. 本地开发门禁

日常内部构建至少运行：

```powershell
npm ci
uv sync --project sidecar --python 3.11
npm run test:frontend
uv run --project sidecar pytest sidecar/tests
cargo test --manifest-path src-tauri/Cargo.toml
npm run test:e2e
npm run build
npm run release:check
npm run release:provenance
```

正式候选还必须通过 `npm run release:check:signed`、冻结二进制 smoke、guardian 回滚、安装/升级/修复/卸载及 runtime pack 验证。标准 Python 发布工具一律通过 sidecar 的 uv 环境执行，避免依赖系统 Python 的偶然环境。

## 6. Updater manifest

拿到已签名 NSIS updater artifact、HTTPS 下载地址和 `.sig` 后，生成静态 manifest：

```powershell
uv run --project sidecar python tools\write_tauri_update_manifest.py `
  --url https://updates.example.com/supeiyin/3.0.0/速配音_3.0.0_x64-setup.exe `
  --signature-file .\src-tauri\target\release\bundle\nsis\速配音_3.0.0_x64-setup.exe.sig `
  --bundle .\src-tauri\target\release\bundle\nsis\速配音_3.0.0_x64-setup.exe `
  --output .\docs\latest-3.0.0.json
```

该脚本只生成 manifest，不签名、不上传。URL 必须是最终稳定 HTTPS 地址，且 artifact 的 SHA-256、长度、Tauri 签名和 Authenticode 都必须在候选冻结前验证。

## 7. 无法由源码替代的外部条件

没有可信证书、updater/runtime 密钥、HTTPS 分发地址、真实 Windows/硬件/安全软件机器、真实 Azure 账号和完整 24 小时数据时，只能生成 `internal` 候选，不能标记为 `stable`。不得以自签名证书、临时 localhost URL、伪造诊断包或缩短 soak 时间替代正式门禁。
