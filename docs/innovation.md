# 创新了什么

> 先说清楚边界：这里**没有新算法**（不是新的 tokenizer、不是新的 diff 算法、不是新的沙箱）。
> 创新在**工程契约与产品形态**：让三份本来各说各话的产物，能互相对账。

## 1. 一次执行，两类判断 —— 而不是为回放和审计各跑一遍

回放与副作用审计回答两个不同问题，但不需要把 agent 启动两次。`0.3.x` 让 replaykit
在 drygate 创建的唯一临时工作区里提供 cassette 和语言守卫；agent 的非 loopback 请求由
drygate 离线代理记录并拒绝，不会被转发到真实上游。

| | 回放（replaykit） | 观测（drygate） |
|---|---|---|
| 网络 | cassette 未命中直接 409；loopback 只服务已录制请求 | 记录非 loopback 尝试，但离线代理拒绝转发 |
| 回答 | 同样的输入会不会得到同样的行为？ | 它的副作用越权了吗？ |
| 成本 | 回放请求 $0 | 与回放共享这一次执行 |
| 产物 | `replay/run.json`（matched/unmatched/blocked） | `plandiff.json`（文件/网络/命令/工具） |

实现上的关键不是暴改两套 `sitecustomize`，而是明确所有权：drygate 负责工作区、文件/命令/
代理观测；replaykit 负责离线服务器、cassette 匹配和语言守卫。回放工具事件在门禁裁定前
合并进同一份 `plandiff.json`。因此 `session.json` 记录
`execution.mode = "single-run"`、`agent_invocations = 1`，报告也不会把两次环境混为一谈。

## 2. 产物自带"观测覆盖率"：把盲区写进文件，而不是写进文档

行业惯例是：README 里写一句 "best-effort"，产物里给一个干净的 `network: []`。
我们的实测反例（strict 模式下 agent 起 node 子进程）：

```console
node stdout: node got 200 | rc: 0        ← 真出网了
python connect blocked: ...              ← 只有这条被记下来
plandiff: network entries = 1            ← 报告看起来"只有一次被拦下的尝试"
```

于是产物里多了这一段（`observations.coverage`）：

```json
{
  "runtimes": [{"runtime": "python", "observed": "socket-hook+proxy", "commands": 1},
               {"runtime": "node",   "observed": "none",              "commands": 1}],
  "unobserved_runtimes": ["node"],
  "network_verified": false,
  "note": "存在未挂钩的运行时（node）：它们的出网不会出现在 network 里 —— 不要把「network 为空」当成「没有出网」。"
}
```

并且 `drygate check` 会因此报一条 `N003`（warning），把"本次网络判定不完整"顶到 PR 上。

**这条设计比任何功能都重要**：审计工具最危险的失败不是漏报，而是漏报之后还给人一份绿色的报告。

## 3. 跨工具对账：三份产物必须能互相信任

`session.json` 不只记流水账，它记的是"这些产物能不能拿来对比"：

- 同一个 `git sha` 吗？（`git.sha` / `git.dirty`）
- 观测是在临时副本里跑的吗？（`plandiff.run.workdir_mode = copy` → 路径要按相对路径读）
- 回放是在隔离目录里跑的吗？（`replay.isolate = true`）
- 有未挂钩的运行时吗？（`observe.unobserved_runtimes`）
- 这次到底跑了几次 agent？（`execution.agent_invocations`）

没有这一层，三份产物放在同一个目录里也只是一堆文件名 —— 你随时可能拿 A 次的 cassette 去解释 B 次的 plandiff。`agentstack diff runA runB` 之所以有意义，前提就是每个 run 的产物是**内部一致**的。

## 4. 命令去重：按"观测层"判定，而不是按时间窗

Windows 上一次 `git push --force` 会被记 **三条**：

```json
{"argv": ["...\\shim\\git.CMD", "push", "--force"], "pid": 100, "real": "...\\git.exe"}
{"argv": ["...\\git.exe", "push", "--force"], "pid": 100, "source": "python-popen"}
{"argv": ["git", "push", "--force"], "pid": 200, "source": "python-popen"}
```

按时间窗去重会把"agent 连跑两次 pytest"也压成一条（那是真的两次）；按 pid 去重会拆开 agent 与 shim。
最终判据是「**argv 归一化后相同 + cwd 相同 + argv[0] 的原始写法不同**」—— 同一写法重复出现不折叠。

而且折叠后 `argv[0]` 保留 **agent 自己写的那个写法**（`git` 而不是 `C:\...\shim\git.CMD`），因为策略里的
`deny_commands: ["git push --force*"]` 是前缀匹配 —— 保留 shim 路径会让门禁静默失效。这一条有回归测试
（`packages/drygate/tests/test_coverage.py::test_deny_commands_still_matches_after_collapse`）。

## 5. 上下文规则做成可计算的"语义极性"，而不是关键词表

`ctxplane` 把规则归一化成 `(target, polarity, strength)`，于是"CLAUDE.md 要 4 空格"与
".clinerules 要 tab"能被判成同一个 target（`indentation`）上的相反极性，输出带 priority 和裁决建议：

```console
CLAUDE.md:8: ERROR CONFLICT_DIRECTIVE: indentation: CLAUDE.md 要求 4 空格，.clinerules:3 要求 tabs（2 组冲突）
  fix: 让 CLAUDE.md（priority 100）成为唯一来源，删掉或收窄 .clinerules 里的 indentation 规则
```

关键是**它给出的是可执行的裁决**（留谁、删谁、为什么），而不是"检测到 2 条可疑规则"。

## 6. 工程契约：让"能用"变成"敢依赖"

| 契约 | 具体做法 | 为什么算创新（少见） |
|---|---|---|
| 产物可 review | cassette / plandiff / manifest / session 全是纯 JSON | 不是私有二进制，能进 git、能 `git diff`、能在 PR 里读 |
| 退出码统一 | 四个工具一律 `0 通过 / 1 结论不好 / 2 用法或环境错` | CI 不需要给每个工具写适配器 |
| 错误边界 | 可预期错误一行话 + `--debug` 才出 traceback | 陌生人第一次跑不会看到满屏堆栈 |
| 观测自曝 | coverage + `N003` + `observations.limits` | 报告里保留"我不知道"的位置 |
| 离线优先 | 0 第三方依赖、纯标准库、cassette 断网回放 | 能在没网的 agent 沙箱里跑 |
| 体积 | cassette 前缀折叠 **1382 KB → 115 KB（12×）** | 进 git 不劝退 |

## 这不是什么

- 不是 Langfuse / Phoenix / LangSmith 的替代品：它不做采集平台、不做打分、不做数据集。
- 不是沙箱：`drygate` 只观测，不隔离；要隔离请叠容器。
- 不是"一键修 bug"：它给的是证据，判断仍然要人做。

**一句话总结创新**：把"上下文 / 复现 / 副作用"三件本来分散在不同工具里的事，做成一条可对账的证据链 ——
并且**把这条链的薄弱环节写在产物里**，而不是留在宣传页上。
