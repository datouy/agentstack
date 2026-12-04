# Support

agentstack 目前是 Beta 技术预览。支持范围以
[docs/compatibility.md](docs/compatibility.md) 为准。

维护者会按可用时间处理问题，普通 Issue 的目标是 7 天内给出首次判断，复杂问题可能更久。
项目不提供商业 SLA；安全报告优先于普通功能和兼容性问题。

- 使用问题、可复现 bug：创建 GitHub Issue，并附版本、操作系统、Python/Node 版本、命令、退出码和已脱敏的 `session.json`。
- 安全漏洞：按 [SECURITY.md](SECURITY.md) 私密报告。
- 功能建议：说明真实 agent 任务、当前 workaround 和期望产物。

不要上传完整 cassette、`plandiff.json` 或 `.agentstack/` 目录后再检查内容。先确认其中没有凭据、prompt、响应、文件内容或内部域名。
