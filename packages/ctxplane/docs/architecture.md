# ctxplane 架构与数据流

本文说明 ctxplane 的内部结构、每个模块的边界，以及几个关键设计决策背后的取舍。

## 1. 全景

```
                        ┌──────────────────────── 输入（全部只读） ───────────────────────┐
                        │ AGENTS.md / CLAUDE.md / GEMINI.md / .cursorrules / .clinerules   │
                        │ .cursor/rules/*.mdc / .github/copilot-instructions.md            │
   repository  ─────────┤ docs/adr/*.md / **/SKILL.md / mcp.json / .ctx/repomap.md          │
                        │ package.json / Makefile（供 STALE_COMMAND 交叉验证）              │
                        │ traces/*.jsonl（Claude Code 风格 transcript）                     │
                        └──────────────────────────────────────────────────────────────────┘
                                             │
                        discover_sources()   │  (kind, path)
                                             ▼
   frontmatter.read_front_matter ──▶ data / body / body_line
   directives.extract_directives ──▶ [(target, polarity, strength, line)]
   util.estimate_tokens ───────────▶ tokens_est
                                             │
                                             ▼
                              context.manifest.json   ◀── ctx build
                                             │
        ┌────────────────┬───────────────────┼───────────────────┬──────────────────┐
        ▼                ▼                   ▼                   ▼                  ▼
     lint.py         measure.py          explain.py          handoff.py         trace.py
  7 checks +        semantic source     kept / cut          handoff.json       per agent
  text/json/sarif   + dead weight       + reasons           (A2A)              accounting
        └────────────────┴───────────────────┴───────────────────┴──────────────────┘
                                             │
                                             ▼
                                         gate.py
                        markdown / sarif / junit / json  +  exit 0|1|2
```

## 2. 模块职责

| 模块 | 职责 | 关键不变量 |
|---|---|---|
| `util.py` | 文件遍历、token 估算、sha256 前 12 位、glob→regex、Jaccard、段落/单元切分、JSON 读写 | 所有路径一律 POSIX 相对路径；`.cursor/` 这类点目录不被 `lstrip` 吃掉 |
| `frontmatter.py` | 极简 YAML 子集解析（标量 / 行内序列 / 一层缩进列表 / 一层嵌套映射） | 结构坏了抛 `FrontMatterError`，但 `read_front_matter` 永不抛：坏文件应该变成 finding，不是崩溃 |
| `directives.py` | 把一句话归一化成 `(target, polarity, strength)` | 极性 = 方向 × 否定；匹配到的短语会先从句子中剔除再数否定词，避免 `no tests` 被翻两次 |
| `manifest.py` | 源发现、entry 编译、manifest 落盘/回读、漂移检测 | entry 的 `hash` 覆盖原始全文（含 front-matter），`tokens_est` 只覆盖 body |
| `budget.py` | `context.budget.json` 解析与校验 | 缺失文件 = 默认值 + 警告，不是错误；非法值降级为默认值并记录 warning |
| `lint.py` | 七项检查、finding 排序、三种渲染 | 检查之间不共享可变状态；`--only` 可单独跑 |
| `measure.py` | 语义来源归因、跨文件重复段落（5-gram shingle Jaccard）、dead weight | bullet 列表按**行**切分为独立单元，否则重复检测会被整段吞掉 |
| `trace.py` | JSONL 宽松解析、per-agent 聚合、限额判定 | 任何字段缺失都不崩；坏行计入 `malformed`；零用量行不算 step |
| `gate.py` | 聚合 lint/预算/分账，输出四种格式 | 退出码只由 error 决定；`--strict` 才把 warning 升级 |
| `handoff.py` | 结构化交接文档 | 没有 git 时 `changed_files` 是空数组；manifest 缺失时现场重扫 |
| `explain.py` | 模拟加载器：scope 过滤 → priority 排序 → 段落级装预算 | 每个被裁单元都带 reason（`scope_mismatch` / `over_budget` / `partially_trimmed`） |
| `doctor.py` | 环境自检 | 只报告，不修改任何东西 |
| `cli.py` | argparse 子命令、路径解析、退出码归一 | 只有 0/1/2 三种退出码 |

## 3. 一次 `ctx lint` 的时序

1. `load_budget()` → 预算（含 `per_agent` 覆盖表）。
2. `build_manifest()` → **现场重扫**所有源（不信任磁盘上的 manifest，它只用于第 6 步比对）。
3. `check_conflicts()`：把每个 entry 的 directives 汇总，按 target 分组，枚举反极性对；用 `scopes_overlap()` 过滤掉 scope 不相交的对；按 `(target, {file_a, file_b})` 聚合，挑出 hard 强度的那对做代表，按 priority 决定 winner，finding 落在 loser 上。
4. `check_stale_paths()` / `check_stale_commands()`：扫 body 里的反引号片段与命令模式，分别对照文件树和 `package.json` / `Makefile` / 模块树。
5. `check_vague()` / `check_duplicates()`：正则与 Jaccard。
6. `check_drift()`：manifest ↔ 磁盘双向比对（modified / deleted / added）。
7. `check_budget()`：单文件与全局阈值。
8. 渲染 + `exit_code(strict)`。

## 4. 关键设计决策

### 4.1 为什么按 `(target, 文件对)` 聚合冲突

朴素的 O(n²) 枚举会产生组合爆炸：3 个文件说「用 tab」、1 个文件说「用空格」，就是 3 条 finding；再加上同一个文件里两条同义句，会变成 6 条。实测 demo 仓库从 24 条降到 15 条可读 finding，且每条都能直接定位「改哪个文件」。

### 4.2 为什么先剔除反引号片段再判语义

规则文件里大量出现 `` `docs/adr/0001-use-tabs.md` ``、`` `src/legacy/parser_old.py` ``。若直接做词法匹配，文件名里的 `tabs` 会伪造出一条 indentation 冲突。剔除代码片段（而不是整行跳过）保留了同一行里真正的指令文本。

### 4.3 为什么「bullet 或含情态动词」才算指令

ADR 与 README 里有大量叙述句（"the editor configuration follows it"）。要求行是 bullet **或**含 `must/always/never/should/prefer/不要/必须…`，把叙述句排除，显著降低误报；代价是不带情态动词的散文式规则会漏，这是有意的取舍（见 README「限制」）。

### 4.4 为什么 bullet 要按行切成独立单元

`measure` 的重复率与 `explain` 的裁剪都按「单元」计。一个 bullet 列表如果整段算一个单元，两条重复 bullet 会因为周围文本不同而躲过 Jaccard；按行切分后，`AGENTS.md` 与 `.clinerules` 的重复行能被准确识别（demo 里 8.5%）。

### 4.5 为什么 token 用公式而不是 tokenizer

零依赖是硬约束。公式 `ceil(ascii_words*1.3 + cjk_chars*1.0 + punct*0.3)` 的好处是：确定性（跨机器/跨 CI 一致）、可解释（README 里有校准方法）、量级正确（demo 仓库 796，人工核对同一段落误差在 ±12%）。所有字段都叫 `tokens_est`，渲染时带 `~`。

### 4.6 为什么 gate 只有 0/1/2

CI 只需要三种语义：过、不过、你自己用错了（参数/路径/格式）。刻意不提供「部分通过」，避免下游脚本要解析输出才能判断。

### 4.7 宽松解析优先于严格校验

transcript 的格式在快速演化（不同工具、不同版本）。`trace.py` 对所有字段用 `.get()` + 类型兜底，坏行计数不抛错，宁可在 `warnings` 里少算一行，也不要让整份报告失败。

## 5. 扩展点

| 想加什么 | 改哪里 |
|---|---|
| 新上下文源（如 `RULES.md`） | `manifest._classify()` + `ROOT_RULE_FILES` |
| 新指令目标（如「必须用 pnpm」） | `directives.TARGET_PATTERNS` + `TARGET_POSITIVE_LABEL` / `TARGET_OPPOSITE_LABEL` |
| 新 lint 检查 | `lint.py` 加 `check_xxx()`，在 `run_lint()` 的 `checks` 列表注册并给 code |
| 新 transcript 格式 | `trace._agent_of()` / `_usage_of()` 增加字段探测 |
| 新 gate 输出 | `gate.render_*`，并加入 `FORMATS` |
| 换 tokenizer | 替换 `util.estimate_tokens`，其余代码只依赖它的返回值 |
