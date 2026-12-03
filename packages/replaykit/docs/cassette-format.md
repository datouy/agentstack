# cassette 格式（`replaykit/cassette@2`）

一个 cassette 就是一条 trace 的**可执行快照**：它记录「外部世界当时回答了什么」，
不记录「agent 为什么这么做」。

## 顶层

| 字段 | 类型 | 说明 |
|---|---|---|
| `schema` | string | 固定 `replaykit/cassette@2`，不匹配直接拒绝加载 |
| `id` | string | `cass_<12 hex>`，由源路径/条数/goal 派生，便于在 PR 里引用 |
| `created_at` | string | UTC 时间戳 |
| `tool` | object | `{name, version}` —— 生成它的 replaykit 版本 |
| `source` | object | `{importer, path, trace_id}` |
| `goal` | string | 这次运行的意图，人能看懂的一句话 |
| `env` | object | `{repo_sha, platform, python}` |
| `match` | object | `{mode: "fingerprint", relax: [...]}`，`relax` 声明允许放宽的维度 |
| `redactions` | array | `[{rule, hits}]` —— 脱敏审计记录（只记规则名与命中数，不记原值） |
| `interactions` | array | 见下 |
| `digest` | string | 所有 `interaction.integrity` 的串联哈希 |

## interaction

```jsonc
{
  "seq": 1,                      // 单调递增，顺序即真相
  "kind": "llm",                 // llm | tool
  "provider": "openai",          // openai | anthropic | local
  "stream": true,                // 该请求是否走 SSE
  "request": {
    "fingerprint": "sha256:…",   // provider+model+messages+tools 的稳定哈希
    "model": "gpt-4o-mini",
    "messages": [...],           // 原始消息数组（可读）
    "tools": [...],              // 工具 schema（参与指纹）
    "raw": {...}                 // 真正发出去的请求体（脱敏后）
  },
  "response": {
    "status": 200,
    "body": {...},               // 非流式响应体（流式情况下是拼回来的等价体）
    "chunks": [...]              // SSE chunk 原文（空数组 = 回放时按 body 重新切）
  },
  "meta": {"tokens": {"in": 1, "out": 2}, "cost_usd": 0.0},
  "integrity": "sha256:…"        // 对 seq+kind+provider+stream+request+response+meta
}
```

### 为什么指纹不含 `stream`

同一个对话，客户端换个流式开关不应该变成「另一条 fixture」——
回放时会按**本次请求**是否 `stream` 决定用 SSE 还是 JSON 返回，
而内容来自同一条 interaction。

### 为什么 `chunks` 可以清空

`fork` 改写了响应体时会把 `chunks` 置空，服务器会用 `synthesize_chunks()` 重新切流。
这保证「改过的响应」和「流式分块」不会互相矛盾。

### 完整性

```
integrity_i = sha256(canonical({seq, kind, provider, stream, request, response, meta}))
digest      = sha256(concat(integrity_1 … integrity_n))
```

任何手改都会在 `load_cassette()` 阶段被抓出来：

```
CassetteError: interactions[1] 完整性校验失败（文件被手改过？）
```

想合法修改就用 `replaykit fork`（自动重签），或在代码里改完调用 `cassette.sealed()`。

## egress（运行产物，不是 cassette）

`replaykit run/gate` 产出的 `egress.jsonl` 每行一个事件，形状与录制 trace 相同：

```jsonc
{"event": "session.start", "goal": "..."}
{"event": "llm.call", "provider": "openai", "request": {...}, "response": {...},
 "meta": {"seq": 1, "matched": true}}
{"event": "tool.call", "name": "write_file", "arguments": {...}, "result": {...}, "ok": true}
{"event": "file.write", "path": "src/a.py", "op": "write", "sha": "…"}
{"event": "session.end", "status": "0"}
```

`diff` / `gate` / `bisect` 的基线都吃这个格式，所以「线上 trace → egress → 基线」是同一条链。
