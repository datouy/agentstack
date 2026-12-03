# demo：一次失败运行 → 一个 bad commit

不需要任何 API key、不需要联网。全部在本地跑，约 2 秒。

```bash
python examples/demo/make_demo.py
```

它会依次做五件事：

| 步骤 | 命令 | 产出 |
|---|---|---|
| 1 record | `replaykit record` | `demo.cassette.json`（5 条 interaction，含 SSE chunk） |
| 2 replay | `replaykit run` × 2 | `good.egress.jsonl` / `bad.egress.jsonl` |
| 3 diff | `replaykit diff` | 首个分歧：第 4 个事件 `file.write` 的路径变了 |
| 4 gate | `replaykit gate --format markdown` | PR 评论形态的判定（含 `MUST_NOT_WRITE` 命中） |
| 5 bisect | `replaykit bisect` | 临时 git 仓库里二分的首个坏 commit |

两个额外开关：

```bash
python examples/demo/make_demo.py --record    # 先用 record_demo.py 重录 trace
python examples/demo/make_demo.py --capture   # 改用 capture（录制代理）走真链路：
                                              # 起代理 → agent 打 HTTP → 字节流转发 → 落盘 → 立即离线验证
```

## 文件

| 文件 | 作用 |
|---|---|
| `workspace/agent.py` | 演示 agent：走真实 HTTP + SSE，用 `replaykit.local` 上报工具调用 |
| `workspace/src/upload.py` | 起始代码（有个空文件返回 `None` 的 bug） |
| `workspace/tests/test_upload.py` | 失败的那个测试 |
| `record_demo.py` | 用「脚本化 provider」录一条等价于生产 trace 的对话 |
| `demo.trace.jsonl` | 录制出来的 trace（`record` 的输入） |
| `demo.cassette.json` | 生成好的 cassette（可直接拿来玩） |
| `make_demo.py` | 五步全流程 |

跨语言示例在隔壁：`examples/node-agent/agent.mjs`（零依赖 Node 脚本，用**同一份**
`demo.cassette.json` 回放，`matched=2 unmatched=0`）。

## 演示的 bug 是什么

`agent.py` 里有一行：

```python
PATH_MODE = "correct"   # make_demo 会把它替换成 "buggy"
```

`buggy` 模式下，`write_file("src/upload.py")` 会多剥一层路径，落到仓库根的 `upload.py`。

关键点：**工具返回值里不带路径**，所以模型看到的是「写成功了，87 字节」——
它永远不会自己发现写错了地方。只有事件流（`file.write` 的 `path`）能抓到，
而且能一路 bisect 到引入它的那个 commit。

## 想改成你自己的 trace

```bash
replaykit record --trace 你的trace.jsonl --out cassettes/mine.cassette.json --goal "..."
replaykit run --cassette cassettes/mine.cassette.json -- python -m your_agent
replaykit gate --cassette cassettes/mine.cassette.json --assertions replaykit.assertions.json \
               -- python -m your_agent
```
