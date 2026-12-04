# Security policy

agentstack 处理 agent 网络请求、命令、文件变化和策略判定，安全问题按高优先级处理。

## 报告漏洞

请不要在公开 Issue 中发布以下内容：

- 可绕过 `drygate` 策略判定的最小复现
- 可绕过 `replaykit` 断网守卫的原生代码
- 任意文件写入、命令注入或代理转发漏洞
- 未脱敏的 API key、cookie、prompt、响应或私有仓库内容
- GitHub Action 中可由 PR 内容触发的代码执行

请使用 GitHub 仓库的 **Security → Report a vulnerability** 私密披露入口。首次报告中请说明影响版本、运行平台、复现步骤和实际影响；不要附带真实生产凭据。

维护者收到报告后会先确认影响范围和是否需要短期缓解。目标是 3 个工作日内完成首次响应；这是维护目标，不构成商业 SLA。在修复发布前，请不要公开利用细节。

## 安全边界

- `drygate` 是 best-effort 观测和策略门禁，不是内核级沙箱。
- `replaykit` 的 Python/Node 守卫不能替代容器、网络命名空间或 seccomp。
- Go、Rust、Java、原生二进制和绝对路径调用可能不被观测。
- `network_verified=false` 或 `observations.coverage.unobserved_runtimes` 非空时，不应把空网络清单解释为“没有出网”。
- `.agentstack/` 产物、cassette 和 `plandiff.json` 可能包含命令参数、文件差异、prompt、响应和网络目标。提交或上传前必须检查脱敏结果。

详细支持范围见 [docs/compatibility.md](docs/compatibility.md)，敏感数据说明见
[docs/sensitive-artifacts.md](docs/sensitive-artifacts.md)。
