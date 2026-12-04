# 敏感产物说明

agentstack 生成的 evidence 文件用于复现和审计，因此可能包含敏感内容。

| 文件 | 可能包含 | 默认建议 |
|---|---|---|
| cassette | prompt、模型响应、工具定义、请求头占位符、网络目标 | 提交前人工检查 |
| `egress.jsonl` | 请求路径、响应摘要和语义事件 | 不公开上传 |
| `plandiff.json` | 文件差异、命令 argv、工具参数、网络域名 | 不公开上传，除非已审查 |
| `session.json` | 完整命令、工作区路径、Git 信息、版本 | 可共享已脱敏摘要 |
| `summary.md` / `gate.md` | 违规对象和策略信息 | 检查后再贴 PR |
| `drygate.policy.suggested.evidence.json` | 观测域名、命令 argv、工具参数、工作区路径 | 默认按内部材料处理 |
| `.agentstack/cache/context.json` | 规则路径、manifest 元数据、lint finding/evidence | 可随时删除以强制重扫；公开前仍需检查 |
| `stdout.log` / stage logs | agent 自己的输出，未做通用脱敏 | 默认视为敏感 |

`replaykit` 会按字段名和常见凭据格式替换密钥、cookie 和 session id，但这只是结构化 best-effort 脱敏。它无法可靠识别 prompt、源代码、客户数据或自定义密钥格式。

因此：

- 不要把 `.agentstack/` 整个目录直接提交到公共仓库。
- 不要把真实生产 cassette 上传到公开 Issue。
- 在 GitHub Actions 上传 artifact 前，确认 artifact 的可见性和保留策略。
- 发现未脱敏凭据时，先轮换凭据，再删除或重写历史，不要只删除当前文件。

## 自动扫描

主仓库 CI 在上传 demo evidence 前运行：

```bash
python scripts/scan_artifacts.py path/to/run-a path/to/run-b
```

扫描覆盖私钥头、OpenAI / Anthropic / GitHub / AWS / Slack token、Bearer token 和
`Cookie` / `Set-Cookie`。命中时只输出类别、文件和行号，不重复打印匹配值。

这是发布前防线，不是数据防泄漏系统：大于 8 MiB 的文件、二进制文件和自定义密钥格式
默认不扫描，其他未知敏感字段仍可能漏过。扫描通过不等于允许公开上传，artifact 的可见性
和保留策略仍需人工确认。
