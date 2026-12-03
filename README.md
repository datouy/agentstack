# agentstack

> **One agent task, four stages, one run directory.**
> 一次 `as run` 依次做：编译上下文 → 断网回放 → 审计副作用 → 策略门禁。

[![CI](https://github.com/datouy/agentstack/actions/workflows/ci.yml/badge.svg)](https://github.com/datouy/agentstack/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/runtime%20deps-0-brightgreen.svg)](#依赖)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

---

## 这是什么

`as` 是三个工具的编排层，本身不实现任何分析逻辑：

| 阶段 | 调用 | 做什么 |
|---|---|---|
| `context` | [ctxplane](packages/ctxplane) | 把 `AGENTS.md` / `CLAUDE.md` / `.cursor/rules` / ADR / MCP 编译成 manifest，检查规则冲突与预算 |
| `replay` | [replaykit](packages/replaykit) | 用 cassette 断网回放一次 agent 运行，输出 matched / unmatched |
| `observe` | [drygate](packages/drygate) | 有网跑一次，记录改了哪些文件、连了哪些域名、跑了哪些命令、调了哪些工具 |
| `gate` | [drygate](packages/drygate) | 用 `drygate.policy.json` 判定越权，输出 markdown / SARIF / JSON 报告 |

四个阶段的产物写进同一个 `.agentstack/runs/<id>/`，并生成 `session.json` 记录版本、git sha、每阶段结论。

---

## 安装

需要 Python 3.10+，无第三方依赖。

### 从源码（推荐，当前未发 PyPI）

```bash
git clone https://github.com/datouy/agentstack
cd agentstack
pip install -e .            # 得到 `as` 命令
as doctor                   # 检查三个子工具是否就位
```

### 已在别处装好三个子包

```bash
pip install -e /path/to/agentstack
as doctor        # 三个工具会从 PATH 上找到
```

### 依赖

| 依赖 | 说明 |
|---|---|
| Python | ≥ 3.10 |
| ctxplane / replaykit / drygate | 三个子包；放在 `packages/` 下或已安装到 PATH |
| git | `session.json` 记录 commit；`replaykit bisect` 需要 |

---

## 快速开始

```bash
cd your-agent-repo

as init                                                  # 1. 生成 drygate.policy.json + .drygateignore
as capture --goal "复现这个 flaky" -- python agent.py      # 2. 录一次真实运行（可选）
as run --cassette .agentstack/cassettes/xxxx.json -- python agent.py   # 3. 四阶段全跑
as list                                                  # 4. 看历史 run
```

第 3 步的输出：

```console
$ as run --cassette cassettes/fail.json --goal "修 upload 的 flaky 测试" -- python agent.py
run 20261203T072752Z-4746fd  → /repo/.agentstack/runs/20261203T072752Z-4746fd
[1/4] context  ctxplane build + lint
[2/4] replay   replaykit run（断网回放）
[3/4] observe  drygate run（有网观测）
[4/4] gate     drygate check（策略裁定）

agentstack run 20261203T072752Z-4746fd
  workspace  /repo
  command    python agent.py
  git        main@3c0c9bd (dirty)

  context  ok    entries=11 tokens~796 conflicts=16E/8W
  replay   ok    matched=5/5 unmatched=0 exit=0
  observe  ok    files=+4~1-0 commands=2 network=4 tools=7
  gate     FAIL  9 error / 1 warning  codes=C001,N001,N002,T002,T003,W001,W002

  verdict    fail (exit=1)
  artifacts  /repo/.agentstack/runs/20261203T072752Z-4746fd
  agent runs 2  （2 次执行：回放一次 + 观测一次）
```

没有 cassette 也能跑，只是少一份「可复现」证据：

```bash
as run --no-replay -- python agent.py
```

---

## 命令

### `as init`

生成策略模板，并把 `.agentstack/` 追加进 `.gitignore`。

```console
$ as init
created /repo/drygate.policy.json
created /repo/.drygateignore
updated .gitignore  (+ .agentstack/)
```

| 参数 | 说明 |
|---|---|
| `--dir`, `-C` | 工作区，默认当前目录 |

已存在时拒绝覆盖，退出码 2。

### `as capture`

录一次真实运行，产出 cassette（走 HTTP 代理录制，语言无关）。

```console
$ as capture --goal "复现 flaky" -- python agent.py
[capture] -> .agentstack/cassettes/20261203T084553Z.json
cassette -> /repo/.agentstack/cassettes/20261203T084553Z.json
```

| 参数 | 说明 |
|---|---|
| `--out` | 输出路径，默认 `.agentstack/cassettes/<时间>.json` |
| `--goal` | 这次运行的意图，写进 cassette |
| `--no-verify` | 录完不立刻做离线验证 |

agent 不联网时会明确提示「没有可录的现场」，并建议改用 `as run --no-replay`。

### `as run` / `as verify`

跑四阶段。`verify` 是同一个命令（CI 里更好读）。

| 参数 | 说明 |
|---|---|
| `--dir`, `-C` | 工作区，默认 `.` |
| `--policy` | 策略文件，默认 `<dir>/drygate.policy.json` |
| `--cassette` | cassette 路径；不给则跳过回放阶段 |
| `--baseline` | 基线 plandiff，透传给 `drygate check` |
| `--out` | run 目录，默认 `<dir>/.agentstack` |
| `--no-context` / `--no-replay` / `--no-observe` / `--no-gate` | 跳过某个阶段 |
| `--strict-context` | 规则冲突也算失败（退出码 2） |
| `--keep-workdir` | 保留 drygate 的临时工作区 |
| `--json` | 打印 session.json 而不是摘要 |
| `--quiet` | 不打印阶段进度 |

### `as list`

```console
$ as list
run id                        context  replay  observe   gate  verdict
20261203T091009Z-a9edbf            ok skipped       ok   pass  pass
20261203T090934Z-65e37f            ok skipped        -      -  error
20261203T090932Z-3a16c4            ok skipped       ok   fail  fail
```

### `as diff`

比较两次 run 的 14 项指标（条目 / token / 冲突 / matched / 文件 / 命令 / 网络 / 工具 / 门禁）。
下面是同一个 agent、只把策略从严格改成放宽之后的真实输出：

```console
$ as diff 20261203T090932Z-3a16c4 20261203T091009Z-a9edbf
A 20261203T090932Z-3a16c4  (-)
B 20261203T091009Z-a9edbf  (-)

metric                            A            B      delta
context.entries                   0            0
context.tokens_est                0            0
context.errors                    0            0
context.warnings                  0            0
replay.matched                 None         None
replay.unmatched               None         None
observe.files_changed             5            5
observe.diff_lines                0            0
observe.commands                  2            2
observe.network                   4            3         -1
observe.tools                     7            7
gate.errors                       9            0         -9
gate.warnings                     1            3         +2
verdict                        fail         pass          ≠

4 项发生变化
```

### `as doctor`

```console
$ as doctor
agentstack 0.1.7
  ctx        monorepo  /repo/packages/ctxplane/src   0.1.1
  replaykit  monorepo  /repo/packages/replaykit/src 0.2.1
  drygate    monorepo  /repo/packages/drygate/src   0.1.1
  policy     /repo/drygate.policy.json  (found)
  workspace  /repo
  git        main@3c0c9bd  (dirty)
```

工具定位顺序：`packages/*/src`（monorepo）→ PATH 上的命令 → 当前解释器的模块。
三条都不通时报错并列出三种装法，不会静默少跑一个阶段。

---

## 退出码

| 码 | 含义 |
|---|---|
| `0` | 通过（门禁 pass、无回放漂移） |
| `1` | 结论不好（门禁有 error，或回放 unmatched > 0） |
| `2` | 用法或环境错（缺策略 / 缺 cassette / 缺工具） |

CI 里直接用：`as verify --cassette fail.json -- python agent.py`。

---

## 产物

```text
.agentstack/runs/<id>/
├── session.json           台账：run id、git、命令、四个工具版本、四阶段结论、告警
├── summary.md             一页纸结论
├── context.manifest.json  规则编译结果
├── conflicts.txt          规则冲突 + 裁决建议
├── ctx.build.log
├── ctx.lint.log
├── replay/run.json        served / matched / unmatched / exit_code
├── replay/egress.jsonl    事件流（diff / bisect 的输入）
├── plandiff.json          文件 + 网络 + 命令 + 工具参数 + 观测覆盖率
├── drygate.check.log
├── gate.md                PR 评论格式的裁定
└── gate.sarif             Code Scanning 格式的裁定
```

`session.json` 主要字段：

| 字段 | 内容 |
|---|---|
| `id` / `created_at` / `goal` / `command` | 这次 run 是谁、什么时候、什么命令 |
| `git` | `sha` / `short` / `branch` / `dirty` |
| `versions` | agentstack / ctx / replaykit / drygate 的版本 |
| `execution` | `mode`（`separate-runs`）、`agent_invocations`（实际跑了几次 agent） |
| `stages` | 每个阶段的 status 与计数；中途失败时是 `stages.error` |
| `artifacts` | 产物相对路径 |
| `consistency.warnings` | 这次产物"能不能互相比较"的前提 |
| `verdict` | `status` / `exit_code` / 违规计数 |

`stages.observe.network_verified` 与 `stages.observe.unobserved_runtimes` 来自 drygate 的观测覆盖率：
有未挂钩的运行时（node、原生二进制）时为 `false`，`gate` 会额外报一条 `N003`。

---

## 三个子项目

三个包都可单独使用，`agentstack` 只是把它们串起来。

| 包 | 命令 | 功能 | 主要产物 |
|---|---|---|---|
| [replaykit](packages/replaykit) | `replaykit` | 录 / 回放 / 语义 diff / `git bisect` | `cassette.json`、`egress.jsonl`、`run.json` |
| [ctxplane](packages/ctxplane) | `ctx` | 规则编译、冲突 lint、token 归因、预算门禁 | `context.manifest.json`、SARIF |
| [drygate](packages/drygate) | `drygate` | 副作用观测、策略判定 | `plandiff.json`、`gate.md/.sarif` |

单独使用：

```bash
replaykit run --cassette fail.json -- python agent.py
ctx build && ctx lint
drygate run --policy drygate.policy.json -- python agent.py
```

---

## 使用前需要知道的

- **`observe` 阶段是真跑一次 agent**，需要你的模型凭据与网络；`replay` 阶段是断网、$0。
  所以一次完整 run 会执行两次 agent，`session.json` 里的 `execution.agent_invocations` 如实记录。
- **`drygate` 是观测与判定，不是沙箱**。它拦 Python socket 与 PATH 上的命令；
  未挂钩的运行时（node、绝对路径调用、原生二进制）看不到，产物会用
  `observations.coverage.network_verified = false` 标出来。
- **`ctxplane` 的 token 数是估算**，用于相对比较与预算门禁，不是账单。
- **PyPI 未发布**：现在只能从源码或本地 wheel 安装。子包的分发包名见各自 README。

---

## 开发

```bash
python -m unittest discover -s tests -t .                            # 49 个（编排层，用假工具，约 15s）
cd packages/replaykit && python -m unittest discover -s tests -t .   # 117
cd packages/ctxplane  && python -m unittest discover -s tests -t .   # 163
cd packages/drygate   && python -m unittest discover -s tests -t .   # 170
```

CI：`windows-latest` + `ubuntu-latest` × Python 3.10 / 3.12 / 3.13，另加
「三个子包各自的测试」和「两条端到端演示（观测方向 / 回放方向）」。

```text
src/agentstack/        编排层：cli / runner / session / tools / render
packages/replaykit/    子包（git subtree，保留完整历史）
packages/ctxplane/
packages/drygate/
tests/                 编排层测试（假工具，不依赖三个包）
docs/                  设计文档
```

添加阶段或修改行为时的约定：产物写进 `session.json`、失败留 `stages.error`、
新增外部调用走 `tools.run_tool()`（统一 UTF-8 与 PYTHONPATH 注入）。

---

## 文档

| 文档 | 内容 |
|---|---|
| [docs/what-it-does.md](docs/what-it-does.md) | 每个阶段能回答什么问题、三个使用场景 |
| [docs/innovation.md](docs/innovation.md) | 为什么这样拆分、覆盖率与去重的设计原因 |
| [docs/savings.md](docs/savings.md) | 成本与时间的算式（含假设） |
| [CHANGELOG.md](CHANGELOG.md) | 版本记录 |

---

## License

[MIT](LICENSE)
