# Manifest / Budget / Handoff 格式说明

三个文件都由 ctxplane 生成，都是 UTF-8、LF 换行、`indent=2` 的 JSON，**建议全部提交到 git**（它们是这份控制面的锁文件）。

- `context.manifest.json` — 编译产物（`schema: ctxplane/manifest/v1`）
- `context.budget.json` — 人写的预算（`schema: ctxplane/budget/v1`）
- `handoff.json` — 给下一个 agent 的交接（`schema: ctxplane/handoff/v1`）

---

## 1. `context.manifest.json`

```json
{
  "schema": "ctxplane/manifest/v1",
  "generated_at": "2026-05-01T09:00:00Z",
  "tool": { "name": "ctxplane", "version": "0.1.0" },
  "root": ".",
  "entries": [ /* Entry[] */ ],
  "stats": {
    "entries": 11,
    "by_kind": { "rule": 7, "adr": 1, "skill": 1, "mcp": 1, "repomap": 1 },
    "total_tokens_est": 796
  }
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `schema` | string | 固定 `ctxplane/manifest/v1`；消费方应按此字段分支 |
| `generated_at` | string | UTC ISO8601，秒精度；用于展示与漂移提示，**不参与**是否漂移的判定 |
| `tool` | object | `{name, version}`，写 manifest 的工具与版本 |
| `root` | string | 恒为 `"."`，所有 `path` 都是相对仓库根的 POSIX 路径 |
| `entries` | Entry[] | 见下 |
| `stats` | object | 汇总，纯派生数据（可重算，不要当成唯一真相） |

### 1.1 Entry

```json
{
  "id": "rule:AGENTS.md",
  "path": "AGENTS.md",
  "kind": "rule",
  "scope": ["**/*"],
  "priority": 100,
  "tokens_est": 149,
  "hash": "5f1c0d2a9b7e",
  "front_matter": { "priority": 100 },
  "headings": ["Style", "Tests"],
  "provenance": { "generated_at": "2026-05-01T09:00:00Z", "tool": "ctxplane", "version": "0.1.0" },
  "directives": [
    { "text": "Always use tabs.", "target": "indentation", "polarity": 1, "strength": "hard", "line": 7 }
  ]
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | string | `"{kind}:{path}"`，同名冲突时追加 `#2`。稳定、可做引用键 |
| `path` | string | 相对仓库根的 POSIX 路径 |
| `kind` | enum | `rule` \| `adr` \| `skill` \| `mcp` \| `repomap` |
| `scope` | string[] | glob 列表；来自 front-matter `globs:` / `paths:` / `scope:`，否则 `["**/*"]` |
| `priority` | int | front-matter `priority:` 优先；否则按 kind 默认：rule 100 / skill 70 / adr 60 / mcp 50 / repomap 30 |
| `tokens_est` | int | **估算值**，只统计 body（不含 front-matter）。见 README 校准一节 |
| `hash` | string | 原始全文（含 front-matter）sha256 的**前 12 位**，用于漂移检测 |
| `front_matter` | object | 解析后的 front-matter（只保留 JSON 可序列化的值）；`mcp.json` 会补 `servers: string[]` |
| `headings` | string[] | body 里的 markdown 标题文本（不含 `#`），代码块内的 `#` 不算 |
| `provenance` | object | 生成时间 / 工具 / 版本 |
| `directives` | object[] | 抽取出的指令，见 1.3 |

### 1.2 front-matter 支持的 YAML 子集

```yaml
---
description: Review pull requests          # 标量
globs: ["src/**/*.py", "tests/**"]        # 行内序列
priority: 80                              # 整数
enabled: true                             # 布尔
paths:                                    # 一层缩进的块序列
  - src/
  - docs/
meta:                                     # 一层嵌套映射
  owner: me
---
```

- 支持：`key: value`、`key: [a, "b"]`、`key:` + `- item`、一层缩进映射、`#` 注释、单/双引号。
- 不支持（并且**不会崩**）：更深嵌套（抛 `FrontMatterError`，由调用方降级为「无 front-matter」）、多行 `|` / `>`、锚点、标签。
- 契约：坏 front-matter 只会让 `front_matter` 变空、`scope` 回退到 `["**/*"]`，不会让 build 失败。

### 1.3 directive 归一化模型

```
directive = (target, polarity, strength)
```

| target | polarity `+1` 含义 | polarity `-1` 含义 |
|---|---|---|
| `indentation` | tabs | spaces |
| `tests` | 写 / 跑测试 | 跳过测试 |
| `types` | 用类型注解 | 不用 |
| `comments` | 写注释 | 不写 |
| `formatting` | 跑格式化器 | 不跑 / 手工排版 |
| `dependencies` | 允许新依赖 | 不加依赖 |
| `commits` | 自动提交 | 不提交 |
| `error_handling` | 显式处理错误 | 忽略错误 |
| `logging` | 加日志 | 不加日志 |
| `language` | 中文回复 | 英文回复 |
| `scope_of_change` | 最小改动 | 大范围重构 |

`strength`：`hard`（must / always / never / 必须 / 严禁 / 禁止 / 一律 …）或 `soft`。
极性翻转词：`never` / `not` / `don't` / `doesn't` / `avoid` / `without` / `omit` / `disable` / `不要` / `禁止` / `严禁` / `不得` / `无需` / `避免` / `切勿` 等。匹配到的方向短语会先从句中移除再数否定词，`no tests` 因此不会被翻转两次。

**冲突判定**：同 `target` + 反极性 + scope 重叠 → `CONFLICT_DIRECTIVE`（error）。

---

## 2. `context.budget.json`

```json
{
  "schema": "ctxplane/budget/v1",
  "max_context_tokens": 60000,
  "per_file_tokens": 8000,
  "per_agent_limit": 200000,
  "warn_at_pct": 80,
  "on_exceed": "fail",
  "max_duplicate_ratio": 0.35,
  "max_stale": 0,
  "max_steps": 400,
  "per_agent": { "reviewer": 120000 }
}
```

| 字段 | 默认 | 作用 |
|---|---|---|
| `max_context_tokens` | 60000 | 全部 entry 合计；超 → `BUDGET_EXCEEDED` error |
| `per_file_tokens` | 8000 | 单文件；超 → warning |
| `per_agent_limit` | 200000 | `ctx trace` / `ctx gate` 的 per-agent 上限 |
| `per_agent` | `{}` | 按 agent 名覆盖上限 |
| `warn_at_pct` | 80 | 用量达到该百分比 → warning（预算与 per-agent 都用） |
| `on_exceed` | `fail` | `fail` \| `warn` \| `restart-from-summary`（后两者不改变退出码语义，供编排器读取） |
| `max_duplicate_ratio` | 0.35 | 预留：`measure` 的重复率阈值 |
| `max_stale` | 0 | 预留：允许的 stale 数量 |
| `max_steps` | 400 | per-agent step 上限，超出 → warning |

缺失文件 = 全部默认值 + 一条 stderr 提示；非法 JSON → `BudgetError`，CLI 退出码 2；字段类型不对 → 降级为默认值 + warning（不失败）。

---

## 3. `handoff.json`

```json
{
  "schema": "ctxplane/handoff/v1",
  "generated_at": "2026-05-01T09:12:31Z",
  "tool": { "name": "ctxplane", "version": "0.1.0" },
  "goal": "split the parser into planner/builder",
  "manifest": { "path": "context.manifest.json", "built_at": "...", "in_sync": true,
                "entries": 11, "total_tokens_est": 796 },
  "rules": [ { "id": "skill:skills/review/SKILL.md", "path": "...", "kind": "skill",
               "priority": 120, "hash": "...", "tokens_est": 54, "scope": ["docs/**"] } ],
  "adr_refs": [ { "path": "docs/adr/0001-use-tabs.md", "title": "ADR 0001 - Tabs over spaces",
                  "status": null, "deciders": null, "hash": "..." } ],
  "changed_files": [ { "status": "M", "path": "src/app.py" } ],
  "consumed": { "transcript": "...", "total_tokens": 17803, "steps": 9,
                "agents": [ { "agent": "planner", "total_tokens": 11703,
                              "steps": 4, "context_size": 3380 } ] },
  "open_questions": [ { "path": "AGENTS.md", "line": 24,
                        "text": "Should the parser be rewritten in Rust before v1?" } ],
  "next_steps": [ "..." ]
}
```

- `rules` 按 priority 降序取前 N 条（`--top`，默认 10）。
- `changed_files` 来自 `git status --porcelain`；git 不可用或不是仓库时是 `[]`，不报错。
- `consumed` 仅在传 `--transcript` 时有内容，否则是 `{}`。
- `open_questions` 支持两种写法：`## Open questions` / `## 未决问题` 标题段落，或 `<!-- ctx:open -->` … `<!-- /ctx:open -->` 包裹块。

---

## 4. lint finding 代码

每个 finding：`code` / `severity` / `path` / `line` / `message` / `evidence` / `suggestion`。

### CONFLICT_DIRECTIVE

两条指令在同一 target 上要求相反方向，且 scope 重叠。`severity=error`。
裁决建议 = 保留 priority 更高的一方；finding 落在应被修改的一方。

### STALE_PATH

规则里反引号包裹的相对路径已不存在。过滤掉 URL、含通配符的 glob、以 `/` 或盘符开头的绝对路径、命令名、纯数字版本号。`severity=warning`。

### STALE_COMMAND

- `npm run x` / `pnpm run x` / `yarn run x` → 查 `package.json.scripts`（没有 `package.json` 直接报）
- `make y` → 查 `Makefile` / `makefile` / `GNUmakefile` 目标
- `python -m z` → 查仓库内模块（`z.py`、`z/__init__.py`、`src/z.py`）或标准库白名单
- 裸 `pytest` → 查 `tests/`、`test/`、`pytest.ini`、`tox.ini`、`conftest.py`

`severity=warning`。

### VAGUE_RULE

命中「follow best practices / 遵循最佳实践 / write clean code / 代码要优雅 / use common sense / be careful …」。`severity=warning`。

### DUPLICATE_RULE

跨文件：归一化文本相同，或词级 Jaccard ≥ 0.85。suggestion 明确「保留哪份、删哪份」，排序规则 `(-priority, 路径深度, 是否点文件, 路径)`。`severity=warning`。

### MANIFEST_DRIFT

manifest 缺失、哈希不一致、文件已删、文件新增未登记。`severity=warning`。

### BUDGET_EXCEEDED

全局超 `max_context_tokens` → `error`；单文件超 `per_file_tokens` → `warning`；达到 `warn_at_pct` → `warning`。

---

## 5. 退出码

| 码 | 含义 |
|---|---|
| 0 | 通过 |
| 1 | 有违规（lint 有 error；`--strict` 时 warning 也算；gate 任一 check 失败；trace 有超限） |
| 2 | 用错（参数非法、路径不存在、budget/transcript 无法解析、init 目标已存在） |

## 6. SARIF 映射

`ctx lint --format sarif` 与 `ctx gate --format sarif` 输出 SARIF **2.1.0**：

- `runs[0].tool.driver.name = "ctxplane"`，`rules[]` 带 `id` / `shortDescription` / `defaultConfiguration.level`
- `results[].ruleId` = finding code，`level` = severity，`locations[0].physicalLocation.artifactLocation.uri` = 相对路径，`region.startLine` ≥ 1
- budget / trace 的失败会合成为 `BUDGET_EXCEEDED` / `TOKEN_OVER_BUDGET` 两条 synthetic result
