# 速配音仓库整理、磁盘治理与 Git 建设报告

日期：2026-07-15  
范围：`supeiyin-desktop` 及其所在父级 Git 工作区  
性质：只读审计与实施方案；本轮没有删除、移动源码或初始化新 Git 仓库

## 1. 结论

当前问题不是“源码很多”，而是源码、依赖、构建产物、真实测试音频、临时数据库、历史方案和发布证据全部堆在同一个目录。

- 当前目录约 **20,455.8 MB**，共有约 **68,000+ 文件**。
- 真正的前端、后端、测试、配置、文档和设计资料只有约 **3-5 MB**。
- 约 **16,985 MB** 属于可重新生成的构建、依赖和测试缓存。
- `reports/` 约 **3,521 MB**，属于真实测试证据，应移入外部制品库；其中至少 **924.82 MB** 是 SHA-256 完全相同的重复文件。
- `src-tauri/target/` 单独占约 **13,947.8 MB**，是最主要的空间来源。
- `supeiyin-desktop` 目前不是独立 Git 仓库，而是父级 `AI-chat` 仓库中的一个完全未跟踪目录。

整理后的目标：

- 日常源码仓库：约 **5-10 MB**，不包含构建二进制时。
- 保留本地发布暂存：约 **180 MB**。
- 真实音频测试材料：放在仓库外部，通过索引和哈希关联。
- 历史方案保留，但移入归档目录并从默认搜索路径排除。
- 速配音拥有独立 Git 历史、分支、标签和远程仓库。

## 2. Git 现状

### 2.1 当前边界

执行 `git rev-parse --show-toplevel` 得到：

```text
C:/Users/30869/AppData/Roaming/Antigravity/User/AI-chat
```

这说明真正的 Git 根目录是 `AI-chat`，不是 `supeiyin-desktop`。

父仓库现状：

| 项目 | 数值 |
|---|---:|
| 提交数 | 3 |
| 已跟踪文件 | 220 |
| 当前状态入口 | 35 |
| 未跟踪入口 | 29 |
| 已修改入口 | 6 |
| 远程仓库 | 无 |
| `supeiyin-desktop` 状态 | 整个目录未跟踪 |

因此，之前所说的“仓库很脏”并不是指速配音存在大量未提交源码修改，而是：

1. 速配音没有自己的 Git 边界。
2. 父仓库混合了 AutoDL、Gradio、字幕工具、安装包、Office 文档和多个项目。
3. 父仓库的 `.gitignore` 过于宽泛，会忽略 `*.txt`、Office、媒体、压缩包、数据库和 EXE；这些规则不适合作为速配音的项目规则。
4. 由于速配音完全未跟踪，目前没有可靠的版本差异、回退点、责任提交或发布标签。

### 2.2 风险

- 无法准确回答“2.9.0 相比 2.8.1 改了什么”。
- 无法使用 `git bisect` 定位速度或字幕回归。
- 无法判断文件是用户修改、构建生成还是历史残留。
- 清理时缺少 Git 兜底，误删源码后不能恢复。
- 审查工具只能扫描当前目录，无法基于提交范围做增量审查。
- 父级 `.gitignore` 会让重要手册、安装测试材料或发布证据悄悄消失在版本控制之外。

## 3. 磁盘构成

### 3.1 顶层占用

| 路径 | 大小 | 分类 | 建议 |
|---|---:|---|---|
| `src-tauri/target/` | 13,947.8 MB | Rust/Tauri 构建缓存 | 删除并忽略 |
| `reports/` | 3,521.3 MB | 真实测试音频、ZIP、数据库和报告 | 外部归档 |
| `.rust/` | 957.4 MB | 仓库内 Rust 工具链 | 删除；使用用户级 rustup |
| `sidecar/` | 907.2 MB | 源码加多套 venv/uv/pytest 缓存 | 只保留源码、测试和 lockfile |
| `.test-temp/` | 237.8 MB | PyInstaller/pytest 临时文件 | 删除并忽略 |
| `.npm-cache/` | 177.8 MB | npm 缓存 | 删除并忽略 |
| `node_modules/` | 128.3 MB | npm 依赖 | 可删除，按需 `npm ci` |
| `.uv-cache/` | 87.5 MB | Python 包缓存 | 删除并忽略 |
| `build/` | 57.6 MB | PyInstaller 构建中间产物 | 删除并忽略 |
| `packaging/` | 44.3 MB | 脚本加生成的 sidecar EXE | 保留脚本，忽略 EXE 暂存 |
| 各类 `.pytest-tmp*` | 数百 MB | 重复测试目录 | 删除并统一 basetemp |
| `docs/` | 1.1 MB | 文档 | 整理，不以省磁盘为目标 |
| `src/` | 0.29 MB | 前端源码 | 保留并跟踪 |

### 3.2 可重新生成内容

只读分类统计约 **16,985 MB** 可重新生成内容，包括：

- `src-tauri/target/`
- `node_modules/`
- `.rust/`
- 根目录和 sidecar 下的 `.venv*`、`.python/`、`.uv-cache*`
- `.pytest_cache/`、`.pytest-tmp*`、`.test-temp/`
- 名称异常的 `Users30869AppData...pytest-tmp-*`
- `build/`、`dist/`、`output/`、`test-results/`
- `.npm-cache/`、`.ruff_cache/`、`.playwright-cli/`
- Vite、诊断和 PID 日志

这些内容不应进入 Git，也不应作为长期项目资产保留。

### 3.3 发布暂存内容

以下内容是生成物，但当前发布流程仍直接使用，不能在构建链改造前贸然删除：

| 文件 | 大小 | 说明 |
|---|---:|---|
| `packaging/sidecar/supeiyin-sidecar.exe` | 44.29 MB | PyInstaller 输出 |
| `src-tauri/binaries/supeiyin-sidecar-...exe` | 44.29 MB | 上一文件的完全相同副本 |
| `src-tauri/resources/ffmpeg.exe` | 83.58 MB | 从本地运行时复制的 FFmpeg |
| `src-tauri/resources/resource-manifest.json` | 小 | 构建时生成，含文件哈希和源路径 |
| `src-tauri/resources/*.txt` | 小 | 从 `public/*.txt` 复制的手册 |

当前 `prepare_tauri_build.ps1` 已经证明这些内容是 staging，而不是源码。后续应让构建命令每次生成它们，并将 staging 目录加入 `.gitignore`。

## 4. `reports/` 的处理

### 4.1 为什么不能直接全部删除

`reports/` 包含：

- 约 2.91 GB MP3。
- 约 516 MB Azure/任务 ZIP。
- 约 45 MB SQLite 数据库。
- SRT、JSON、日志、截图和真实测试总结。

其中部分材料是 Azure 多语言、REST/Batch 和安装版真实测试的唯一证据。直接删除会失去回归样本和性能基线。

### 4.2 为什么不能放进 Git

- Git 不适合保存不断变化的大型 MP3、ZIP 和数据库。
- 数据库可能包含账号元数据或加密凭据，不能进入远程仓库。
- 大文件会永久膨胀 Git 历史，即使后续删除也不会自动缩小仓库。
- Git LFS 仍会增加存储、带宽和管理成本，不适合作为所有临时运行输出的默认方案。

### 4.3 推荐结构

将真实材料移到仓库外，例如：

```text
C:\Users\30869\Documents\SuPeiYin-TestArtifacts\
  2026-06\
  2026-07\
  releases\
  real-azure-runs\
```

仓库内只保留：

```text
reports/
  README.md
  artifact-index.json
```

索引记录：

- 测试名称、版本、日期。
- 语言、region、voice、REST/Batch 模式。
- 输入字符、生成/下载/字幕耗时。
- 本地或对象存储路径。
- SHA-256。
- 是否脱敏。
- 对应自动化测试或报告链接。

目前报告文件存在 **53 组完全重复文件**，可去重约 **924.82 MB**。外部归档可以采用内容哈希命名、硬链接或去重工具，避免同一 MP3 在 output、job chunks 和 ZIP 解压目录重复保存。

## 5. 文档整理

### 5.1 当前问题

文档只有约 1.1 MB，不会显著占用磁盘。真正的问题是：

- 当前规则、历史计划、审计、真实测试、发布说明和 SBOM 混在 `docs/` 根目录。
- 代理执行 `rg --files docs` 时会同时看到 1,400 行的 v2.9 大方案和大量旧版计划。
- 历史计划中的未实施设计容易被误认为当前架构。
- 多份审计报告可能对同一功能给出不同完成度。

### 5.2 不建议把所有历史文档合成一个大文件

合并成一个巨大 Markdown 虽然减少文件数量，但会导致：

- 搜索结果更模糊。
- 每次读取都加载大量无关历史。
- 无法独立标记某份方案是否被取代。
- Git diff 难以审阅。

正确做法是“短索引 + 分类归档 + 明确状态”。

### 5.3 目标目录

```text
docs/
  README.md                         # 文档地图，只列当前入口
  product/
    user-guide.md
    known-limits.md
    feature-matrix.md
  architecture/
    README.md
  adr/
    README.md
    ADR-NNN-*.md
  roadmap/
    active/
      v2.9-remaining-work.md
  audits/
    current/
      v2.9-second-implementation-audit.md
  releases/
    2.7.1/
    2.7.2/
    ...
    2.9.0/
      release-notes.md
      provenance.json
      sbom.cdx.json
  operations/
    release-engineering-runbook.md
    license-audit.md
  design/
    quiet-studio-concept.png
    system/
  archive/
    README.md
    plans/2026/
    audits/2026/
```

### 5.4 文件分类

**当前入口，保留为权威资料：**

- `AGENTS.md`
- `CONTEXT.md`
- `user-guide.md`
- `known-limits.md`
- `feature-matrix.md`
- `release-engineering-runbook.md`
- `2026-07-15-v2.9-second-implementation-audit-report.md`

**当前路线图：**

- `2026-07-14-v2.9-supeiyin-end-to-end-optimization-plan.md`
- `2026-07-14-v2.9-implementation-audit-and-next-optimization-plan.md`

建议增加一个短的 `v2.9-remaining-work.md`，只保留尚未闭环的 P0-P3 条目；两份长文移入 archive 作为证据。

**历史方案，移入 `docs/archive/plans/2026/`：**

- v1.24、v1.26、v2.5、v2.7、v2.8 的 dated plans。
- `docs/superpowers/plans/` 和旧 runtime 设计。
- 6 月 30 日的 UI/字幕方案。

**历史审计和真实测试总结，移入 `docs/archive/audits/2026/`：**

- v2.4.4 sqta4 报告。
- v2.6.1 release verification。
- v2.7 completion matrix 和 implementation audit。
- 被 7 月 15 日二次审计取代的第一轮 v2.9 审计。

**发布资料：**

- 每个版本的 release notes、provenance 和 SBOM 移入 `docs/releases/<version>/`。
- 根目录新增 `CHANGELOG.md`，只写每个版本的高层变化并链接详细资料。
- 发布脚本的输出路径和验证规则需要同步调整，不能只移动文件。

### 5.5 减少 token 和误读

- `docs/README.md` 只列 5-8 个当前文档入口。
- `AGENTS.md` 禁止默认扫描 `docs/archive/`。
- 增加 `.ignore`：

```gitignore
docs/archive/
reports/
```

ripgrep 默认会跳过归档；需要历史时显式使用 `rg --no-ignore`。

- `.work/` 存放临时 `task_plan.md/findings.md/progress.md` 并加入忽略规则。
- 正式结论写入 dated report 后，清理对应工作文件。

## 6. 可合并的内容

### 6.1 Vite 配置

当前同时存在内容相同的：

- `vite.config.mjs`
- `vite.config.ts`

npm scripts 使用 `.mjs`，`tsconfig.node.json` 检查 `.ts`。建议只保留 `vite.config.ts`，将 npm scripts 改为使用它，消除两个配置逐渐漂移的风险。

### 6.2 手册

手册存在：

- `public/速配音操作手册.txt`，应作为唯一源码。
- `src-tauri/resources/user-manual.txt`，构建生成。
- `src-tauri/resources/速配音操作手册.txt`，构建生成。

只跟踪 `public` 中的源文件，其他两个由构建脚本生成。

### 6.3 Sidecar EXE

两个 44.29 MB sidecar EXE 哈希完全一致。保留构建脚本和校验清单，构建时生成目标文件，不在源码仓库保存两份。

### 6.4 规划工作文件

根目录 `task_plan.md/findings.md/progress.md` 不是产品源码。迁入 `.work/<task>/`，任务完成后仅保留最终报告。

## 7. 不应删除的内容

- `src/`
- `sidecar/supeiyin/`
- `sidecar/tests/` 和小型 fixtures/golden 数据
- `sidecar/pyproject.toml`、`sidecar/uv.lock`
- `src-tauri/src/`、`Cargo.toml`、`Cargo.lock`、Tauri 配置、capabilities、icons、installer hooks
- `tools/`
- `tests/`
- `packaging/*.ps1`、`.spec`、requirements 和 launcher 源码
- `public/` 中的手册源文件
- `version.json`、`package.json`、`package-lock.json`、TypeScript 配置
- `AGENTS.md`、`CONTEXT.md`、ADR 和当前产品文档
- 五语言回归 fixture 和迁移 fixture
- 尚未转存到外部制品库的唯一真实测试材料

## 8. 项目级 `.gitignore` 蓝图

父仓库规则不能复用。独立仓库应采用精确路径规则：

```gitignore
# Node
/node_modules/
/.npm-cache/
/dist/
*.tsbuildinfo

# Python environments and caches
/sidecar/.venv*/
/sidecar/.python/
/sidecar/.uv-cache*/
/.uv-cache/
**/__pycache__/
**/*.py[cod]
/.ruff_cache/
**/.ruff_cache/
/.pytest_cache/
**/.pytest_cache/
/.pytest-tmp*/
**/.pytest-tmp*/
/Users*pytest-tmp*/
/.test-temp/
/.test-cache*/

# Rust and Tauri
/.rust/
/src-tauri/target/

# Generated release staging
/build/
/packaging/sidecar/
/src-tauri/binaries/
/src-tauri/resources/

# Browser and test output
/.playwright-cli/
/playwright-report/
/test-results/
/output/

# Real test artifacts live outside Git
/reports/*
!/reports/README.md
!/reports/artifact-index.json

# Local work memory
/.work/
/task_plan.md
/findings.md
/progress.md

# Runtime data and secrets
.env
.env.*
!.env.example
*.db
*.db-*
*.sqlite
*.sqlite3
*.pem
*.key
*.pfx
*.p12

# Logs and process state
*.log
*.pid
*.tmp

# System/editor
.DS_Store
Thumbs.db
```

不要添加父仓库那种全局 `*.txt`、`*.exe`、`*.jsonl`、`*.docx`、`*.srt` 规则。测试 fixture 或手册可能合法使用这些格式，应按目录控制。

## 9. 如何建立独立 Git 仓库

### 9.1 首选方案：移出 `AI-chat`

推荐目标：

```text
C:\Users\30869\AppData\Roaming\Antigravity\User\supeiyin
```

理由：

- 不受父仓库 `.gitignore` 影响。
- 不形成嵌套 Git。
- Codex、IDE、CI 和 GitHub Desktop 都能清晰识别项目边界。
- `AI-chat` 可以继续保存对话附件和其他一次性工具。

移动前必须：

1. 停止 Vite、sidecar、Tauri、pytest 和安装包构建进程。
2. 备份整个目录或至少备份源码和 reports 索引。
3. 先完成缓存清理，避免移动 20 GB。
4. 搜索构建脚本中的绝对路径；当前主要脚本基于 `$PSScriptRoot`，迁移风险相对可控。
5. 在新路径运行测试后再删除旧目录。

#### 当前 Codex 对话与新路径

当前对话仍然可以通过绝对路径访问新目录；移动后继续本轮工作并不会自动断开。但是当前任务的工作区归属和默认相对路径仍然是 `AI-chat`，因此长期依赖当前对话访问外部目录会有三个问题：

- 新目录中的 `AGENTS.md`、`CONTEXT.md` 和 Git 根目录不一定成为应用自动识别的默认项目上下文。
- 相对路径、终端默认目录和文件搜索仍可能从 `AI-chat` 开始，增加误扫其他项目的概率。
- 项目状态、分支和运行命令需要每次显式指定新目录。

推荐迁移方式：

1. 当前对话负责完成备份、清理、移动、独立 Git 初始化和迁移验证。
2. 在 `AI-chat` 留一个不含源码的 `SUPEIYIN_MOVED.md`，只记录新路径和最新 handoff 文档位置，不保留目录副本或 junction。
3. 在新目录写入 `docs/handoff/current-state.md`，记录版本、分支、已完成工作、未完成问题、测试命令和关键决策。
4. 后续在 Codex 中把 `C:\Users\30869\AppData\Roaming\Antigravity\User\supeiyin` 作为独立项目/工作区打开，并从 handoff 开始新任务。

不建议长期建立 Windows junction 把新目录映射回 `AI-chat`。它虽然能让旧路径继续可见，但容易让递归搜索、Git 边界、缓存清理和 IDE 文件监听产生重复或歧义。

#### Token 影响

移动目录本身不会增加 token。文件只有在被模型读取、搜索结果返回或被自动注入上下文时才消耗 token；20 GB 文件放在磁盘上不等于每次对话都会读取 20 GB。

真正影响 token 的因素是：

- 当前对话已经积累的历史消息和摘要。
- 默认工作区是否包含多个无关项目。
- `AGENTS.md`、`CONTEXT.md` 是否简短并准确。
- 是否频繁广泛搜索 `docs/archive`、reports、构建目录和日志。
- 工具是否返回过大的搜索结果或完整日志。

将速配音设为独立工作区，配合精简的 `AGENTS.md`、`CONTEXT.md`、`.gitignore` 和 `.ignore`，通常会减少后续 token 消耗。新任务只读取当前上下文和必要源码，不需要重新装载本对话的全部历史。当前长对话可用于迁移，迁移完成后应以 handoff 开启独立任务。

### 9.2 可选方案：当前路径建立嵌套仓库

若暂时不移动，可以在当前目录运行独立 `git init`，并在父仓库 `.gitignore` 增加：

```gitignore
/supeiyin-desktop/
```

这样父仓库不会继续报告整个子项目未跟踪。缺点是嵌套仓库更容易在工具和复制操作中被误处理，因此只建议作为过渡。

### 9.3 初始提交顺序

先建立 `.gitignore`，再初始化 Git。不要先 `git add .`。

建议顺序：

```powershell
cd C:\Users\30869\AppData\Roaming\Antigravity\User\supeiyin
git init -b main

git add .gitignore .ignore AGENTS.md CONTEXT.md
git add package.json package-lock.json version.json tsconfig*.json vite.config.ts index.html
git add src sidecar/supeiyin sidecar/tests sidecar/pyproject.toml sidecar/uv.lock
git add src-tauri/src src-tauri/windows src-tauri/capabilities src-tauri/icons
git add src-tauri/Cargo.toml src-tauri/Cargo.lock src-tauri/tauri.conf.json src-tauri/build.rs
git add tools tests packaging public docs design design-system

git status --short
git status --ignored
git diff --cached --stat
```

确认没有 EXE、MP3、ZIP、DB、key、`.env` 和真实账号数据后再提交：

```powershell
git commit -m "chore: establish SuPeiYin 2.9.0 source baseline"
git tag -a v2.9.0-baseline -m "Audited SuPeiYin 2.9.0 baseline"
```

之后创建私有 GitHub/GitLab 仓库并添加 remote。第一次 push 前建议运行 `gitleaks` 或同类 secret scanner。

## 10. 建议实施阶段

### P0：备份和停止进程

- 保存目录清单和 SHA-256 清单。
- 停止开发服务器、sidecar、Tauri、pytest 和打包进程。
- 备份 `reports/` 和当前安装包。

### P1：安全清理，可释放约 17 GB

- 删除 Tauri target、Python/Node/Rust 缓存、测试 basetemp、build/dist 和旧日志。
- 不触碰 reports、源码、fixtures 和发布 staging。
- 清理后运行前后端测试与 release check。

### P2：外部归档 reports，可再移出约 3.5 GB

- 生成 artifact index 和 SHA-256。
- 对数据库和日志脱敏。
- 移至 Documents、外置磁盘或对象存储。
- 仓库中只保留索引和小型 golden fixture。

### P3：文档迁移

- 新增 `docs/README.md`。
- 按 product/roadmap/audits/releases/archive 分类。
- 更新 `AGENTS.md`、`CONTEXT.md` 和发布工具引用。
- 增加 `.ignore` 排除 archive。

### P4：构建暂存治理

- 合并 Vite 配置。
- 将手册和 sidecar/FFmpeg staging 明确为构建输出。
- 构建前下载/复制，构建后可安全清理。
- 干净目录执行一次安装包构建，证明可重现。

### P5：独立 Git 基线

- 移出父目录或建立过渡嵌套仓库。
- 创建项目 `.gitignore`。
- 显式 stage、secret scan、baseline commit、tag。
- 设置私有 remote 和保护分支。

## 11. 后续自动治理

建议新增 `tools/repo_hygiene.py`，默认只做 dry-run：

- 报告各类缓存大小。
- 检测超过保留期的测试输出。
- 检测根目录未知文件。
- 检测 reports 重复哈希。
- 检测 release staging 是否可由 manifest 重建。
- 只有显式 `--apply` 才清理，并输出删除清单。

建议保留策略：

| 内容 | 本地保留 |
|---|---|
| 编译缓存和 pytest basetemp | 测试完成即可清理 |
| Vite/sidecar 日志 | 7 天 |
| Playwright 截图和失败 trace | 14 天 |
| 真实测试 metadata/SRT/report | 长期 |
| 真实测试 MP3/ZIP/DB | 外部归档；本地 14-30 天 |
| 安装包 | 当前版 + 上一稳定版 |
| SBOM/provenance | 跟随每个正式 release 长期保留 |
| `.work/` 规划工作文件 | 最终报告完成后清理 |

## 12. 验收标准

整理完成应满足：

- `git rev-parse --show-toplevel` 指向 `supeiyin-desktop`。
- `git status --short` 在基线提交后为空。
- Git 中没有 MP3、ZIP、DB、账号 key、`.env`、target、venv、node_modules。
- 日常工作目录小于 250 MB；不含发布 staging 时小于 20 MB。
- `docs/README.md` 能在一分钟内说明哪些文档当前有效。
- 默认 `rg` 不扫描 reports、archive、build、target 和 caches。
- 前端、sidecar、Playwright、冻结 smoke 和 release check 通过。
- 干净机器或干净目录能够按文档重建 sidecar、FFmpeg staging 和安装包。
- 当前 2.9.0 baseline 有 tag，后续每次发布有独立 commit/tag/release evidence。

## 13. 最终建议

优先顺序不是先整理文档，而是：

1. 备份真实测试材料。
2. 清理 17 GB 可重建缓存。
3. 将 reports 外部归档。
4. 建立项目级 ignore 和独立 Git。
5. 再迁移文档和改造构建 staging。

这样可以先恢复磁盘和版本控制能力，再进行风险更高的目录移动。整理过程中不应删除任何唯一真实测试样本，也不应在没有独立 Git 基线的情况下大规模重命名源码目录。
