# agentstack

> **Beta 技术预览：一次 agent 任务，四个阶段，一个 run 目录。**
>
> `agentstack` 依次编译上下文、断网回放、观测副作用、执行策略门禁。

[![CI](https://github.com/datouy/agentstack/actions/workflows/ci.yml/badge.svg)](https://github.com/datouy/agentstack/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

## 先读这一段

- 发行名是 **`agentstack-run`**，命令是 **`agentstack`**，Python import 仍是 `agentstack`。
- 默认不会安装与 Linux GNU 汇编器同名的 `as` 命令。需要短别名时由用户主动设置。
- 当前是 Beta。版本、产物 schema 和支持范围见
  [兼容性文档](docs/compatibility.md)。
- `drygate` 是 best-effort 观测与门禁，**不是安全沙箱**。
- cassette、`plandiff.json`、日志和 `.agentstack/` 可能包含敏感内容，上传前必须检查。

## 这是什么

`agentstack` 是三个工具的编排层：

| 阶段 | 调用 | 做什么 |
|---|---|---|
| `context` | [ctxplane](packages/ctxplane) | 把仓库声明的 `AGENTS.md`、`CLAUDE.md`、Cursor rules、ADR、MCP 编译成 manifest，检查规则冲突与预算；提供 transcript 时再审计运行时消费 |
| `replay` | [replaykit](packages/replaykit) | 在唯一一次 agent 执行中提供 cassette 响应、匹配状态和运行时守卫 |
| `observe` | [drygate](packages/drygate) | 观测同一次执行的文件、网络尝试、命令和工具调用 |
| `gate` | [drygate](packages/drygate) | 用 `drygate.policy.json` 判定越权、预算和 schema 漂移 |

`replay` 与 `observe` 共享一次执行和一个临时工作区，四个阶段写进同一个
`.agentstack/runs/<id>/`，并由 `session.json` 记录版本、Git 状态、命令和结论。

## 安装

需要 Python 3.10+。四个包没有第三方运行时依赖。

### 从源码（当前可直接使用）

```bash
git clone https://github.com/datouy/agentstack
cd agentstack
python -m venv .venv
. .venv/bin/activate                 # Windows: .venv\Scripts\Activate.ps1
python -m pip install -e .
agentstack doctor
```

### 从 PyPI

仓库提供完整的发行验证和 Trusted Publishing 工作流。`v0.3.1` 正式发布后使用：

```bash
python -m pip install "agentstack-run[all]"
agentstack --version
```

分发包和命令的对应关系：

| 发行名 | 命令 | 用途 |
|---|---|---|
| `agentstack-run` | `agentstack` | 四阶段编排 |
| `agent-replaykit` | `replaykit` | 录制、回放、语义 diff、bisect |
| `ctxplane` | `ctx` | 上下文编译、冲突 lint、预算 |
| `drygate` | `drygate` | 副作用观测与策略门禁 |

### 可选短别名

短命令默认关闭。你可以在自己的 shell 中主动设置：

```bash
# Bash / Zsh
alias as="agentstack"
```

```powershell
# PowerShell 当前会话
Set-Alias as agentstack
```

## 快速开始

```bash
cd your-agent-repo

agentstack init
agentstack capture --goal "复现这个 flaky" -- python agent.py
agentstack run --cassette .agentstack/cassettes/<id>.json -- python agent.py
agentstack list
```

没有 cassette 时，可以只做一次观测和门禁：

```bash
agentstack run --no-replay -- python agent.py
```

还没有正式策略时，先观测一次并生成建议策略：

```bash
agentstack baseline -- python agent.py
```

独立使用三个子工具：

```bash
replaykit run --cassette fail.json -- python agent.py
ctx build && ctx lint
drygate run --policy drygate.policy.json -- python agent.py
```

## GitHub Actions

根仓库提供 composite action。示例：

```yaml
name: agentstack

on: [pull_request]

permissions:
  contents: read

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: datouy/agentstack@v0.3.1
        with:
          dir: .
          policy: drygate.policy.json
          cassette: .agentstack/cassettes/fail.json
          command-json: '["python", "agent.py"]'
```

Action 会从自身版本安装四个包，不依赖用户先配置 PyPI。`command-json` 接收 JSON 字符串数组，
参数里的空格不需要再由 shell 猜测；旧的 `command` 输入仍作为按空格拆分的兼容路径。其他可用
输入包括 `subcommand`、`baseline`、`no-observe`、`no-gate`、`strict-context`、
`strict-coverage`、`copy-mode`、`quiet` 和 `python-version`。

也可以在项目首次初始化时直接生成工作流，包含 SARIF、evidence artifact 和 PR gate 评论：

```bash
agentstack init --github-actions
```

生成器不会覆盖已有 `.github/workflows/agentstack.yml`。Action 输出
`run-dir`、`gate-markdown`、`gate-sarif` 和 `artifact-safe`。生成的上传与 PR 评论步骤只在
`artifact-safe == 'true'` 时执行。

## 命令

### `agentstack init`

生成 `drygate.policy.json` 和 `.drygateignore`，并在 Git 仓库中把 `.agentstack/` 加进 `.gitignore`。加 `--github-actions` 时还生成 `.github/workflows/agentstack.yml`。已存在的文件不会被覆盖。

```console
$ agentstack init
created /repo/drygate.policy.json
created /repo/.drygateignore
updated .gitignore  (+ .agentstack/)
```

### `agentstack capture`

通过 HTTP 代理录制一次真实运行。

```console
$ agentstack capture --goal "复现 flaky" -- python agent.py
cassette -> /repo/.agentstack/cassettes/20261203T084553Z.json
```

| 参数 | 说明 |
|---|---|
| `--out` | cassette 路径，默认 `.agentstack/cassettes/<时间>.json` |
| `--goal` | 本次运行意图 |
| `--no-verify` | 录完不立即做离线验证 |

### `agentstack run` / `agentstack verify`

跑四阶段流水线。`verify` 是 `run` 的同义命令。

| 参数 | 说明 |
|---|---|
| `--dir`, `-C` | 被测工作区，默认当前目录 |
| `--policy` | 策略文件，默认 `<dir>/drygate.policy.json` |
| `--cassette` | 离线回放文件 |
| `--assertions` | replaykit 断言；默认使用 `<dir>/replaykit.assertions.json`（存在时） |
| `--allow-exit-code` | agent 允许的非零退出码，可重复；`0` 始终允许 |
| `--context-transcript` | 可选 JSONL transcript，交给 `ctx gate` 做运行时 token/子 agent 审计 |
| `--baseline` | 基线 plandiff |
| `--out` | run 目录，默认 `<dir>/.agentstack` |
| `--no-context` / `--no-replay` / `--no-observe` / `--no-gate` | 跳过阶段 |
| `--strict-context` | 规则冲突也返回失败 |
| `--strict-coverage` | `network_verified=false` 时返回失败 |
| `--no-context-cache` | 强制重扫上下文输入，不读取跨 run 的增量缓存 |
| `--copy-mode` | `auto` 优先 reflink，`reflink` 要求 CoW 支持，`copy` 走兼容路径 |
| `--keep-workdir` | 保留观测临时目录 |
| `--json` | 输出完整 `session.json` |
| `--quiet` | 不打印阶段进度 |

`context` 阶段会按上下文文件内容哈希、ctxplane 版本和缓存规则版本复用上一次的 manifest
与 lint 结果。规则、预算或工具版本变化后自动失效；`session.json` 的
`stages.context.cache` 会记录是否命中、输入文件和规则版本。静态 manifest 只证明仓库声明了
哪些上下文源；要证明本次运行消费了什么，请同时给 `--context-transcript`。

`replay` 阶段会在 agent 跑完后调用 `replaykit gate --run-dir` 审计已保存的产物，不再次启动
agent。即使没有断言文件，也会执行默认断言（退出码与未命中请求）。门禁工具的坏 JSON、错误
schema 或缺失报告会按环境错误退出，不会被解释成通过。

### `agentstack baseline`

没有正式 `drygate.policy.json` 时，先观测一次 agent，并生成可直接检查的策略建议：

```bash
agentstack baseline -- python agent.py
```

它使用只在本次命令存活的临时观测策略，默认拒绝非 loopback 网络；需要真实联网时显式加
`--allow-host api.example.com`。产物仍落在 `.agentstack/runs/<id>/`，其中
`policy.suggested.json` 和 `policy.suggested.evidence.json` 分别保存建议与证据。命令不会创建
或覆盖正式策略。默认只运行观测；需要上下文证据时加 `--with-context`。

### `agentstack policy suggest`

从已经完成的 run 或 `plandiff.json` 生成一个保守的最小权限策略。建议策略和证据分开保存：

```bash
agentstack policy suggest \
  --from .agentstack/runs/<id> \
  --out drygate.policy.suggested.json
```

它会使用本次实际写过的精确文件路径、明确放行的域名和工具参数类型设置权限与预算。
`network_verified=false` 时不会授予任何 host；被拒绝或没有明确 allow 决策的域名仍写入
evidence，但不会进入 `allow_hosts`。`.github/`、`secrets/`、私钥和环境文件始终保留在
`deny_write`。观察到的命令写入 evidence 供人工审阅。命令不会覆盖正式
`drygate.policy.json`，也不会覆盖任何已存在的建议文件。

### `agentstack doctor`

```console
$ agentstack doctor
agentstack 0.3.1
  ctx        monorepo  /repo/packages/ctxplane/src   0.1.1
  replaykit  monorepo  /repo/packages/replaykit/src 0.2.3
  drygate    monorepo  /repo/packages/drygate/src   0.1.2
  policy     /repo/drygate.policy.json  (found)
  workspace  /repo
  git        main@3c0c9bd  (dirty)
```

工具定位顺序为 monorepo `packages/*/src`、PATH 命令、当前解释器模块。

### `agentstack list` / `agentstack diff`

`list` 显示历史 run。`diff` 比较两次 run 的上下文、回放、文件、命令、网络、工具和门禁指标。

### `agentstack verify-artifacts`

```bash
agentstack verify-artifacts <run-id>
```

重新计算每个登记产物的 SHA-256、大小和 schema，并与 `session.json → artifact_integrity`
对比。旧 session 没有封条时返回“无法验证”，不会把未知当成通过。

## 退出码

| 码 | 含义 |
|---|---|
| `0` | 通过 |
| `1` | agent 使用了未允许的退出码、replay 断言失败、网络覆盖不完整、策略不合格或回放漂移 |
| `2` | 用法错误、环境缺失或输入损坏 |

## 产物

```text
.agentstack/runs/<id>/
├── session.json
├── summary.md
├── context.manifest.json
├── conflicts.txt
├── replay/run.json
├── replay/egress.jsonl
├── replay/gate.json
├── plandiff.json
├── drygate.verdict.json
├── gate.md
└── gate.sarif
```

`session.json` 包含：

- run id、时间、目标、完整命令
- Git branch / sha / dirty 状态
- 四个组件版本
- 实际执行了几次 agent
- 每个阶段的状态与计数；执行退出码、允许码和 replay 断言分开记录
- 产物清单、SHA-256/大小/schema 封条与一致性告警
- 最终 verdict 和退出码

敏感内容边界见 [docs/sensitive-artifacts.md](docs/sensitive-artifacts.md)。

## 支持与安全

- 运行时支持矩阵：[docs/compatibility.md](docs/compatibility.md)
- 敏感产物说明：[docs/sensitive-artifacts.md](docs/sensitive-artifacts.md)
- 漏洞报告：[SECURITY.md](SECURITY.md)
- 支持范围：[SUPPORT.md](SUPPORT.md)
- 贡献方式：[CONTRIBUTING.md](CONTRIBUTING.md)
- 发布流程：[RELEASING.md](RELEASING.md)
- 后续优化：[docs/roadmap.md](docs/roadmap.md)

已知边界：

- `drygate` 只拦 Python socket 与 PATH 上的命令，不是内核沙箱。
- Node 只有在 guard 生效时才具备硬断网能力。
- Go、Rust、Java 和原生二进制可能无法观测出网。
- `network_verified=false` 时，空网络清单不能解释为“没有出网”。
- `ctxplane` 的 token 数是估算值，不是计费值。
- 完整 run 默认只执行一次 agent；cassette 只服务已录制请求，其它非 loopback 目标由离线
  代理记录并拒绝。

## 开发

```bash
python -m unittest discover -s tests -t .
cd packages/replaykit && python -m unittest discover -s tests -t .
cd packages/ctxplane  && python -m unittest discover -s tests -t .
cd packages/drygate   && python -m unittest discover -s tests -t .
```

构建并验证四个发行包：

```bash
python -m pip install build twine
rm -rf dist
for project in packages/replaykit packages/ctxplane packages/drygate .; do
  python -m build --sdist --wheel --outdir dist "$project"
done
python scripts/verify_release.py --dist dist
python -m twine check dist/*
python scripts/sync_subtrees.py          # 三个独立镜像是否与 monorepo 一致
python scripts/benchmark_workspace.py    # 1k / 10k / 100k 工作区复制基准
```

CI 覆盖 Ubuntu/Windows、Python 3.10/3.12/3.13；三个子包在 Ubuntu/Windows 的 Python 3.12
上各跑完整测试，并运行端到端路径、
wheel/sdist 安装和根仓库 Action。

```text
src/agentstack/        编排层
packages/replaykit/    录制、回放、语义 diff
packages/ctxplane/     上下文编译与预算
packages/drygate/      副作用观测与策略门禁
action.yml             根仓库 composite action
scripts/verify_release.py
docs/                  兼容性、安全和设计文档
tests/                 编排层测试
```

## License

[MIT](LICENSE)
