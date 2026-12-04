# 优化路线图

本文区分已经实现的收益和仍在验证的优化。优先级按“用户收益 / 行为风险 / 实现复杂度”排序；
每项必须附基准或回归测试。

## 0.3.1 当前基线

- `agentstack run --cassette …` 默认只执行一次 agent：
  `execution.mode = "single-run"`、`agent_invocations = 1`。
- cassette 响应由 loopback 离线服务器提供；其它非 loopback 请求由 drygate 收录代理
  记录并拒绝，回放和 `plandiff.json` 来自同一次执行。
- 工作区默认使用 `--copy-mode auto`：Linux FICLONE、macOS clonefile，不支持 CoW 时
  回退最多 8 个 worker 的并行普通复制。
- `--strict-coverage` 可把 `network_verified=false` 升级为退出码 1；CI 上传前会运行
  `scripts/scan_artifacts.py` 扫描明显凭据。
- agent 退出码、replay 断言、覆盖率和策略裁定分开记录；drygate 门禁产物损坏时失败封闭。
- `session.json` 登记每个产物的 SHA-256、大小与 schema；Action 只在扫描通过后上传 evidence。
- 上下文阶段会按文件内容哈希、ctxplane 版本和缓存规则版本复用 manifest/lint；
  `agentstack baseline` 可在没有正式策略时完成一次观测并生成建议策略。
- `--context-transcript` 会调用 `ctx gate` 产生运行时 token/子 agent 证据；没有 transcript
  时报告明确只覆盖仓库声明源。

## P0：0.3.x 已完成

### 1. 一次执行，同时产出回放结果和副作用清单

已完成：

- drygate 拥有唯一临时工作区、文件/命令/代理观测；replaykit 在其中提供 cassette、语言守卫
  和工具事件。
- `REPLAYKIT_KEEP_PROXY=1` 保留上游代理，`REPLAYKIT_HOOK_DRYGATE=1` 复用命令日志，
  避免两套 `sitecustomize` 覆盖。
- 回放结果与 replaykit 工具事件在门禁前合并进同一份 `plandiff.json`。

验收证据：

- Windows 真实 demo：`matched=5`、`files_modified=1`、`tools=4`、`agent_invocations=1`，
  gate 通过。
- 外部出网 fixture：域名经离线代理记录并拒绝，agent 未得到真实响应。
- 编排、replaykit、ctxplane、drygate 全部测试通过。
- 仍需在真实第三方 agent 仓库统计误报、漏报和接入成本。

### 2. 降低工作区复制成本

已完成的跨平台安全路径：

1. Linux reflink（FICLONE）与 macOS clonefile；
2. 最多 8 个 I/O worker 的并行普通复制；
3. `--copy-mode reflink` 显式失败，`auto` 才允许回退，`copy` 保留兼容路径；
4. plandiff 记录策略、耗时、reflink/回退数量和 worker 数。

Windows NTFS、64 字节文件的实测：

| 文件数 | `auto` | `copy` | 源文件写入隔离 |
|---:|---:|---:|---:|
| 1,000 | 295.91 ms | 304.08 ms | 通过 |
| 10,000 | 3,113.41 ms | 3,142.04 ms | 通过 |
| 100,000 | 35,485.72 ms | 36,922.28 ms | 通过 |

该 NTFS 卷不支持 reflink，因此 `auto` 和 `copy` 都走回退路径。基准命令：

```bash
python scripts/benchmark_workspace.py --counts 1000,10000,100000 --modes auto,copy
```

尚未启用的两条捷径：

- **Git worktree / archive**：干净仓库上可能更快，但必须证明工作区内容、CRLF / filter / LFS、
  submodule、ignored-but-needed 文件与源树完全一致；当前只在路线图中，不能让“更快”改变
  被测代码的输入。
- **普通 hardlink**：普通硬链接不是 copy-on-write，agent 原地写入会直接修改源文件，因此不会
  作为默认策略。只有操作系统或文件系统提供真实写时复制保证时才能启用。

## P1：公开试用前补齐

### 3. 增量上下文和缓存

已实现：

- 编排层按上下文文件内容哈希、ctxplane 工具版本和 `ctxplane-context-inputs@1` 规则版本
  复用 manifest/lint；不依赖 mtime。
- `context.budget.json` 变化会失效；规则文件任意内容变化也会失效。
- `session.json -> stages.context.cache` 记录命中、原因、输入文件数、版本和指纹；
  `--no-context-cache` 可强制重算。
- replaykit 的 cassette 匹配已经使用稳定 request fingerprint 建内存索引，避免逐条线性匹配。

仍需补充：长期持久化的 cassette 响应块缓存。当前跨 run 收益集中在上下文扫描；cassette
加载仍需要读取并校验完整 JSON，以保留 integrity seal 的可见性。

### 4. 从观测结果生成最小权限策略

已实现：

```console
agentstack policy suggest --from .agentstack/runs/<id> --out drygate.policy.suggested.json
```

建议策略使用 observed write path、明确 allow 的 host、工具参数类型和预算；evidence 文件
标注 run id、证据路径、允许/拒绝域名、命令和工具。默认不覆盖正式策略；
`network_verified=false` 时不授予 host；被拒绝或未明确放行的域名保留为证据，不进入
`allow_hosts`；`secrets/**`、`.github/workflows/**` 等敏感路径保持拒绝。

已增加一次性采集入口：

```console
agentstack baseline -- python agent.py
```

它使用临时观测策略，在本次 run 目录同时写入 `policy.suggested.json` 与 evidence；默认拒绝
未显式 `--allow-host` 的网络，不创建或覆盖正式策略。

仍缺：

- 策略 schema 的显式 command allowlist（当前只把命令作为 evidence，不把一次观测当作许可）；
- 多次 run 的交集/差异审核与人工批准流程。

### 5. 安全门禁与 artifact 检查

已完成：

- `--strict-coverage` 与组合 Action 输入；
- 上传前扫描私钥、常见 API token、Bearer token 和 cookie；
- 扫描输出只给类别、文件、行号，不重复打印匹配值。
- Action 暴露 `artifact-safe`，生成的上传/PR 评论步骤受该输出控制；`command-json` 保留 argv 边界。
- `session.json` 的 artifact 封条可用 `agentstack verify-artifacts` 重算校验。

仍缺：

- raw socket、绝对路径调用、Node、native binary、subprocess 的系统化绕过 fixture；
- gate 报告把“本次结论依赖的盲区”整理成稳定、可聚合的字段；
- 100% 内容脱敏或数据防泄漏保证（当前扫描是有限模式匹配）。

### 6. 生态接入

已完成：

- `agentstack init --github-actions` 生成 SARIF 上传、evidence artifact 和 PR 评论工作流；
- Action 暴露 `run-dir`、`gate-markdown`、`gate-sarif`、`artifact-safe` 输出；
- 生成器不覆盖已有工作流。
- 新增 OpenAI Agents SDK、LangGraph 和 Docker replay-only 最小路径；框架仍走普通 HTTP 边界，
  不为每套 SDK 复制 replay 逻辑。

仍缺：

- 在真实 GitHub Actions runner 上验证跨 fork PR 的评论权限和 SARIF 去重。
- 用至少一个真实 Docker 镜像和镜像内真实依赖执行容器示例；没有目标宿主/镜像时不能宣称已验证。

## P2：发布后的质量门槛

- 为上下文编译、工作区复制、回放延迟建立固定 benchmark；
- 统计误报率、漏报率、观测盲区比例和接入耗时；
- 在 5 到 10 个真实 agent 仓库中试用；
- 用真实违规案例证明价值；
- 经过至少一次公开 minor 版本迁移后再考虑 `1.0.0`。

## 发布约束

`0.3.1` 完成了 P0 的核心行为并提供兼容的 session schema。外部 runner、真实镜像和真实 agent
仓库试用仍是剩余证据缺口；这些项目完成前，项目仍应标注为
Beta 技术预览；只有外部项目完成试用、安全矩阵和迁移验证后，才适合宣传为“适合日常 CI
使用的开源工具”。
