# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Planned
- `max_duplicate_ratio` / `max_stale` 真正参与 gate（当前只解析、不判定）
- 更多 transcript 适配器（aider、Cline、Cursor），保持零依赖的宽松解析
- `ctx build --write-native`：把 manifest 单向生成为各工具原生格式并对比落盘内容

## [0.1.1] - 2026-12-03

### Changed
- CLI 错误边界：可预期的错误（缺文件 / 坏 JSON / 参数不成立）输出一行可操作的说明 +
  退出码 2；未预期异常打印 `internal error` 并同样以 2 退出（不会让 CI 把崩溃误读成
  「有违规」）；`--debug` 才打印完整 traceback。

### Added
- `tests/test_cli_errors.py`（4 条）：`--debug` 开关、未预期异常不出 traceback、
  缺文件时给出 `找不到文件: <path>`。

## [0.1.0] - 2026-05-01

### Added
- `ctx init`：写 `context.manifest.json` + `context.budget.json` 模板；目标已存在时退出码 2、不覆盖。
- `ctx build`（别名 `ctx manifest`）：扫描 `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` / `.cursorrules` / `.cursor/rules/*.mdc` / `.clinerules` / `.github/copilot-instructions.md` / `docs/adr/*.md` / `**/SKILL.md` / `mcp.json` / `.ctx/repomap.md`，编译出 11 字段的 manifest entry。
- 自写 YAML 子集 front-matter 解析器（标量 / 行内序列 / 一层缩进列表 / 一层嵌套映射），零依赖。
- 指令归一化模型 `(target, polarity, strength)`，覆盖 11 类 target，含中英否定词表。
- `ctx lint` 七项检查：`CONFLICT_DIRECTIVE`（error）、`STALE_PATH`、`STALE_COMMAND`、`VAGUE_RULE`、`DUPLICATE_RULE`、`MANIFEST_DRIFT`、`BUDGET_EXCEEDED`；支持 `--strict`、`--only`、`--out`，输出 text / JSON / SARIF 2.1.0。
- `ctx measure`：按语义来源（rule/adr/skill/mcp/repomap/code）归因 token，跨文件重复段落占比（5-gram shingle Jaccard），dead weight 清单（duplicate / vague / stale / scope 永不匹配）。
- `ctx trace`：宽松解析 Claude Code 风格 JSONL，按 agent / subagent / worktree 分账 input / cache_read / cache_creation / output / steps / context_size，支持 `--per-agent-limit`。
- `ctx gate`：lint error + 预算 + 分账综合门禁，输出 PR comment markdown（表格 + 复现命令 + 折叠详情）、SARIF、JUnit XML、JSON；退出码 0/1/2。
- `ctx handoff`：结构化 `handoff.json`（goal / rules / adr_refs / changed_files / consumed / open_questions），供 A2A / OpenAI Handoffs 读取。
- `ctx explain`：模拟加载器，输出被选中的段落顺序、被裁段落及原因、总 token。
- `ctx doctor`：环境自检（python 版本、源文件数、git、manifest 漂移、预算）。
- `examples/demo-repo`：故意制造 4 类冲突、超预算、stale path/command、vague 规则的演示仓库，附样例 transcript。
- 157 个 unittest，零第三方依赖；CI 在 `windows-latest` + `ubuntu-latest` 上跑 `python -m unittest discover -s tests -t .`。
