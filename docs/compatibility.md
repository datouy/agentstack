# 兼容性与支持矩阵

## 状态

agentstack 当前为 `0.x` Beta。`0.3.1` 的默认执行方式从两次启动改为一次启动，但
`agentstack/session@1` schema 不变。CLI 主命令、发行名和产物 schema 在 `1.0` 前仍可能
发生破坏性变化；每次变化必须写入 CHANGELOG，并尽可能提供一个 minor 版本的迁移窗口。

## Python

| 组件 | Python 3.10 | Python 3.12 | Python 3.13 |
|---|---:|---:|---:|
| `agentstack` 编排层 | 支持 | 支持 | 支持 |
| `ctxplane` | 支持 | 支持 | 支持 |
| `replaykit` | 支持 | 支持 | 支持 |
| `drygate` | 支持 | 支持 | 支持 |

CI 在 Ubuntu 和 Windows 上覆盖编排层；三个子包的完整测试也在两个操作系统的 Python 3.12
上运行。Windows 的 Linux 容器、Node 守卫和文件系统 CoW 能力仍各自取决于宿主环境。

## 运行时观测矩阵

| 运行时 | 离线回放断网 | 文件变化 | 网络目标 | 命令 |
|---|---|---|---|---|
| Python | socket hook + 代理 | 支持 | 支持，受 hook/代理覆盖影响 | 支持 |
| Node | 可用时由 Node guard 覆盖 | 支持 | 受 guard 和代理覆盖影响 | 支持 |
| Go / Rust / Java / 原生二进制 | 无硬断网保证 | 支持 | 可能无法观测 | 仅 PATH shim 可观测 |

绝对路径调用、动态加载、直接 raw socket、未经过 PATH 的子进程和未挂钩运行时可能绕过观测。产物中的 `observations.coverage` 和 `observations.limits` 是判断本次证据是否完整的第一依据。

## 门禁语义

- `execution.command_status=failed`：agent 退出码不在 `--allow-exit-code` 与断言文件共同允许的
  集合内。它先于 replay 断言、覆盖率、策略和漂移判定，最终 `verdict.status=execution` / 退出码 1。
- replay 断言失败：`verdict.status=replay_assertions` / 退出码 1；断言只读已保存的
  `replay/run.json` 与 `replay/egress.jsonl`，不会启动第二次 agent。
- drygate JSON、Markdown、SARIF 任一缺失或损坏：环境错误，退出码 2；不会降级成 pass。
- `network_verified=false`：本次网络证据不完整。默认报 `N003` warning；加
  `agentstack run --strict-coverage`（或 Action 的 `strict-coverage: true`）会把退出码改为 1。
- `unobserved_runtimes` 非空：至少有一个运行时的网络行为没有被完整观测。
- `workdir_mode=copy`：观测在临时副本上执行，文件路径按相对路径读取。
- `workspace_copy.mode=reflink`：文件系统支持 copy-on-write；`auto` 回退到普通复制时会
  在 `copied` / `reflinked` / `workers` 中写明实际路径。
- 工作区不是 Git 仓库或存在未提交变化：`session.json` 会记录一致性告警，不能把该 run 固定到唯一 commit。

## 产物兼容性

- `agentstack/session@1`：`0.2.x` 与 `0.3.x` 均可读取；`0.3.x` 新增
  `execution.mode = "single-run"`，旧 session 的 `"separate-runs"` 仍可解释。`0.3.1`
  新增可选 `artifact_integrity`；旧文件可读，但 `verify-artifacts` 会标为 unverifiable。
- 上下文缓存位于 `.agentstack/cache/context.json`，可按需删除；缓存键包含文件内容、ctxplane
  版本和 `ctxplane-context-inputs@1` 规则版本，schema 或规则升级后自动 miss。
- `replaykit/cassette@2`：当前 cassette schema；迁移器尚未提供。
- `ctxplane/manifest/v1`、`ctxplane/lint/v1`、`ctxplane/gate/v1`、`replaykit/run@1`、
  `replaykit/gate@1`、`drygate/plandiff@1` 和 `drygate/verdict@1` 按各自 README 记录。
- `context.manifest.json` 只表示声明源编译结果。`--context-transcript` 增加
  `ctxplane/gate/v1` 运行时证据；`ctx explain` 仍是模拟加载策略，不是工具内部加载证明。
- 策略文件未知字段直接报错，避免拼写错误导致权限静默放宽。

## 不适用场景

- 需要不可绕过的安全沙箱、内核级网络隔离或恶意代码执行隔离。
- 需要审计所有语言和所有原生进程的完整网络流量。
- 需要把 Docker/云沙箱声明为已经由本项目验证：仓库只提供 replay-only 容器示例，实际镜像、
  文件系统与云服务权限必须由使用者在目标环境验证。
- 需要把 token 估算当作模型账单。
- 未经检查就把 cassette、报告或日志上传到公共仓库。
