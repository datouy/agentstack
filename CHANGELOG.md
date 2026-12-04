# Changelog

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Planned
- `agentstack watch`：一次 run 结束后直接打开 `summary.md` / 浏览器（不做 dashboard）。
- `agentstack import`：从 Langfuse / OTel 导出的 trace 生成 cassette，再进四阶段流水线。

## [0.3.1] - 2026-12-04

### Fixed
- 门禁失败封闭：`drygate check` 空输出、坏 JSON、错误 schema、缺 Markdown/SARIF 或退出码与
  结论不一致时以环境错误退出，不再把基础设施故障记成 `gate.status=pass`。
- replaykit 的 `require_offline` 断言现在会实际校验 `offline=true`；`--isolate` 工作区复制
  失败会直接中止，不再静默生成缺少文件的副本。
- `ctx gate` 支持显式 `--manifest`，agentstack 会传入本 run 的 manifest；干净仓库不再因为
  默认路径缺少 `context.manifest.json` 而产生错误的 `MANIFEST_DRIFT` 警告。
- 上下文阶段的 `budget_tokens` 改为读取真实 `ctx lint` 预算统计，不再在干净 run 中显示 `null`。
- 上下文缓存键补齐嵌套 `.ctx/repomap.md` 和文件符号链接目标内容，避免规则变化后错误命中旧结果。
- replaykit `--isolate` 遇到符号链接时失败封闭，避免 agent 通过副本内链接修改真实工作区；
  drygate 快照遇到不可读文件时也改为明确失败，不再静默漏报。
- 执行状态与策略状态分开记录：replay 或 observe 中的 agent 非零退出现在是
  `verdict.status=execution`、退出码 1；可重复的 `--allow-exit-code` 才能显式放行。
- `replaykit gate --run-dir` 可直接审计已保存的 `run.json` / `egress.jsonl`。
  `agentstack` 默认执行 replaykit 断言且不重跑 agent；支持
  `<dir>/replaykit.assertions.json` 与 `--assertions`。
- 单次合并网络事件改为保留重复次数，同一 host 的两个不同 URL 和重复请求不再被集合去重。
- `session.json` 新增 `artifact_integrity` 封条，并以同目录临时文件 + `os.replace` 原子写入。
  `agentstack verify-artifacts <run>` 可检测缺失、大小/hash/schema 变化。
- Action 新增 `command-json`，避免空格拆解破坏 argv；上传前扫描 evidence，并暴露
  `artifact-safe`。生成的 PR 评论改为幂等更新。

### Added
- `--context-transcript`：把运行时 transcript 交给 `ctx gate`，区分“仓库声明了哪些规则”与
  “本次运行实际消费了多少 token / 哪些子 agent 超限”。
- 三个子包的 CI 在 Ubuntu 与 Windows 的 Python 3.12 上运行；新增框架接入与 Docker
  replay-only 边界示例。

## [0.3.0] - 2026-12-04

### Changed
- **默认改为单次执行**：`agentstack run --cassette …` 现在只启动一次 agent。
  replaykit 在 drygate 的一次性临时工作区中提供 cassette 回放与语言守卫；drygate 记录
  同一进程树的文件、命令、工具和非 loopback 网络尝试。`session.json` 写
  `execution.mode = "single-run"`、`agent_invocations = 1`，`matched/unmatched` 与
  `plandiff.json` 来自同一次执行。
- replaykit 在嵌套模式下保留 drygate 的收录代理，并复用其 Python 命令钩子，避免两套
  `sitecustomize` 互相覆盖。
- 工作区复制优先尝试 Linux FICLONE / macOS clonefile，再使用最多 8 个 I/O worker 的并行
  普通复制；`replaykit --isolate` 同样优先 reflink。`plandiff.run.workspace_copy` 记录
  策略、耗时、reflink 数、回退复制数和 worker 数。
- 根包依赖下限改为 `agent-replaykit>=0.2.2`、`drygate>=0.1.2`。

### Added
- `--copy-mode auto|reflink|copy`：显式要求 reflink 时，不支持的文件系统会失败，而不是静默回退。
- `--strict-coverage`：`network_verified=false` 时以退出码 1 失败；组合 Action 同步支持该输入。
- 跨 run 上下文缓存：按上下文文件内容哈希、ctxplane 版本和缓存规则版本复用
  manifest/lint；`session.json` 记录命中状态，修改规则后自动失效，`--no-context-cache`
  可强制重扫。
- `agentstack baseline -- python …`：无需正式策略即可观测一次 agent，并在本次 run 目录生成
  建议策略和证据；默认拒绝非 loopback 网络，不创建或覆盖 `drygate.policy.json`。
- `agentstack init --github-actions`：生成包含 SARIF 上传、evidence artifact 和 PR 门禁评论的
  可复制工作流；Action 新增 `gate-markdown` / `gate-sarif` 输出，已有工作流不会被覆盖。
- `agentstack policy suggest --from <run|plandiff>`：从一次观测生成保守的最小权限策略和独立
  evidence 文件。网络覆盖不完整时不授予 host；敏感路径保持拒绝；正式策略永不自动覆盖。
- `scripts/scan_artifacts.py`：artifact 上传前检查私钥、常见 API token 和 cookie，输出只含
  文件与行号，不把匹配值再次写进日志。
- `scripts/benchmark_workspace.py`：1k、10k、100k 文件复制基准，检查临时副本写入后源文件不变。
- `verify_release.py` 现在同时校验 `[all]` 的三个依赖下限与本次构建版本一致。

### Fixed
- `policy suggest` / `baseline` 不再把被拒绝或没有明确 allow 决策的域名误写进
  `allow_hosts`；这些目标仍保留在 evidence 的 withheld hosts 中供人工审阅。
- 单次执行合并 coverage 时，Node guard 已注入会同步更新 `runtimes[].observed` 和 note，
  不再出现 `unobserved_runtimes=[]` 但说明仍写着“存在未挂钩运行时”的矛盾产物。
- 同一秒创建多个 run 时，`agentstack list` 和 run 查找改为按目录修改时间排序，不再让
  随机 run id 后缀决定“最新”。

### Verified
- Windows NTFS，64 字节文件，`auto` / `copy`：1k 约 296 / 304 ms，10k 约 3.11 / 3.14 s，
  100k 约 35.49 / 36.92 s；该卷不支持 reflink，均验证源文件写入隔离。
- 真实 demo：单次执行 `matched=5`、`files_modified=1`、`tools=4`、门禁通过。
- 外部出网 fixture：候选域名被录制并拒绝，agent 没有得到真实网络响应。
- ctxplane demo 的真实上下文缓存：首次 378.75 ms，二次命中 20.90 ms；修改规则后重新 miss，
  结果从 token 796 更新为 800，未返回旧 finding。

## [0.2.0] - 2026-12-04

### Changed
- **发行身份收敛**：PyPI 分发包名改为 `agentstack-run`，CLI 命令改为
  `agentstack`。默认不再安装与 Linux GNU 汇编器冲突的 `as` 命令；短别名改由用户
  在自己的 shell 中显式设置。
- 项目版本、发行名和命令统一为 `0.2.0`，新增版本/tag/CHANGELOG、wheel、sdist、
  资源文件和 console script 的自动校验。
- 根仓库新增 composite Action，可直接调用 `agentstack verify`。
- 发布流程改为从一个权威 monorepo 构建四个包，并验证在仓库外安装完整 wheel。

### Added
- `.github/workflows/release.yml`：构建、检查、GitHub Release 和可选 PyPI
  Trusted Publishing。
- `scripts/verify_release.py`：检查源码版本、tag、CHANGELOG、wheel/sdist、
  `replaykit` 资源文件和 CLI 入口点。
- 安全披露、贡献、支持、兼容性和敏感产物文档，以及 Issue/PR 模板。

## [0.1.2] - 2026-12-03

### Fixed
- 一致性告警自相矛盾：刚 `git init` 还没有提交的仓库，会同时报「有未提交改动」和
  「不是 git 仓库」。现在只有存在 HEAD 之后才谈「脏」，没有提交时只报一次。

## [0.1.1] - 2026-12-03

把「陌生人第一次用」这条路补平：之前必须知道先去跑 `drygate init`、还得自己想办法弄一份 cassette，
现在两条命令就够了。

### Added
- **`as init`**：生成 `drygate.policy.json` + `.drygateignore`（调 `drygate init`），
  并把 `.agentstack/` 追加进 `.gitignore`（只在 git 仓库里做，不动用户已有内容）。
  已存在时拒绝覆盖、退出码 2。输出末尾给出三条可复制的下一步命令。
- **`as capture … -- <cmd>`**：录一次真实运行，默认落到 `.agentstack/cassettes/<时间>.json`；
  录完直接打印下一条 `as run` 命令。agent 不联网时会明确提示"没有可录的现场，改用 `as run --no-replay`"。
- `tests/test_cli.py::InitAndCaptureTests`（7 条）。

### Changed
- **开跑前先校验**：缺策略或缺 cassette 时在跑任何阶段之前就报错（`as init` / `as capture` 提示），
  不再先跑完 context 才发现跑不下去。失败的那次仍会写进 `session.json`（`stages.error` +
  `verdict.status = error` / `exit_code = 2`），供排查。
- `as doctor` 里 pip 安装的来源显示成 `installed (<module>)`，不再是解释器路径。
- `as diff`：一侧没跑某个阶段时标 `n/a`，不再把它算成「变化」。

## [0.1.0] - 2026-12-03

首个版本：把 replaykit / ctxplane / drygate 并成一个 monorepo，并加上编排层。

### Added
- **monorepo 合并**：三个包经 `git subtree` 并入 `packages/`，保留各自提交历史；
  各自仍可独立构建、独立发布、`git subtree split` 拆回。
- **`as run`**：一条命令跑四阶段 `context → replay → observe → gate`，产物落进
  `.agentstack/runs/<id>/`。
- **`as verify`**：同一套流程的 CI 叫法，退出码即门禁结论（0 / 1 / 2）。
- **`session.json`（`agentstack/session@1`）**：run id、git sha/分支/脏标记、命令、
  四个工具的版本、每阶段结论、产物清单、一致性告警。
- **`as doctor`**：三个工具的定位方式（monorepo `packages/*/src` / PATH 命令 / 当前解释器）
  与版本、策略文件、git 状态一次看清。
- **`as diff A B`**：两次 run 的 14 项关键指标对比。
- **`as list`**：历史 run 一览。
- **`summary.md`**：一页纸结论，含"这次不能信什么"。
- 统一错误边界（可预期错误一行话 + `--debug`）与 `--strict-context`。
- `tests/`：41 个测试，用假工具跑编排层（不依赖三个包，约 15s）。

### Changed（对子包的改动，会随 subtree 回到各自仓库）
- `replaykit`：`SKIP_DIRS` 增加 `.agentstack` / `.replaykit` / `.drygate` —— 否则
  `--isolate` 会把编排层的 run 目录复制进隔离工作区，形成副本套副本。
- `drygate`：`BUILTIN_IGNORES` 增加 `.agentstack/` / `.replaykit/` —— 否则快照会把
  编排层自己写的台账算成 agent 的改动。

### Design notes
- **两次执行是刻意的**：回放要断网、观测要有网，塞进一次执行需要合并两套钩子。
  `session.json.execution.mode = "separate-runs"` 如实记录，不假装一次搞定。
- **盲区写进产物**：`observations.coverage` + `N003`；`network` 为空且有未挂钩运行时，
  会显式告警，而不是给一份"看起来干净"的报告。
