# Changelog

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Planned
- **一次执行拿两份产物**：把 replaykit 的 egress guard 与 drygate 的 netguard 合成一个
  `sitecustomize`，并让 `Sandbox.env()` 保留上游代理（当前会 `pop` 掉 `HTTP_PROXY`，
  实测会让 drygate 的收录代理收不到任何东西）。落地后 `execution.mode` 会变成 `single-run`。
- `as watch`：一次 run 结束后直接打开 `summary.md` / 浏览器（不做 dashboard）。
- `as import`：从 Langfuse / OTel 导出的 trace 生成 cassette，再进四阶段流水线。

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
