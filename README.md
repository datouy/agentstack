# agentstack

> **一次 agent 任务，三份互相对得上的证据。**
> 模型当时看到的规则 · 这次行为能不能复现 · 它到底动了什么。

[![CI](https://github.com/datouy/agentstack/actions/workflows/ci.yml/badge.svg)](https://github.com/datouy/agentstack/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/runtime%20deps-0-brightgreen.svg)](#开发)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

```console
$ as run --cassette cassettes/fail.json --goal "修 upload 的 flaky 测试" -- python agent.py

  context  ok    entries=11 tokens~796 conflicts=16E/8W                  ← 规则自洽吗、预算谁吃的
  replay   ok    matched=5/5 unmatched=0 exit=0                          ← 断网回放，$0
  observe  ok    files=+4~1-0 commands=2 network=4 tools=7               ← 改了/连了/跑了什么
  gate     FAIL  9 error / 1 warning  codes=C001,N001,N002,T002,T003,…   ← 越权了吗

  verdict    fail (exit=1)
  artifacts  .agentstack/runs/20261203T072752Z-4746fd/
```

四个阶段分别由三个独立工具完成，`agentstack` 只做**编排 + 对账**：同一个 run id、同一份
`session.json` 台账、以及"这些产物到底能不能互相比较"的告警。

## 它解决什么问题

| 你会遇到的 | 现在能拿到的证据 |
|---|---|
| agent 昨天能过今天不行，重跑三次都不一样 | `replay/run.json`：`matched=5 unmatched=0` 就是复现了；有 unmatched 就是行为漂移 |
| 知道坏了，不知道第几步坏的 | `replay/egress.jsonl` + `replaykit diff` → `first divergence at seq=4 kind=file.write` |
| 不知道哪个 commit 弄坏的 | `replaykit bisect` 走真 `git bisect`，输出 first bad commit |
| 仓库里六份规则文件互相打架（AGENTS.md / CLAUDE.md / .cursorrules / …） | `context.manifest.json` + `conflicts.txt`，带 priority 与裁决建议 |
| agent 的 PR 只能人肉看 diff | `gate.md`（PR 评论格式）+ `gate.sarif`（Code Scanning）+ 一个退出码 |
| 出了事故才想起"它当时连了哪" | `plandiff.json` 的 `network` / `commands` / `files`，以及 `observations.coverage` 写的"哪些运行时我看不见" |

## 安装

> 现状：**还没发到 PyPI**（三个子包也没发）。现在用下面两种方式之一；
> `pip install agentstack` 要等发布之后。

**A. 在 monorepo 里直接跑（不安装）**

```bash
git clone https://github.com/datouy/agentstack && cd agentstack
PYTHONPATH=src python -m agentstack doctor          # 自动发现 packages/*/src
```

**B. 装成一个命令**

```bash
pip install -e .        # 得到 `as`
as doctor
```

三个子包发布后：`pip install agentstack[all]`（extra 已写好）。

## 五分钟上手

```bash
cd your-agent-repo

as init                       # ① 生成 drygate.policy.json + .drygateignore（并把 .agentstack/ 写进 .gitignore）
as capture --goal "复现这个 flaky" -- python agent.py     # ② 录一次真实运行（agent 不联网可跳过）
as run --cassette <上一步的 cassette> -- python agent.py  # ③ 四阶段全跑
as list && as diff <runA> <runB>                          # ④ 看历史 / 比两次
```

没有 cassette 也能用，只是少一份"可复现"证据：

```console
$ as run --no-replay -- python agent.py
  context  ok    entries=0 tokens~0 conflicts=0E/0W
  observe  ok    files=+1~0-0 commands=0 network=0 tools=0
  gate     PASS  0 error / 0 warning
  verdict    pass (exit=0)
```

## 一次 run 的产物

```text
.agentstack/runs/<id>/
├── session.json           台账：run id、git sha、命令、四个工具版本、四阶段结论、对账告警
├── summary.md             一页纸结论（可直接贴 PR）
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

`session.json` 里最该看的不是数字，是这三段：

```jsonc
"execution": { "mode": "separate-runs", "agent_invocations": 2,
               "note": "回放断网 / 观测有网，是两种实验设计" },
"observations.coverage": { "network_verified": false, "unobserved_runtimes": ["node"] },
"consistency": { "warnings": ["观测跑在临时副本里…", "只执行了回放，没有副作用清单…"] }
```

## 三个子项目（都能单独用）

| 包 | 命令 | 干什么 | 产物 |
|---|---|---|---|
| [replaykit](packages/replaykit) | `replaykit` | Agent 的 rr + VCR + `git bisect`：录一次、离线重放、语义 diff | cassette / egress.jsonl / run.json |
| [ctxplane](packages/ctxplane) | `ctx` | 把散落的规则文件编译成 manifest，做语义冲突 lint + token 归因 + CI 门禁 | context.manifest.json / lint / SARIF |
| [drygate](packages/drygate) | `drygate` | 把一次运行变成可审计的 `plandiff.json`，用策略即代码判越权 | plandiff.json / verdict / SARIF / JUnit |

只用其中一个也完全成立：

```bash
replaykit run --cassette fail.json -- python agent.py
ctx build && ctx lint
drygate run --policy drygate.policy.json -- python agent.py
```

## 设计取舍

1. **一次任务，两次执行。** 回放要断网（问"能不能复现"），观测要有网（问"越权了吗"）——
   塞进一次执行需要合并两套钩子（代理会被清掉、`sitecustomize` 会互相抢位、工作区会被复制两次）。
   `session.json` 如实写 `agent_invocations: 2`，不装成一次搞定。
2. **盲区写进产物。** 有未挂钩的运行时（node / 原生二进制）时，`observations.coverage` 会把
   `network_verified` 置 false，门禁还会报一条 `N003` —— **不让"空 network 数组"被读成"没有出网"**。
3. **产物可进 git。** cassette / plandiff / manifest / session 全是纯 JSON，能 review、能 `git diff`。
4. **离线优先。** 四个包都是零第三方依赖、纯标准库；回放阶段完全离线。
5. **统一契约。** 退出码 `0 通过 / 1 结论不好 / 2 用法或环境错`；可预期错误一行话，`--debug` 才出 traceback。

## 现在还不是什么

- **不是采集平台**：不做看板、不做打分、不做数据集 —— 那是 Langfuse / Phoenix / promptfoo 的地盘。
- **不是沙箱**：`drygate` 只观测不隔离；要真拦住出网，请叠容器 / 网络命名空间。
- **不是一次执行拿全部产物**：见上面第 1 条，已在 `CHANGELOG` 列为下一步。
- **不是"修好 bug"**：它给证据，判断仍然要人做。

## 开发

```bash
python -m unittest discover -s tests -t .                      # 编排层：49 个测试，用假工具，约 15s
cd packages/replaykit && python -m unittest discover -s tests -t .   # 116
cd packages/ctxplane  && python -m unittest discover -s tests -t .   # 163
cd packages/drygate   && python -m unittest discover -s tests -t .   # 170
```

合计 **498 个测试**，零第三方依赖；CI 在 `windows-latest` + `ubuntu-latest` × Python 3.10/3.12/3.13 上跑，
外加两条端到端演示（观测方向断言 `files_added==4` 且门禁退出码 1；回放方向断言 `matched==5` 且退出码 0）。

三个子包通过 `git subtree` 并入并**保留完整提交历史**；要拆回独立仓库，`git subtree push` 一条命令。

## 文档

- [能干什么](docs/what-it-does.md) · [创新了什么](docs/innovation.md) · [节省了什么](docs/savings.md)
- [CHANGELOG](CHANGELOG.md)

## License

[MIT](LICENSE) © 2026 agentstack contributors
