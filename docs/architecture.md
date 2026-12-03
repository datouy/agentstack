# 架构

```
                    ┌──────────────────────────────────────────┐
   生产 trace ─────▶ │ importers.py                             │
   (OTel/Langfuse/   │  otel · langfuse · langsmith · openinf.  │──┐
    LangSmith/...)   │  native(jsonl) · auto-detect            │  │
                    └──────────────────────────────────────────┘  │
                                                                   ▼
                    ┌──────────────────────────────────────────┐
                    │ cassette.py                              │
                    │  结构感知脱敏 → 请求指纹 → 双哈希封签      │
                    │  load 期校验（不等到回放中途才炸）         │
                    └───────────────┬──────────────────────────┘
                                    │  *.cassette.json（进 git）
        ┌───────────────────────────┼────────────────────────────┐
        ▼                           ▼                            ▼
┌───────────────┐         ┌──────────────────┐         ┌─────────────────┐
│ server.py     │         │ sandbox.py       │         │ diff.py         │
│ 离线 /v1      │◀───────▶│ egress 守卫       │         │ 语义对齐         │
│ SSE 逐 chunk  │  子进程  │ 冻结时钟/RNG/UUID │         │ JSON-path delta │
└───────┬───────┘         └────────┬─────────┘         └────────┬────────┘
        │  写 egress（与进程内 emit 同一文件，append 顺序=因果顺序）│
        └──────────┬───────────────┘                           │
                   ▼                                            ▼
            ┌──────────────┐                          ┌──────────────────┐
            │ runner.py    │                          │ gate.py          │
            │ 合并产物      │                          │ 断言/预算/基线    │
            │ run.json     │                          │ text/md/junit/   │
            └──────┬───────┘                          │ sarif            │
                   │                                   └──────┬───────────┘
                   ▼                                          ▼
            ┌──────────────┐                          ┌──────────────────┐
            │ bisect.py    │                          │ fork.py          │
            │ git bisect   │                          │ 反事实单变量      │
            │ run judge    │                          │ 重新封签          │
            └──────────────┘                          └──────────────────┘
```

## 三条关键设计决定

### 1. egress 只用一个文件，靠 append 顺序表达因果

LLM 事件由服务器写，工具事件由被测进程写。两边写同一个 `egress.jsonl`（`O_APPEND`），
于是天然得到正确的时间线：

```
服务器写下 llm.call  →  agent 收到响应  →  agent 执行工具并写下 tool.call
```

不需要分布式 trace id、不需要时钟同步、也不需要把服务器和子进程塞进同一个进程。
流式场景下服务器**先落事件再吐 chunk**，保证顺序不会倒挂。

### 2. egress 的形状 == 录制 trace 的形状

`record` 吃的事件格式，和 `run` 产出的事件格式完全一致。所以：

- `diff` 可以对「线上 trace vs 回放 egress」直接比较；
- gate 的 `baseline` 可以就是上一次回放的 egress；
- 也可以把回放 egress 反过来 `record` 成新 cassette（做 snapshot 测试）。

### 3. 语义层与原始层分离

- **原始层**：JSON、完整、可 review —— 存在 cassette 里。
- **语义层**：`semanticize()` 把每条事件压成「类型 + 主体 + 决策内容」，剔除时间/token/
  span id；`diff` 与 `state_hash` 只跑在语义层上。

于是「延迟从 300ms 变成 900ms」不会制造假阳性，「工具参数里的路径少了一层」一定会被抓到。

## 失败模式与对策

| 失败模式 | 现象 | 对策 |
|---|---|---|
| prompt 改了 | 回放时 `unmatched > 0`，服务器返回 409 | 这是**诊断信号**：先 `diff` 看语义变化，再决定改 cassette（`record`）还是改代码 |
| 工具 schema 改了 | 同上（schema 参与指纹） | `--relax` 只用于受控实验 |
| 脱敏破坏 JSON | 加载期就报错（我们结构感知地改值，不删键） | `validate` 在 CI 里当第一道闸 |
| 手改了 cassette | `integrity`/`digest` 不匹配，并指出第几条 | 重新 `record` 或 `fork`（fork 会自动重封签） |
| agent 偷偷联网 | `blocked_egress > 0` | gate 默认 `max_blocked_egress: 0` |
| 回放不收敛 | 两次回放的 egress 不一致 | 说明时间/RNG/UUID 没冻结干净 —— 这是**被测代码**的问题，也是 replaykit 的价值 |
