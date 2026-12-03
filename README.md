# agentstack

> **一次 agent 任务，三份互相对得上的证据。**
> 模型当时看到的规则（ctxplane）· 这次行为能不能复现（replaykit）· 它到底动了什么（drygate）。

```text
as run --cassette cassettes/fail.json --goal "修 flaky 测试" -- python agent.py

  context  ok    entries=11 tokens~796 conflicts=16E/8W      ← 规则自洽吗、预算谁吃的
  replay   ok    matched=5/5 unmatched=0 exit=0              ← 断网回放，$0
  observe  ok    files=+4~1-0 commands=2 network=4 tools=7   ← 改了/连了/跑了什么
  gate     FAIL  9 error / 1 warning  codes=C001,N001,...    ← 越权了吗
  verdict    fail (exit=1)   artifacts .agentstack/runs/<id>/
```

三个被编排的包各自独立、各自可装、各自可单独用；这一层只做**编排 + 对账**，不重写它们的任何逻辑。

## 为什么需要这一层

三个工具单独拿出来都成立，但拼起来才发现它们**互不相识**：

| 问题 | 没有编排层时 | 现在 |
|---|---|---|
| 三份产物怎么对上 | 文件名 + 你自己记 | 同一个 run id + `session.json` 台账 |
| 拿错产物做判断 | 很可能（A 次的 cassette 解释 B 次的 diff） | `consistency.warnings` 显式列出 |
| 一次跑完 | 手写四条命令 + 拼报告 | 一条 `as run` |
| CI 里怎么卡 | 每个工具各写一段 | 一个退出码 + `gate.md` / `gate.sarif` |

## 目录

```text
agentstack/
├── packages/
│   ├── replaykit/     Agent 的 rr + VCR + git bisect     → PyPI 名 agent-replaykit
│   ├── ctxplane/      上下文控制面（规则编译 / 冲突 lint / 预算）
│   └── drygate/       最小权限门禁（plandiff + 策略即代码）
├── src/agentstack/    编排层（本包）：session 台账、四阶段、对账、CLI
├── tests/             41 个测试（用假工具跑编排层，不依赖三个包）
├── docs/
│   ├── what-it-does.md   能干什么
│   ├── innovation.md     创新了什么
│   └── savings.md        节省了什么
└── pyproject.toml     `as` 命令；默认零硬依赖
```

三个包通过 `git subtree` 并入，**保留完整历史**；如果你想要三个独立仓库，`git subtree split` 可以直接拆回去。

## 安装与运行

### A. 在 monorepo 里直接跑（不安装）

```bash
git clone <this-repo> agentstack && cd agentstack
PYTHONPATH=src python -m agentstack doctor
PYTHONPATH=src python -m agentstack run --dir packages/drygate/examples/demo-agent \
    --no-replay -- python agent.py
```

`doctor` 会自动发现 `packages/*/src`，把它挂到 `PYTHONPATH` 上运行三个子工具 —— 不需要先装任何东西。

### B. 装成一个命令

```bash
pip install -e .          # 得到 `as`
as doctor
```

三个包发布到 PyPI 之后：`pip install agentstack[all]`（extra 已经写好，等它们上架）。

### C. 三个包已经装好，只想用编排层

```bash
pip install agent-replaykit ctxplane drygate agentstack
as run --cassette fail.json -- python agent.py     # 走 PATH 上的 replaykit/ctx/drygate
```

## 五分钟上手（陌生项目，从零开始）

```bash
cd your-agent-repo
as init                                  # ① 生成 drygate.policy.json + .drygateignore
as capture --goal "复现这个 flaky" -- python agent.py   # ② 录一次真实运行（可选：agent 不联网就跳过）
as run --cassette .agentstack/cassettes/xxxx.json -- python agent.py   # ③ 四阶段全跑
as list && as diff <runA> <runB>         # ④ 看历史 / 比两次
```

没有 cassette 也能用：`as run --no-replay -- python agent.py` 只做观测 + 门禁（实测这条路径在空项目里
一次就过，产物里会明确写「这次没有『能不能复现』的证据」）。

## 命令

| 命令 | 作用 |
|---|---|
| `as init` | 生成 `drygate.policy.json` + `.drygateignore`，并把 `.agentstack/` 加进 `.gitignore` |
| `as capture … -- <cmd>` | 录一次真实运行，产出 cassette（默认 `.agentstack/cassettes/<时间>.json`） |
| `as run … -- <agent cmd>` | 四阶段全跑：context → replay → observe → gate |
| `as verify … -- <agent cmd>` | 同 `run`（CI 里更好读），退出码即门禁结论 |
| `as doctor` | 三个工具在不在、版本、策略文件、git 状态 |
| `as list` | 历史 run 一览 |
| `as diff RUN_A RUN_B` | 两次 run 的关键指标对比（文件/命令/网络/工具/冲突/门禁） |

常用开关：`--no-context` / `--no-replay` / `--no-observe` / `--no-gate`、`--strict-context`、
`--baseline`（行为扩张对比）、`--out`（默认 `<dir>/.agentstack`）、`--json`（打印 session.json）、`--debug`。

退出码：**0 通过 / 1 结论不好 / 2 用法或环境错**（与三个子工具一致）。

## 一次 run 的产物

```text
.agentstack/runs/<id>/
├── session.json           台账：run id、git sha、命令、版本、四阶段结论、对账告警
├── summary.md             一页纸（可直接贴 PR）
├── context.manifest.json  规则编译结果
├── conflicts.txt          规则冲突 + 裁决建议
├── ctx.build.log / ctx.lint.log
├── replay/run.json        served / matched / unmatched / exit
├── replay/egress.jsonl    事件流（diff / bisect 的输入）
├── plandiff.json          文件 + 网络 + 命令 + 工具参数 + 观测覆盖率
├── drygate.run.log
├── gate.md                人读裁定（PR 评论）
└── gate.sarif             机器读裁定（Code Scanning）
```

`session.json` 里最重要的不是数字，是这三段：

```json
"execution": {"mode": "separate-runs", "agent_invocations": 2, "note": "回放断网 / 观测有网，是两种实验设计"},
"observations.coverage": {"network_verified": false, "unobserved_runtimes": ["node"]},
"consistency": {"warnings": ["观测跑在临时副本里…", "只执行了回放，没有副作用清单…"]}
```

## 关键设计（以及为什么）

1. **两次执行，不是一次。** 回放要断网（问"能不能复现"），观测要有网（问"越权了吗"）。
   硬塞进一次执行需要合并两套钩子（代理会被 replaykit 清掉、`sitecustomize` 会互相抢位、
   工作区会被复制两次）—— 那是下一步，不是这一版。
2. **盲区写进产物。** `observations.coverage` + `N003`：有未挂钩的运行时（node / 原生二进制），
   就把 `network_verified` 置 false，而不是给一个干净的 `network: []`。
3. **产物可进 git。** cassette / plandiff / manifest / session 全是纯 JSON，能 review、能 diff。
4. **离线优先。** 四个包都是零第三方依赖、纯标准库；回放阶段完全离线。
5. **错误边界统一。** 可预期错误一行话 + 退出码 2；`--debug` 才打印 traceback。

## 现在还不是什么

- 不是采集平台：不做看板、不做打分、不做数据集（那是 Langfuse / Phoenix / promptfoo 的地盘）。
- 不是沙箱：`drygate` 只观测不隔离，要拦死出网请叠容器 / 网络命名空间。
- 不是一次执行拿全部产物：见上面第 1 条，`session.json` 会如实写 `agent_invocations`。

## 开发

```bash
python -m unittest discover -s tests -t .          # 编排层：41 个测试，约 15s（用假工具）
cd packages/replaykit && python -m unittest discover -s tests -t .   # 116
cd packages/ctxplane  && python -m unittest discover -s tests -t .   # 163
cd packages/drygate   && python -m unittest discover -s tests -t .   # 170
```

合计 **490 个测试**，全部零第三方依赖。

## 文档

- [能干什么](docs/what-it-does.md)
- [创新了什么](docs/innovation.md)
- [节省了什么](docs/savings.md)

MIT License.
