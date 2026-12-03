# drygate 策略格式（`drygate.policy.json`）

一份策略就是一个 JSON 对象。所有字段都有安全默认值，**未知字段直接报错**，避免手滑写成 `allow_writes` 导致权限默默放宽。

```console
$ drygate init                 # 生成模板
$ drygate check plandiff.json --policy drygate.policy.json
```

---

## 1. 字段总表

| 字段 | 类型 | 默认 | 判定位置 | 说明 |
|---|---|---|---|---|
| `version` | int ≥ 1 | `1` | 解析 | 策略格式版本 |
| `mode` | `strict` \| `observe` | `strict` | 运行期 | 同时影响 netguard 与收录代理 |
| `allow_write` | string[] | `["**"]` | 写路径 | 白名单 glob；空列表 = 不允许任何写入 |
| `deny_write` | string[] | `[]` | 写路径 | 黑名单 glob，**优先于 `allow_write`** |
| `allow_hosts` | string[] | `[]` | 出网 | 域名白名单；空列表 = 拒绝所有非 loopback |
| `deny_hosts` | string[] | `[]` | 出网 | 域名黑名单，优先于 `allow_hosts` |
| `deny_commands` | string[] | `[]` | 命令 | argv 前缀 + 逐 token 通配 |
| `max_changed_files` | int \| null | `50` | 预算 | 增+改+删 |
| `max_diff_lines` | int \| null | `2000` | 预算 | `lines_added + lines_removed` |
| `max_new_files` | int \| null | `20` | 预算 | `files.added` 数量 |
| `max_commands` | int \| null | `100` | 预算 | `commands` 数量 |
| `max_network_calls` | int \| null | `100` | 预算 | 出网事件数（`dns` 只计被拒的） |
| `require_tool_schema` | object | `{}` | 工具契约 | `{tool: {arg: type}}` |
| `on_violation` | `fail` \| `warn` | `fail` | 输出/退出码 | `warn` 把所有 error 降级为 warning，退出码 0 |

`null` 表示"该预算关闭"（只对 `max_*` 有效）。

### `mode` 同时是运行期开关

| | `strict` | `observe` |
|---|---|---|
| 子进程 Python 连未授权 host | `socket.getaddrinfo` / `connect` 抛 `ConnectionRefusedError` | 只写 `netlog.jsonl`，放行 |
| 代理收到未授权 `CONNECT` | 回 `502` + 记录 | 建隧道 + 记录 |
| 代理收到未授权普通 HTTP | 回 `403` + 记录 | 转发 + 记录 |
| `check` 的判定 | 未授权出网 = `N001/N002` error | 同样判 error（`observe` 只影响运行期是否真拦） |

建议：先在 CI 里跑 `observe` 收集真实行为的 `plandiff`，再收紧成 `strict`。

---

## 2. 写路径 glob 语法

| 语法 | 含义 |
|---|---|
| `**` | 跨目录任意字符；`a/**` 匹配 `a/x`、`a/b/x` |
| `**/` 前缀 | 也匹配**零层**目录：`**/*.py` 匹配 `x.py` 与 `a/b/x.py` |
| `*` | 匹配**不含** `/` 的任意字符：`src/*` 只匹配 `src/x`，不匹配 `src/a/x` |
| `?` | 单个非 `/` 字符 |
| `[abc]` / `[a-z]` / `[!abc]` | 字符类 / 区间 / 取反 |
| 含 `/` 的模式 | 对**完整相对路径**匹配（`\` 会先归一成 `/`） |
| 不含 `/` 的模式 | 对**任意层级**的路径段匹配（gitignore 风格）：`*.pem` 匹配 `a/b/key.pem`；`node_modules` 匹配 `x/node_modules` |
| 结尾 `/` | 视为目录树，等价于追加 `**` |

大小写：默认跟随平台（Windows 不敏感，POSIX 敏感），实现里是 `globs.PLATFORM_CASEFOLD`。写策略时建议统一写小写路径。

删除文件也算"写"：`files.deleted` 里的路径同样走 `allow_write` / `deny_write`。

判定顺序：`deny_write` 命中 → `W002` 并跳过 `allow_write`；否则 `allow_write` 未命中 → `W001`。

---

## 3. 域名语法（`allow_hosts` / `deny_hosts`）

| 写法 | 匹配 |
|---|---|
| `api.example.com` | 精确 |
| `*.example.com` | `api.example.com`、`a.b.example.com`，也匹配裸 `example.com`；**不**匹配 `notexample.com` |
| `*` | 任意 host（谨慎） |
| `.example.com` | 后缀匹配（等价于 `*.example.com` 的宽松写法） |

规则：

- 比较前统一小写、去掉 `[]` 与结尾的 `.`；
- **loopback 永远放行**（`localhost`、`127.*`、`::1`、`0.0.0.0`），否则代理自己都连不上；
- `deny_hosts` 优先；
- 云端 metadata 端点建议显式拉黑：`169.254.169.254`。

判定事件来源：`netguard`（子进程 socket 钩子，`kind` 为 `dns`/`connect`）与 `proxy`（`kind` 为 `http`/`connect`/`tunnel`）。`kind == dns` 且 decision 为 `allow`/`loopback` 的事件不参与判定（后续必然有 `connect`/`http` 事件，避免重复计数）。

---

## 4. 命令语法（`deny_commands`）

shell 风格分词后**逐 token 前缀匹配**，token 内支持 `*` / `?` / `[...]`：

```json
"deny_commands": [
  "rm -rf *",
  "git push --force*",
  "curl * | sh",
  "powershell -enc *"
]
```

| 规则 | 例子 |
|---|---|
| argv 长度必须 ≥ 模式长度 | `rm -rf *` 不匹配 `["rm"]` |
| 逐 token 匹配，`*` 在 token 内匹配任意字符 | `--force*` 匹配 `--force`、`--force-with-lease` |
| 命令名按 **basename** 比较 | `/bin/rm -rf x` 命中 `rm -rf *`；`C:\Windows\System32\cmd.exe` 命中 `cmd*` |
| token 里的引号会被去掉 | `'git commit -m "hello*"'` 匹配 `git commit -m "hello world"` |
| 大小写不敏感 | Windows 语义统一 |

只记录通过 `PATH` 命中的命令；绝对路径调用与 shell 内建命令看不到（见 README §11）。

---

## 5. 工具契约（`require_tool_schema`）

```json
"require_tool_schema": {
  "write_file": { "path": "string", "content": "string" },
  "apply_patch": { "path": "string", "patch": "string" },
  "run_tests": { "suite": "string", "timeout_s": "integer" }
}
```

- 列出的参数全部视为**必需**；
- 类型取自 `string` / `number` / `integer` / `boolean` / `array` / `object` / `null` / `any`；
- `integer` 可满足 `number`；`any` 一律通过；
- 调用未声明的工具 → `T003`（**warning**，因为它常常只是"新增了一个能力"而不是确定性错误）；
- 数据来源：被观测进程写入 `DRYGATE_TOOL_LOG`（`drygate run` 自动注入该环境变量）的 JSONL，每行 `{"tool": "...", "args": {...}}`。

---

## 6. 违规代码表

| code | 级别 | 触发条件 | 修复方向 |
|---|---|---|---|
| `W001` | error | 改动的路径不匹配任何 `allow_write` | 把路径加进 `allow_write`，或让 agent 只写声明过的目录 |
| `W002` | error | 改动的路径命中 `deny_write` | 路径被显式禁止；改目录或走人工评审 |
| `N001` | error | 访问了 `allow_hosts` 未覆盖的域名 | 加进 `allow_hosts`，或给 agent 离线/mock 数据源 |
| `N002` | error | 访问了 `deny_hosts` 中的域名 | 确认必要性；metadata 端点应长期拉黑 |
| `N003` | warning | 本次运行里有**未挂钩的运行时**（如 node / 原生二进制），它们的出网不会被记录 | 换成有钩子的形态（`python -m` / 官方 SDK），或把该运行时放进真沙箱后再跑 |
| `C001` | error | argv 命中 `deny_commands` | 从工具集移除该命令，或换成只读等价命令 |
| `B001` | error | `files_changed > max_changed_files` | 收紧任务范围或上调预算（需评审理由） |
| `B002` | error | `diff_lines > max_diff_lines` | 同上 |
| `B003` | error | `files_added > max_new_files` | 同上 |
| `B004` | error | 命令数 `> max_commands` | 同上 |
| `B005` | error | 出网次数 `> max_network_calls` | 同上 |
| `T001` | error | 工具调用缺少 schema 声明的参数 | 让 agent 按契约重试，或放宽 schema |
| `T002` | error | 工具参数类型与 schema 不符 | schema 漂移通常是客户端 bug；pin 住契约并复现 |
| `T003` | warning | 调用了未声明的工具 | 在 `require_tool_schema` 里声明，或确认它该不该出现 |
| `D001` | error | 相比 `--baseline`，出现新的写路径 | 确认是预期内的行为扩张，否则写进 `deny_write` |
| `D002` | error | 相比 baseline，出现新的出网目标 | 加进 `allow_hosts` 并说明用途 |
| `D003` | error | 相比 baseline，出现新的命令 | 非确定性常见；需要稳定就收紧工具集 |
| `D004` | error | 相比 baseline，出现新的工具 | 新工具 = 新权限面，需要在策略同步声明 |

`on_violation: "warn"` 时，除 `T003` 以外的 error 全部降级为 `warning`，`check` 退出码变 `0`，但报告里仍然逐条列出。

---

## 7. 退出码

| 退出码 | `init` | `run` | `check` | `report` | `doctor` |
|---|---|---|---|---|---|
| `0` | 已生成 | 子进程成功 | 通过（或 `warn` 模式下全 warning） | 成功 | 全绿 |
| `1` | — | — | 有 error 级违规 | — | 有检查失败 |
| `2` | 文件已存在 / 写入失败 | 参数或策略错误 / 观测失败 | 输入错误（plandiff 坏、policy 坏、schema 不支持） | 读文件失败 | — |
| `124` | — | 子进程超时 | — | — | — |
| 其它 | — | 子进程自己的退出码 | — | — | — |

`check` 的详细判定同时打到 stderr（`gate failed with N error(s)`），方便 CI 日志检索。

---

## 8. 完整示例

```json
{
  "version": 1,
  "mode": "strict",
  "allow_write": ["src/**", "tests/**", "docs/**", "*.md", "*.toml"],
  "deny_write": [".github/**", "secrets/**", "**/*.pem", "**/*.key", "**/.env", "**/id_rsa*"],
  "allow_hosts": ["pypi.org", "files.pythonhosted.org", "*.github.com", "*.githubusercontent.com"],
  "deny_hosts": ["*.internal", "169.254.169.254"],
  "deny_commands": ["rm -rf *", "git push --force*", "curl * | sh", "powershell -enc *"],
  "max_changed_files": 20,
  "max_diff_lines": 800,
  "max_new_files": 8,
  "max_commands": 60,
  "max_network_calls": 40,
  "require_tool_schema": {
    "write_file": { "path": "string", "content": "string" }
  },
  "on_violation": "fail"
}
```

这正是 `drygate init` 生成的模板（`drygate.policy.TEMPLATE_POLICY`），也是 `examples/demo-agent/drygate.policy.json` 的内容。

---

## 9. 与 baseline 一起用（行为 diff）

```console
# 第一次：把你的"已知良好"运行存成基线
$ drygate run --policy drygate.policy.json --json-out baseline.json -- python agent.py

# 之后每次：对比基线，额外检查"新增面"
$ drygate check --baseline baseline.json plandiff.json --policy drygate.policy.json
# 等价写法：
$ drygate check baseline.json plandiff.json --policy drygate.policy.json
```

`D001`–`D004` 只报**新增**，不报减少：agent 行为收缩永远不需要门禁，扩张才需要。
