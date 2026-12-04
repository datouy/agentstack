# ctxplane

**Agent Context Control Plane** — 把散落在仓库里的 `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` / `.cursor/rules/*.mdc` / skills / MCP 描述 / ADR / repo-map 编译成一份 `context.manifest.json`，做跨工具**语义冲突**与**漂移**检查，按**语义来源**归因 token，按 agent/subagent 做**运行时**分账，并在 CI 上把预算与规则变成门禁。

> 一句话：别的工具回答「这个包多大」，ctxplane 回答「**谁让包变大、哪条规则该裁、这轮重发了多少、下一棒 agent 继承哪份约束**」。

[![CI](https://github.com/datouy/ctxplane/actions/workflows/ci.yml/badge.svg)](https://github.com/datouy/ctxplane/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/runtime%20deps-0-brightgreen.svg)](#只依赖标准库)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-163%20passing-brightgreen.svg)](#测试)

---

## 为什么做这个（以及为什么不是「又一个 token counter」）

静态 token 计数**已经不是空白**：Repomix 有 `--token-count-tree` 与 `output.tokenBudget`（超预算非零退出），code2prompt 自带 token 计数，aider 有 `--map-tokens`（默认 1k）。所以 ctxplane 的卖点是三件别人没做完的事：

| 能力 | Repomix | code2prompt | agnix | claude-faf-mcp | **ctxplane** |
|---|---|---|---|---|---|
| 静态 token 计数 / 预算退出 | ✅ `--token-count-tree`、`output.tokenBudget` | ✅ | 部分 | ❌ | ✅ 按**语义来源**归因，不只是文件粒度 |
| 按 semantic source（rule/adr/skill/mcp/repomap/code）归因 | ❌ 只按文件 | ❌ | ❌ | ❌ | ✅ `ctx measure` |
| **跨文件**互斥指令检测（AGENTS.md vs CLAUDE.md vs .cursorrules） | ❌ | ❌ | 作者列为 open problem（508 ★ / 156 规则） | ❌ | ✅ `CONFLICT_DIRECTIVE`，带 priority 与裁决建议 |
| 规则 → 文件系统漂移（stale path / stale command） | ❌ | ❌ | 部分 | ❌ | ✅ 结合 `package.json` / `Makefile` 实际内容 |
| 规则 → manifest 落盘漂移 | ❌ | ❌ | ❌ | 单向生成，无回读校验 | ✅ `MANIFEST_DRIFT` |
| **运行时**按 agent / subagent / worktree 分账 | ❌ | ❌ | ❌ | ❌ | ✅ `ctx trace`，读 Claude Code 风格 transcript |
| 结构化 handoff（A2A / OpenAI Handoffs 可读） | ❌ | ❌ | ❌ | ❌ | ✅ `ctx handoff` |
| CI 门禁输出 PR comment / SARIF / JUnit | 仅退出码 | ❌ | 部分 | ❌ | ✅ `ctx gate`，零账号零后端 |
| 「模拟加载器会选什么」的解析视图 | ❌ | ❌ | ❌ | ❌ | ⚠️ `ctx explain`（近似模拟，含被裁原因） |

数据来源：Repomix README 的 `--token-count-tree` / `output.tokenBudget` / `--compress`；[aider repomap 文档](https://aider.chat/docs/repomap.html) 的 `--map-tokens` 默认 1k；[agnix](https://github.com/agent-sh/agnix) 508 ★ / 156 条规则；[claude-faf-mcp](https://github.com/Wolfe-Jam/claude-faf-mcp) 23 ★ 只做单向生成；[agentsmd/agents.md](https://github.com/agentsmd/agents.md) 25,823 ★、官网称 60k+ 项目采用。

需求侧证据（真实抱怨，不是想象）：

- [Claude Code #106025](https://github.com/anthropics/claude-code/issues/106025)：单次运行 2.41B tokens、98% cache reads，*"no per-agent token count, no context size, no step limit"* → `ctx trace`。
- [Claude Code #107519](https://github.com/anthropics/claude-code/issues/107519)：`CLAUDE.md` 与 auto-memory 规则冲突，*"The model silently followed one and did not tell the user"* → `CONFLICT_DIRECTIVE`。
- [Claude Code #99208](https://github.com/anthropics/claude-code/issues/99208)（context window viewer）、[#104568](https://github.com/anthropics/claude-code/issues/104568)（*"I have to manually partition work by file"*）→ `ctx explain` + `ctx handoff`。
- HN 47245015：规则写成「follow best practices」等于没写 → `VAGUE_RULE`。

---

## 只依赖标准库

`dependencies = []`。没有 pyyaml（自带极简 YAML 子集解析器）、没有 tiktoken（用确定性估算）、没有 requests（不联网）、没有 pytest（unittest）、没有 rich（自己排版）。Python 3.10+。

---

## 30 秒演示

仓库自带一个**故意有病**的小仓库 `examples/demo-repo`：11 个上下文源、796 tokens 估算、预算 600，四类冲突、一条 vague 规则、一条过期路径、两条跑不通的命令。

```bash
cd examples/demo-repo
python ../../run.py init        # 或在已有仓库里直接 build
python ../../run.py build
```

```
ctxplane build - .../examples/demo-repo
  entries      11
  by kind      adr=1, mcp=1, repomap=1, rule=7, skill=1
  tokens_est   796  (132.7% of max_context_tokens=600)
  manifest     .../examples/demo-repo/context.manifest.json
```

```bash
python ../../run.py lint
```

```
.clinerules:3: ERROR   CONFLICT_DIRECTIVE: indentation: CLAUDE.md:8 requires indentation=-1 (spaces) while .clinerules:3 requires indentation=+1 (tabs) (2 conflicting pair(s))
    evidence: Use 4 spaces || Always use tabs for indentation in this repository.
    fix: Make CLAUDE.md (priority 100) the single source of truth and delete or re-scope the indentation rule in .clinerules (priority 100). Overlapping 'globs:' is what lets both rules reach the same agent.
AGENTS.md:15: ERROR   CONFLICT_DIRECTIVE: tests: CLAUDE.md:9 requires tests=+1 (write tests) while AGENTS.md:15 requires tests=-1 (skip tests)
    evidence: Always add unit tests for every new function you write. || Never add unit tests for utility scripts
...
AGENTS.md:11: WARNING VAGUE_RULE: rule is not actionable: matches 'follow best practices'
AGENTS.md:16: WARNING STALE_COMMAND: command `npm run test:unit` cannot run: package.json has no script named 'test:unit' (has: lint, test)
AGENTS.md:20: WARNING STALE_PATH: referenced path `src/legacy/parser_old.py` does not exist in the repository

summary: 16 error(s), 8 warning(s), 0 info  |  files=11  tokens_est=796
by code: BUDGET_EXCEEDED=1  CONFLICT_DIRECTIVE=15  DUPLICATE_RULE=4  STALE_COMMAND=2  STALE_PATH=1  VAGUE_RULE=1
```

> 同一条规则同时存在于 `AGENTS.md` 与 `.clinerules`（`DUPLICATE_RULE` 会告诉你去掉哪份、保留哪份）；`CLAUDE.md` 说用空格、`AGENTS.md` 说用 tab —— 两个工具读到的是两个世界。

`ctx measure`（按语义来源归因）：

```
source      files   tokens~   share
-----------------------------------
rule            7       457   39.9%
adr             1        97    8.5%
skill           1        54    4.7%
mcp             1        99    8.6%
repomap         1        89    7.8%
code            4       350   30.5%
-----------------------------------
total                  1146  100.0%

cross-file duplicate paragraphs: 8.5% (68 tokens~ of the rule plane, 3 near-duplicate pair(s), 5-gram Jaccard >= 0.85)

dead weight (7 item(s)):
  [stale] AGENTS.md:16 (~15 tokens~) command `npm run test:unit` cannot run: ...
  [vague] AGENTS.md:11 (~14 tokens~) rule is not actionable: matches 'follow best practices'
  [duplicate] CLAUDE.md:9 (~14 tokens~) paragraph duplicates .github/copilot-instructions.md:3 (similarity 1.00)
  ...
```

`ctx trace`（运行时按 agent 分账，读 `examples/demo-repo/traces/session.jsonl`）：

```
agent                      input   cache_r  cache_w   output     total  steps       ctx  cache%
-----------------------------------------------------------------------------------------------
planner                      338      9700      800      865     11703      4      3380   89.5%
builder                      105      3200      120      360      3785      3      1320   93.4%
reviewer                     115      1700        0      500      2315      2      1195   93.7%
-----------------------------------------------------------------------------------------------
total                        558     14600      920     1725     17803      9

budget alerts:
  WARNING planner: 11703 tokens / limit 12000 (97.5%)
  ERROR   reviewer: 2315 tokens / limit 1500 (154.3%)

warn: 1 malformed line(s) skipped (loose parsing)
```

`ctx explain src/app.py`（演示点：按常见 scope/priority/budget 策略模拟会选什么，以及**为什么**被裁。它不是具体 agent 产品内部加载器的证明）：

```
KEPT (in the order the loader emits them)
  1. [100] rule     .clinerules  23 tokens~  scope=['**/*']
  2. [100] rule     .cursorrules  36 tokens~  scope=['**/*']
  ...
CUT (and why)
  - [120] skill    skills/review/SKILL.md  reason=scope_mismatch
  - [ 80] rule     .cursor/rules/style.mdc  reason=over_budget
       dropped L10   (13 tokens~) - Do not write comments, the code should explain itself.
  - [ 50] mcp      mcp.json  reason=over_budget
```

`ctx gate`（CI 只跑这一条）：

```
## ctxplane gate - **FAIL**

`16 error(s)` | `8 warning(s)` | `0 info` | context plane `~796 / 600 tokens` (132.7%)

| check | status | detail |
|---|---|---|
| lint | FAIL | 16 error(s), 8 warning(s), 0 info across 11 source(s) |
| budget | FAIL | 796 tokens~ > max_context_tokens 600 (132.7%) |
| trace | FAIL | 3 agent(s), 17803 tokens, 9 step(s), 1 over limit |

<details><summary>FAIL lint - 24 item(s)</summary>
...
</details>

### reproduce locally
```

退出码 `0` 通过 / `1` 违规 / `2` 用错。

---

## 安装与运行（四种方式，都不需要第三方包）

```bash
# 1) 免安装，直接 `python -m`（根目录的引导包把 src/ 挂上 sys.path）
cd ctxplane
python -m ctxplane build --dir examples/demo-repo
python -m ctxplane lint  --dir examples/demo-repo

# 2) 免安装，用 run.py（等价，显式 sys.path 注入）
python run.py build --dir examples/demo-repo

# 3) 安装，拿到 `ctx` 命令
pip install -e .
ctx --version

# 4) 或者显式给 PYTHONPATH（等价于方式 1 的显式版）
PYTHONPATH=src python -m ctxplane lint
```

> **PyPI 上还没有 `ctxplane`**（名字查过是空的，发布流程还没走）。现在请用上面四种方式之一；
> 发布后会加上 `pip install ctxplane`，版本节奏见 [CHANGELOG.md](CHANGELOG.md)。

在**你自己的仓库里**：

```bash
cd /path/to/your/repo
python /path/to/ctxplane/run.py init      # 写 context.manifest.json + context.budget.json 模板
python /path/to/ctxplane/run.py build     # 编译所有上下文源
python /path/to/ctxplane/run.py lint --strict
```

`init` 已存在文件时**不覆盖**，退出码 `2` 并提示。

---

## 命令表

| 命令 | 作用 | 关键参数 | 退出码 |
|---|---|---|---|
| `ctx init` | 写 `context.manifest.json` + `context.budget.json` 模板 | `--dir/-C` | 0 成功 / 2 已存在 |
| `ctx build`（别名 `ctx manifest`） | 扫描全部上下文源并编译 manifest | `--out` `--format text\|json` | 0 / 2 |
| `ctx lint` | 7 项语义检查：冲突、过期路径、过期命令、空话、重复、漂移、预算 | `--strict` `--format text\|json\|sarif` `--only` `--out` `--budget` `--manifest` | 0 通过 / 1 有 error（`--strict` 时 warning 也算）/ 2 用错 |
| `ctx measure` | 按语义来源归因 token、跨文件重复段落占比、dead weight 清单 | `--top N` `--format text\|json` `--no-code` | 0 |
| `ctx trace` | transcript 按 agent/subagent/worktree 分账，超限告警 | `--input` `--per-agent-limit` `--format text\|json` | 0 / 1 超限 / 2 用错 |
| `ctx gate` | 门禁 = lint error + 预算 + 分账，输出 PR comment / SARIF / JUnit / JSON | `--transcript` `--format markdown\|sarif\|junit\|json` `--out` `--strict` `--per-agent-limit` | 0 通过 / 1 违规 / 2 用错 |
| `ctx handoff` | 结构化交接：goal / rules / ADR 引用 / 变更文件 / 已消费 token / 未决问题 | `--out` `--goal` `--transcript` `--top N` | 0 / 2 |
| `ctx explain` | 目标文件下，加载器实际选中的段落顺序、被裁段落与原因、总 token | `[PATH]` `--files a.py,b.py` `--limit` `--format text\|json` | 0 / 2 |
| `ctx doctor` | 环境自检：python、源文件数、git、manifest 是否漂移、预算 | `--format text\|json` | 0 / 1 |

扫描的上下文源：`AGENTS.md`、`CLAUDE.md`、`GEMINI.md`、`.cursorrules`、`.cursor/rules/*.mdc`、`.clinerules`、`.github/copilot-instructions.md`、`docs/adr/*.md`（或 `adr/*.md`）、`**/SKILL.md`、`mcp.json` / `.mcp.json`、`.ctx/repomap.md`。

---

## lint 的七项检查

| code | 级别 | 判定方式 |
|---|---|---|
| `CONFLICT_DIRECTIVE` | error | 指令归一化成 `(target, polarity, strength)`；同 target、**极性相反**、scope 重叠 → 冲突。`never` / `do not` / `don't` / `avoid` / `不要` / `禁止` / `严禁` 等会把极性翻转；`no tests` 这类自带否定的短语不会二次翻转。按 `(target, 文件对)` 聚合，避免 N×M 条噪音。 |
| `STALE_PATH` | warning | 反引号里的相对路径不存在。过滤 URL、`src/**` 通配、`/etc/...` 绝对路径、`npm run x` 这类命令名、纯数字版本号；`.cursor/rules/x.mdc` 这种点目录不会被误伤。 |
| `STALE_COMMAND` | warning | `npm run x` 查 `package.json.scripts`，`make y` 查 `Makefile` 目标，`python -m z` 查仓库模块或标准库白名单，裸 `pytest` 查 `tests/` 或 pytest 配置。 |
| `VAGUE_RULE` | warning | 「follow best practices」「遵循最佳实践」「代码要优雅」等无信息量表述。 |
| `DUPLICATE_RULE` | warning | 指令归一化后相同，或 Jaccard ≥ 0.85；给出**保留哪个、裁掉哪个**（priority + 路径规范度）与去重建议。 |
| `MANIFEST_DRIFT` | warning | manifest 里的 hash 与磁盘不一致 / 文件被删 / 新增未登记 → 提示重跑 `build`。 |
| `BUDGET_EXCEEDED` | 全局 error、单文件 warning | 单文件或全局超 `context.budget.json` 阈值；到 `warn_at_pct` 预警。 |

每个 finding 都有 `code` / `severity` / `path` / `line` / `message` / `evidence`（原文片段）/ `suggestion`。

```json
{
  "code": "CONFLICT_DIRECTIVE",
  "severity": "error",
  "path": ".clinerules",
  "line": 3,
  "message": "indentation: CLAUDE.md:8 requires indentation=-1 (spaces) while .clinerules:3 requires indentation=+1 (tabs)",
  "evidence": "Use 4 spaces || Always use tabs for indentation in this repository.",
  "suggestion": "Make CLAUDE.md (priority 100) the single source of truth ..."
}
```

---

## Manifest 摘要

`context.manifest.json` 是这份控制面的锁文件（应该进 git）：

```json
{
  "schema": "ctxplane/manifest/v1",
  "generated_at": "2026-05-01T09:00:00Z",
  "tool": { "name": "ctxplane", "version": "0.1.0" },
  "root": ".",
  "entries": [
    {
      "id": "rule:AGENTS.md",
      "path": "AGENTS.md",
      "kind": "rule",
      "scope": ["**/*"],
      "priority": 100,
      "tokens_est": 149,
      "hash": "5f1c0d2a9b7e",
      "front_matter": {},
      "headings": ["AGENTS.md - demo-repo", "Style", "Tests", "History", "Open questions"],
      "provenance": { "generated_at": "2026-05-01T09:00:00Z", "tool": "ctxplane", "version": "0.1.0" },
      "directives": [
        { "text": "Always use tabs for indentation in this repository.", "target": "indentation", "polarity": 1, "strength": "hard", "line": 7 }
      ]
    }
  ],
  "stats": { "entries": 11, "by_kind": { "rule": 7, "adr": 1, "skill": 1, "mcp": 1, "repomap": 1 }, "total_tokens_est": 796 }
}
```

字段语义、front-matter 支持范围、finding 代码含义见 [docs/manifest-format.md](docs/manifest-format.md)；数据流与模块划分见 [docs/architecture.md](docs/architecture.md)。

`context.budget.json`：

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

---

## 原理

```
repo ──discover──▶ sources (rule/adr/skill/mcp/repomap)
                      │
                      ├─ front-matter (自写 YAML 子集) ──▶ scope / priority
                      ├─ directive extractor ────────────▶ (target, polarity, strength)
                      └─ token estimator ───────────────▶ tokens_est
                      ▼
             context.manifest.json  ◀── `ctx build`
                      │
      ┌───────────────┼─────────────────┬──────────────────┐
      ▼               ▼                 ▼                  ▼
   ctx lint       ctx measure        ctx explain        ctx handoff
 (7 checks)   (semantic source)   (kept / cut+why)   (A2A readable)
                      │
                      ▼
                 ctx gate  ◀── transcript.jsonl ── ctx trace (per agent)
             PR comment / SARIF / JUnit / exit code
```

- **归一化**是指令级而不是文件级：`Use tabs` 与 `Never use spaces` 归一化成同一目标上的同一极性，所以**不会**互相误报；`Use spaces` 与 `Use tabs` 才会。
- **scope 重叠**用 glob 前缀判定（`src/**` vs `src/**/*.py` 重叠，`src/**` vs `docs/**` 不重叠），所以只作用于 `docs/**` 的 skill 不会跟 Python 规则打架。
- **运行时**部分只读 transcript，不 hook 模型、不代理请求：`ctx trace` 用 `.get()` 宽松解析 `type` / `message.usage` / `sessionId` / `agent` / `subagent` / `isSidechain` / `worktree`，缺字段不崩，坏行计入 `malformed`。

---

## token 估算是**估算**

不引入 tiktoken（那是第三方 + 需要下载词表）。用的是确定性公式：

```
tokens ≈ ceil(ascii_words * 1.3 + cjk_chars * 1.0 + punct_chars * 0.3)
```

- `ascii_words`：`[A-Za-z0-9_]+` 片段数。英文散文在 cl100k / o200k 系词表上约 1.3 tokens/word。
- `cjk_chars`：汉字数，现代词表基本 1 token/字（生僻字偏高）。
- `punct_chars`：标点与符号数，markdown 结构（`-`、`#`、`|`、`*`）确实要花 token。

**校准方法**：拿你自己仓库里 3–5 个真实文件，用目标模型的 tokenizer 得到真实值 `t_real`，与本工具输出 `t_est` 求比值，中位数即你的修正系数；若稳定偏离 >15%，说明你的内容以代码/CJK 为主，可在 `context.budget.json` 里按比值反推阈值。所有输出都带 `tokens_est` / `tokens~` 后缀，**不会被当成真实计费数字**。

---

## CI 集成

`.github/workflows/ci.yml` 在 `windows-latest` + `ubuntu-latest` 上跑 unittest，并对自己跑一遍 build/lint。

GitHub Actions 里最小可用：

```yaml
- name: ctxplane gate
  run: |
    pip install -e .
    ctx build
    ctx gate --transcript traces/run.jsonl --format markdown --out gate.md
```

- `ctx gate --format sarif --out ctx.sarif` → 直接丢给 `github/codeql-action/upload-sarif`。
- `ctx gate --format junit --out junit.xml` → 任意 CI 的测试报告。
- 零账号、零后端、零网络请求：`grep -r "urllib\|requests\|socket" src/` 为空。

---

## 测试

```bash
python -m unittest discover -s tests -t .
```

测试覆盖 front-matter 解析、指令归一化与极性反转、冲突正/反例、过期路径与命令、vague、重复、预算、measure 归因与重复率、transcript 宽松解析、gate 三种格式（SARIF 是合法 JSON 2.1.0、JUnit 是合法 XML）、handoff、explain 过滤与裁剪、CLI 端到端（含 `python -m ctxplane` 与 `python run.py` 两条零安装路径）以及 CLI 错误边界（`--debug`）。不把测试数量写死在文档里。

---

## 限制与诚实边界

1. **token 是估算，不是 tokenizer**。见上节校准说明；不要拿它做计费。
2. **静态语义分析不完美**。指令识别是「目标词表 + 动词/否定词表」的词典法，覆盖 11 类 target（indentation / tests / types / comments / formatting / dependencies / commits / error_handling / logging / language / scope_of_change）。超出词表的领域（比如「必须用 pnpm 不许用 npm」）会漏检；反过来，措辞极端的叙述句仍可能被当成指令。它给出的是**提示与门禁**，不是形式化证明。
3. **冲突需要人工裁决**。工具按 `priority` 判断「谁更该保留」，但真正的取舍是产品决策；`ctx lint` 只负责让分歧**可见**。
4. **不是运行时拦截器**。ctxplane 不 hook LLM、不代理 API、不阻断工具调用；它读 transcript（事后）和仓库文件（事中），把结论交给 CI。要拦截请用沙箱/网关。
5. **只扫描列出的文件类型**。自定义命名（如 `RULES.md`）需要改 `discover_sources`（或在 front-matter 里用 `paths:` 声明 scope）。
6. **代码块内不 lint**。fenced code block 里的示例命令不会被当作规则，因此也不会被检查。
7. **`ctx explain` 是模拟**。它复现「按 scope 过滤 → 按 priority 排序 → 段落级装预算」这套常见加载策略，但每个工具的真实实现细节不同（缓存、截断、system prompt 合并顺序），结果应视为**近似**。
8. **handoff 的 `changed_files` 依赖 git**。没有 git 时返回空数组而不是报错。

---

## 目录结构

```
ctxplane/
  pyproject.toml            # 无第三方依赖；[project.scripts] ctx = ctxplane.cli:main
  run.py                    # 免安装入口（把 src 塞进 sys.path）
  ctxplane/__init__.py      # 源码树引导：把真实包载入同一个模块对象，让 `python -m ctxplane` 未安装也能跑
  src/ctxplane/
    cli.py                  # argparse 子命令与退出码
    manifest.py             # 源发现、entry 编译、落盘/回读、漂移
    frontmatter.py          # 极简 YAML 子集解析器
    directives.py           # 指令抽取、极性/强度归一化、冲突配对
    lint.py                 # 七项检查 + text/json/SARIF 渲染
    measure.py              # 语义来源归因、5-gram Jaccard 重复率、dead weight
    trace.py                # transcript 宽松解析与 per-agent 分账
    gate.py                 # markdown / SARIF / JUnit / JSON 门禁
    handoff.py              # handoff.json
    explain.py              # 按常见加载策略做近似模拟
    doctor.py               # 环境自检
    budget.py, util.py      # 预算解析、估算/glob/哈希/文本工具
  tests/                    # unittest 套件
  examples/demo-repo/       # 故意冲突 / 超预算的演示仓库
  docs/architecture.md
  docs/manifest-format.md
```

## License

MIT，见 [LICENSE](LICENSE)。
