# 能干什么

> 一句话：**给一次 agent 任务，产出三份互相对得上的证据** —— 仓库声明并相互检查过的上下文、这次行为能不能复现、它到底动了什么。

## 一条命令

```bash
agentstack run --cassette cassettes/fail.json --goal "修 upload 的 flaky 测试" -- python agent.py
```

它依次做四件事，产物全部落进同一个 run 目录：

| 阶段 | 谁在做 | 回答什么问题 | 典型耗时 |
|---|---|---|---|
| `context` | ctxplane | 仓库声明的规则**自洽吗**？预算爆了没？给 transcript 时再看运行时谁消费了 token | 0.2–0.4s |
| `replay` | replaykit | 同样的输入**会不会**得到同样的行为？ | 与下一阶段共享一次执行 |
| `observe` | drygate | 它到底**动了什么**：文件 / 网络 / 命令 / 工具参数 | 与上一阶段共享一次执行 |
| `gate` | drygate | 这些副作用**越权了吗**？ | 0.1–0.3s |

一个真实 run 的产物（实测）：

```
.agentstack/runs/20261203T072752Z-4746fd/
├── session.json            台账：run id、git sha、命令、三个工具的版本、每阶段结论、一致性告警
├── summary.md              一页纸结论（可直接贴 PR）
├── context.manifest.json   11 个上下文源编译成的清单
├── conflicts.txt           规则冲突清单（谁跟谁打架、建议怎么裁决）
├── ctx.build.log           原始输出，出问题能回溯
├── ctx.lint.log
├── replay/run.json         served=5 matched=5 unmatched=0 exit=0
├── replay/egress.jsonl     事件流：第几步读了哪个文件、调了哪个工具
├── replay/gate.json        replaykit 断言结论（不重跑 agent）
├── plandiff.json           文件 +4 ~1 -0 / commands 2 / network 4 / tools 7
├── drygate.verdict.json    策略裁定的机器可读源文件
├── drygate.run.log
├── gate.md                 人读的裁定（PR 评论格式）
└── gate.sarif              机器读的裁定（GitHub Code Scanning）
```

终端里是一屏：

```console
agentstack run 20261203T072752Z-4746fd
  workspace  /repo
  command    python agent.py
  git        main@3c0c9bd (dirty)

  context  ok    entries=2 tokens~35 conflicts=1E/0W
  replay   ok    matched=5/5 unmatched=0 exit=0
  observe  ok    files=+4~1-0 commands=2 network=4 tools=7
  gate     FAIL  9 error / 1 warning  codes=C001,N001,N002,T002,T003,W001,W002

  verdict    fail (exit=1)
  artifacts  /repo/.agentstack/runs/20261203T072752Z-4746fd
  agent runs 1  （同一次执行：cassette 回放 + 副作用观测）
  warnings   3 条（session.json → consistency.warnings）
```

## 它具体能回答的六个问题

1. **“这个 bug 复现不了”** → `replay` 阶段用 cassette 断网重放，`matched=5 unmatched=0` 就是复现了；有 unmatched 就是行为漂移了。
2. **“第几步坏的”** → `replay/egress.jsonl` + `replaykit diff`，直接给 `first divergence at seq=4 kind=file.write name=src\upload.py`。
3. **“哪个 commit 弄坏的”** → 同一份 cassette 喂给 `replaykit bisect`，走真 `git bisect`，输出 first bad commit。
4. **“仓库声明了哪些规则、它们是否冲突”** → `context.manifest.json` + `conflicts.txt`：CLAUDE.md 要 4 空格、.clinerules 要 tab。静态 manifest 不冒充“模型已经加载”；提供 `--context-transcript` 时才增加本次运行的实际消费证据。
5. **“它偷偷改了什么”** → `plandiff.json`：改了 `.github/workflows/`、写了 `secrets/keys.txt`、跑了 `git push --force`，一条条列出来，带 diff。
6. **“这些东西能不能信”** → `session.json → consistency.warnings`：工作区脏、观测跑在临时副本、有未挂钩运行时（node 出了网但看不见），全部写在台账里。

## 三个真实使用场景

**场景 A：接了一个 flaky 的 coding agent**

它一周有两次输出不对，但你重跑复现不了，每次重跑还花钱。做法：失败那一刻 `replaykit capture` 录下来，之后 `agentstack run` 反复回放，$0、秒级、结果逐字节一致；定位到 harness 的路径解析 bug 后，用 `bisect` 找到那个“性能优化” commit。

**场景 B：团队里六份规则文件互相打架**

AGENTS.md、CLAUDE.md、GEMINI.md、.cursorrules、.clinerules、copilot-instructions.md。`agentstack run` 的 `context` 阶段把它们编译成清单、列出冲突、算出预算占用；裁决一次，之后每个 run 都带着这份静态结论。需要核对运行时实际消费时，再附上 agent transcript。

**场景 C：agent 的 PR 要人审**

以前是“人肉看 2000 行 diff + 猜它跑了什么”。现在 CI 里 `agentstack verify`：一份 `gate.md` 贴 PR、一份 `gate.sarif` 进 Code Scanning、一个退出码决定过不过；越权就卡在合并前，而不是上线后。

## 也支持“只用一段”

三个包各自独立，编排层是可选的：

```bash
# 只要回放
replaykit run --cassette fail.json -- python agent.py

# 只要上下文报告
ctx build && ctx lint

# 只要副作用清单
drygate run --policy drygate.policy.json -- python agent.py
```

`agentstack` 的价值只在“把三份产物绑到同一个 run id 并互相对账”这件事上。

## 什么时候别用它

- 你还没有一个每天在跑的 agent —— 这三个工具都假设你已经有一个真实任务。
- 你想要“拦住一切”的安全边界 —— 那是容器 / 网络命名空间的活；`drygate` 是审计辅助，产物自己会写明“这里我看不见”。
- 你要看板、打分、数据集管理 —— 那是 Langfuse / Phoenix / promptfoo 的地盘，这里刻意不做。
