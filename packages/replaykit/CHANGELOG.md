# Changelog

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Planned
- `serve` 子命令：把 cassette 当常驻 mock 服务，供手工调试
- MCP `tools/call` 事件级回放
- `diff --three-way`（基线 / 候选 / 线上真实 trace）

## [0.2.3] - 2026-12-04

### Added
- `replaykit gate --run-dir <dir>` 从已保存的 `run.json`、`egress.jsonl`、日志和未命中记录
  重建运行结果，不再重新启动 agent。产物计数、退出码和 JSONL 会先校验，坏产物按输入错误处理。
- `--allow-exit-code` 覆盖断言文件中的 `allow_exit_codes`。
- gate JSON 明确写入 `schema: replaykit/gate@1`。

## [0.2.2] - 2026-12-04

### Added
- 嵌套观测模式：`REPLAYKIT_KEEP_PROXY=1` 时保留调用方注入的上游代理，
  `REPLAYKIT_HOOK_DRYGATE=1` 时复用 drygate 的 Python 命令日志，避免两套
  `sitecustomize` 同时抢位。
- `--isolate` 在 Linux / macOS 上先尝试文件系统 copy-on-write，再回退普通复制。

### Changed
- 与 `agentstack 0.3.0` 配合时，cassette 回放和副作用观测共享一次执行、一个临时工作区。

## [0.2.1] - 2026-12-03

### Added
- `--debug`：出错时打印完整 traceback（默认只给一行可操作的错误）。
- `tests/test_cli_errors.py`（7 条）：CLI 错误边界 + 解释器解析。

### Changed
- **分发包改名为 `agent-replaykit`**：PyPI 上的 `replaykit` 已被他人占用
  （鼠标键盘录制库，同名 0.2.0）。`import replaykit` 与命令 `replaykit` 不变，
  只改安装名：`pip install agent-replaykit`。`release.yml` 增加「包名 + 版本 + tag
  三处一致」与 `web/index.html` 的产物断言。
- `project.urls` 从 `your-org` 占位替换为真实仓库地址。
- **CLI 错误边界**：缺文件 / JSON 坏了 / 参数不成立 → 一行提示 + 退出码 2，
  不再把 traceback 甩给用户（`replaykit run --cassette nope.json` 之前直接抛
  `FileNotFoundError`，而 `bisect` 却是友好报错）。
- **解释器不再由 PATH 决定**：`-- python agent.py` 里的裸 `python` / `python3` / `py`
  解析为当前解释器。之前 venv 未激活、`pipx run --spec agent-replaykit`、`uvx`、
  CI 里用绝对路径调用时会跑到别的解释器上，agent 里 `import replaykit` 直接
  `ModuleNotFoundError`。显式写绝对路径则照办。

## [0.2.0] - 2026-12-01

### Added
- **`view`：本地可视化查看器**（零依赖、只监听 127.0.0.1、只读）。事件时间线 + 请求/响应/
  原始 JSON 三 tab + diff 模式的首个分歧横幅与字段级 delta 表。端点是一组 JSON，
  方便 IDE 插件复用。之前「定位分歧只能回终端读 JSON」。
- **Node 侧硬断网**：`NODE_OPTIONS=--import=<file-url>` 注入 `guard.mjs`，钩住
  `net.Socket.connect` / `dns.lookup` / `fetch`；file URL 会百分号编码空格，所以项目路径
  带空格也不会炸。`run.json.guards` 如实写出武装了哪些守卫。
- **非 Python 的工具事件上报**：`POST /__replaykit/events`（回放服务器与录制代理都支持），
  配套 `examples/node-agent/replaykit.local.mjs`。Node 的 `tool.call` / `file.write` 与
  Python 落在同一条 egress 上，diff / gate / bisect 一视同仁。
- **真 SDK 回归**：`examples/real-sdk/agent.py` + `tests/test_openai_sdk.py` 用官方
  `openai` SDK（流式 + tools）走 capture → 离线回放，并断言回放期间上游只被打过 1 次。
- **可发布**：`[tool.setuptools.package-data]` 覆盖 `web/*.html` 与 `node_guard/*.cjs`；
  `.github/workflows/release.yml`（Trusted Publishing + wheel 资产断言 + 干净 venv 冒烟）；
  `RELEASING.md` 记录完整步骤与踩坑。
- `capture` / `record` 支持 http.call 与 file.write 事件（此前 record 遇到这两类会直接抛错）。

### Fixed
- 安装后的 wheel 漏了 `node_guard/guard.cjs`，`pip install` 之后 `replaykit run` 会崩；
  现在 `release.yml` 断言资产存在，代码里也降级为「没有 Node 守卫」而不是整条命令失败。
- `Sandbox` 在 Node 路径带空格时无法注入（`NODE_OPTIONS` 不支持带空格的引号路径）。
- suite 模式吞掉 `--isolate`，会把 agent 的写操作落到真实工作区。

## [0.2.0] — 2026-12-03

这一版的目标只有一个：**从「能演示」变成「能接你自己的项目」**。

### Added
- **`capture`：录制代理，语言无关的录制入口**。起一个本地代理，把你的 agent 的
  `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` 指过去，字节流原样转发给真 provider，
  同时录成 cassette。SSE 边转发边按 chunk 解析，并拼回等价的非流式 body。
  `--verify` 会在录完立刻离线回放一次，`matched` 必须等于 `interactions`。
  之前必须先让 Langfuse/OTel 导出 trace，这是最大的上手摩擦点。
- **`gate --suite DIR` / 可重复的 `--cassette`**：一次跑完整个目录、一次出报告、
  一个退出码；JUnit 出 `<testsuites>`，SARIF 每条违规带 cassette 文件名。
  `--baseline-dir` 按文件名配对基线 egress。
- **`compact` + 默认开启的 messages 前缀折叠**：长任务的 messages 是 O(n²) 增长，
  30 步实测 1382KB → 115KB（12×）。新增 `Cassette.expanded_messages()` /
  `raw_body()` 负责还原，`fork` 与指纹计算都走还原后的请求体。
- **跨语言回放**：`examples/node-agent/agent.mjs`（零依赖，Node 18+）用 Python 录出来的
  同一份 cassette 回放，`matched=2 unmatched=0`；`tests/test_node_agent.py` 守护。
- **`action.yml`**：composite GitHub Action，把 gate 报告打到 Job Summary 并用退出码收尾。
- **README 的「语言支持矩阵」与「还不是产品的地方」**：把缺口写清楚，不假装完备。

### Changed
- `tool_call_id` 不再参与请求指纹与语义 diff —— 它是 provider 生成的指针，不是语义；
  带上它会让「换个 SDK 重新生成 id」被误判成行为变化。
- `synthesize_chunks()` 优先沿用响应体里的 tool_call id，避免流式与非流式客户端
  在同一个对话里看到不同 id。
- 输出在管道/CI 下统一 UTF-8，交互终端保留本地编码（Windows GBK 控制台不乱码）。
- `record` 的产物行会打印体积与折叠条数，让「这个 cassette 能不能进 git」一眼可判。

## [0.1.0] — 2026-12-03

首个可用版本。目标不是「又一个 eval 框架」，而是把「非确定性程序怎么调试」这件事
做成一条命令。

### Added
- **cassette v2**：纯 JSON、结构感知脱敏（稳定占位符）、单条 `integrity` + 总 `digest`
  双哈希封签；加载期就报错，而不是回放中途炸。
- **importer**：OTel GenAI（OTLP/JSON）、Langfuse、LangSmith、OpenInference、native JSONL，
  带内容自动探测。
- **离线模型服务器**：OpenAI + Anthropic 兼容端点，请求指纹匹配，SSE 逐 chunk 回放，
  未命中默认 409 并记入 `unmatched`。
- **进程守卫**：`socket.connect`/`getaddrinfo` 拦截非 loopback 目标；冻结
  `time.time`/`perf_counter`/`monotonic`；固定 `random.seed`；`uuid.uuid4` 计数器化；
  `PYTHONHASHSEED=0`。
- **语义 diff**：按事件类型 + 主体名对齐（LCS，超规模自动退化），输出首个分歧、
  JSON-path 级字段 delta、两侧 `state_hash`、以及「模型第几步之后」。
- **gate**：`max_steps` / `max_tool_calls` / `max_cost_usd` / `max_unmatched` /
  `max_blocked_egress` / `must_call` / `must_not_call` / `must_not_write` /
  `allow_exit_codes` / `baseline` + `max_divergence_seq`；输出 text / markdown / JUnit / SARIF。
- **bisect**：真 `git bisect run`，默认在 `git clone --shared` 的临时仓库里跑，
  不打断你的工作区；judge 复用 gate 判定。
- **fork**：换模型 / 改 system prompt / 删步 / 改单步响应，自动重封签并放宽匹配维度。
- **local emit API**：`emit()` / `tool_call()` / `record_file_op()`，未开启采集时是 no-op。
- 69 个单元测试 + 一个不需要任何 API key 的端到端演示（`examples/demo/make_demo.py`）。

### Fixed
- 分区路径 glob：无 `/` 的模式匹配任意层级 basename，前导 `/` 锚定仓库根
  （否则 `upload.py` 会误伤 `src/upload.py`）。
- `--isolate` 下相对 `run_dir` 导致 egress 写到子进程 cwd：统一解析成绝对路径。
