# 本地可视化查看器（`replaykit view`）

一句话：**把 cassette / egress 渲染成「左侧时间线 + 右侧详情」的单页，不用再回终端数第几个事件。**

之前定位分歧的流程是 `cat x.cassette.json | jq '.interactions[3]'`，然后人眼比对两坨 JSON。
查看器把这活儿变成一个页面：时间线上谁调了什么一眼可扫，点一下就看到请求/响应/原始 JSON，
diff 模式直接把「首个分歧」标红并列出字段级 delta。

零第三方依赖、只监听 `127.0.0.1`、只读不写盘。

## 用法

```bash
replaykit view --cassette examples/demo/demo.cassette.json
replaykit view --egress .replaykit/run-20261203/egress.jsonl
replaykit view --a base.egress.jsonl --b head.egress.jsonl
```

未安装时等价入口：`python run.py view --cassette …`。

| 参数 | 说明 |
|---|---|
| `--cassette <file>` | 看一份 cassette：messages 里的 `$prefix_of` 压缩引用会在服务端展开成完整消息 |
| `--egress <file>` | 看一份 `egress.jsonl`：行即事件（`session.start` / `session.end` 只用来取 goal） |
| `--a/--b <file>` | diff 模式：两侧事件同时列出，首个分歧标红 |
| `--host` / `--port` | 默认 `127.0.0.1:0`（内核分配空闲端口），端口会打印在终端 |
| `--open` | 起服务后调用 `webbrowser.open` |

模式优先级：`--a`+`--b` → diff；否则 `--cassette`；否则 `--egress`；三者都没给直接报用法错误（退出码 2）。
退出码沿用 CLI 约定：`0` 正常停止，`2` 用法/端口错误。

## 截图位

<!-- TODO: 放两张截图（1500x950，深色主题） -->
<!-- 1) cassette 模式：左侧 5 条 llm 事件 + 右侧「请求」tab 展开的 messages -->
<!-- 2) diff 模式：顶部红色「首个分歧」条 + 左右并排 a/b + 字段级 delta 表格 -->

```
docs/images/view-cassette.png   ← 待补
docs/images/view-diff.png       ← 待补
```

## 端点

`serve()` 起的是标准库 `ThreadingHTTPServer`，全部响应 `application/json; charset=utf-8`（`GET /` 除外）。

| 端点 | 返回 |
|---|---|
| `GET /` | 单文件 HTML（内联 CSS/JS，无 CDN、无外部字体） |
| `GET /api/summary` | `{mode, source, goal, id, digest, metrics, counts:{llm,tool,http,file}, first_divergence}` |
| `GET /api/events` | 事件数组，每条 `{index, kind, name, label, summary, semantic, raw}`；diff 模式下额外带 `side`（a/b）与 `side_index` |
| `GET /api/diff` | `DiffResult.to_dict()`；非 diff 模式返回 `{"identical": true, "available": false}` |
| `GET /api/raw?index=N` | 单条原始事件（1-based，越界 404） |
| 其它 | `{"error": "未知路径: …", "endpoints": [...]}`，404 |

约定细节：

- `kind` 是 `llm.call` / `tool.call` / `http.call` / `file.write`（与 trace 事件同名，前端只按前缀上色）；
- `label` 是时间线那一行短文本，例如 `openai:gpt-4o-mini → tool_calls[write_file]`、`write_file(src/upload.py)`；
- `summary` 是第二行摘要（finish/status、`ok` + 结果片段、sha）；
- `semantic` 就是 `schema.semanticize()` 的结果 —— UI 与 `diff` 用的是同一套语义视图，不会出现「页面看着一样、diff 说不一样」；
- `raw` 是原始事件对象，cassette 模式下 `request.messages` 与 `request.raw.messages` 都已还原成完整列表；
- `index` 恒为 `/api/events` 数组里的 1-based 位置，所以 `/api/raw?index=N` 永远对得上。

所有 handler 都静音了 `log_message`，终端只留服务启动那两行。

## 用 diff 模式排查回归

```bash
# 1) 拿到两份可对比的 egress（它们格式完全一致，这正是架构里第 2 条设计决定）
replaykit run --cassette fail.cassette.json --egress base.egress.jsonl -- python agent.py   # 旧代码
replaykit run --cassette fail.cassette.json --egress head.egress.jsonl -- python agent.py   # 新代码

# 2) 打开查看器
replaykit view --a base.egress.jsonl --b head.egress.jsonl
```

页面里按这个顺序看：

1. **顶部红条**：`首个分歧：第 N 个事件（模型第 M 步之后）kind:name —— reason`。
   `M` 是「该事件之前已经发生的 LLM 调用次数」，所以直接对应「模型第几步之后开始走歪」。
2. **左侧时间线**：标红的那条就是分歧事件，`A`/`B` 标签区分两侧；其余条目仍是灰色，便于确认分歧之后是否还有连锁变化。
3. **分歧现场**：左右并排的 a/b 事件，先肉眼对齐一眼。
4. **字段级 delta 表**：`path / a / b`，`$.arguments.path` 这种路径直接指到字段；`<不存在>` 表示该侧缺这个键（整步增删时这张表会是空的）。
5. **下方三个 tab**：需要看完整上下文时切「请求 / 响应 / 原始 JSON」，长文本自动折行。

排查时的一个常见套路：先看 delta 表里是不是只有 `$.arguments.*` 变了 —— 那多半是工具参数被上游模型改写；
如果 `path` 落在 `$.response.tool_calls` 上，说明模型这步的选择本身变了，回到「请求」tab 看 messages 的增量。

## 限制

- **一次性进程**：`serve()` 起、Ctrl+C 停，没有 daemon、没有守护、不接管端口重试；端口冲突请显式 `--port`。
- **不做持久化**：不写库、不写缓存、不落截图；关掉窗口即全部消失。想留证据请用
  `replaykit diff --format markdown --out report.md`。
- **不做 dashboard**：没有多 run 对比、没有时间趋势、没有打分。查看器只回答「这一份数据里发生了什么」。
- **不做编辑**：页面只读。要改 cassette 请用 `replaykit fork` / `replaykit compact`，它们会重新封签。
- **单进程单数据源**：一次 `serve()` 只对应一个模式，切换数据源＝重启进程。
- **大文件的代价**：`/api/events` 一次返回全部事件（含 `raw`），10MB 级 cassette 在浏览器里会有可感知的渲染延迟；
  真正的大对象请用 `/api/raw?index=N` 单独取。

## 前端实现要点

- `src/replaykit/web/index.html` 是**唯一**的前端文件，内联 CSS/JS，深色主题，无 CDN、无外部字体、无 npm；
- JSON 用自己写的递归渲染器（`<details>` 折叠 + 2 空格缩进 + `white-space: pre-wrap`），不引任何高亮库；
- 资源读取：优先 `importlib.resources.files("replaykit.web")`，失败回退 `Path(__file__).parent / "web" / "index.html"`，
  所以 `pip install` 和 `python run.py` 都能读到；
- 打包：`pyproject.toml` 里 `[tool.setuptools.package-data]` 声明 `"replaykit.web" = ["*.html"]`。

## 测试

```bash
python -m unittest tests.test_view -v
```

覆盖：`GET /` 自包含性与 200/UTF-8、`/api/summary` 结构、`/api/events` 五条且 `$prefix_of` 已展开、
`/api/raw` 单条与 404、未知路径 404、egress 模式计数、diff 模式首个分歧下标与 `diff_events()` 一致、
`serve()` 的 `stop_event` 能真的关端口、`cmd_view` 能被 `stop_event` 打断且用法错误返回 2。
