# drygate 架构

> 目标读者：想扩展 drygate、或者要判断"这份 `plandiff.json` 能信到什么程度"的人。

---

## 1. 一句话数据流

```
                    ┌──────────────── drygate run （父进程） ────────────────┐
                    │                                                        │
  --dir 工作区 ──┬──▶ ① copy / in-place                                     │
                 │  ② before 快照 (size, sha256, mtime) + 内容 stash         │
                 │  ③ ObservationSession.start()                            │
                 │        ├─ 收录代理 RecordingProxy @127.0.0.1:随机端口     │
                 │        ├─ PATH shim 目录（14 个 wrapper）                 │
                 │        └─ sitecustomize.py + net.json（PYTHONPATH 注入）   │
                 │  ④ subprocess.run(cmd, env=注入后的环境)                  │
                 │        └── 子进程：stdout/stderr → 文件                   │
                 │  ⑤ after 快照                                             │
                 │  ⑥ collect(): cmdlog / netlog / proxy / tools             │
                 │  ⑦ unified diff（含截断、二进制标记）                     │
                 └────────────────────────┬───────────────────────────────┘
                                          ▼
                                  plandiff.json  (drygate/plandiff@1)
                                          │
                     drygate check ────────┴───▶ policy.json → violations → markdown/json/sarif/junit
```

---

## 2. 四层观测各自怎么实现

### 2.1 文件层（`snapshot.py` + `plandiff.py`）

- 遍历工作区时用 `os.walk(..., followlinks=False)`，**跳过符号链接文件**（避免通过链接逃出工作区或形成环）。
- 每个 regular file 记录 `size` / `sha256` / `mtime_ns`。
- 关键设计：**内容 stash**。仅靠 sha256 无法产出 unified diff（尤其是 `--workdir in-place` 时旧内容已被覆盖），所以 before 快照会把"小且是文本"的文件内容按 sha256 内容寻址写进 `<obs>/stash/<前两位>/<sha>.blob`。这既去重，也让 diff 与 run 之后工作区的状态解耦。
- 超过 `--max-hash-bytes`（默认 8 MiB）不计算 sha256，改按 `(size, mtime_ns)` 比较；超过 `--max-file-bytes`（默认 512 KiB）不做内容 diff，只标记 `truncated` + `note`。
- 二进制判定：前 8192 字节里出现 `\x00`。二进制只报存在性变化，不做行级 diff。
- diff 由 `difflib.unified_diff(..., n=context_lines)` 生成，`fromfile=a/<path>` / `tofile=b/<path>`，超过 `--max-diff-lines` 截断并追加 `... diff truncated at N lines ...`。**计数（`lines_added`/`lines_removed`）始终按完整 diff 统计**，截断只影响展示。

### 2.2 命令层（`shims.py` + `shim_launcher.py`）

- 在 `<obs>/shim` 下按平台生成 wrapper：
  - Windows `git.cmd`：`@echo off` + `<python> shim_launcher.py git <cmdlog> <real> -- %*`
  - POSIX `git`：`#!/bin/sh` + `exec <python> shim_launcher.py ... -- "$@"`（`chmod +x`）
- `real` 在**生成时**通过 `shutil.which(name, path=去掉 shim 目录的 PATH)` 解析成绝对路径，所以 wrapper 执行时不再做 PATH 查找。
- **防递归三重保险**：
  1. 生成时 `resolve_real_executable()` 显式排除 shim 目录，命中就返回 `None`（宁可记录"尝试"也不自我调用）；
  2. launcher 拒绝执行位于 `DRYGATE_SHIM_DIR` 内的路径；
  3. `DRYGATE_SHIM_DEPTH` 超过 8 层直接 `exit 127`。
- launcher 是**独立脚本**而不是被 import 的模块：子进程 `PYTHONPATH` 再乱，wrapper 也能跑。
- 记录时机：先写"开始"记录（含 argv / cwd / pid / depth / real），子进程结束后补 `exit` 与 `error`。所以"命令崩了/不存在"也留证据（退出码 127）。
- 结论：能看到 `argv` 语义，看不到"绝对路径调用"和"shell 内建"。

### 2.3 网络层（`netguard.py` + `sitecustomize_template.py` + `server.py`）

两条独立通道：

**(a) 子进程 socket 钩子**（`netguard.install()`）

- `sitecustomize.py` 在 CPython 启动早期被 import，于是钩子在 agent 代码之前生效。
- 钩 `socket.socket.connect`、`socket.socket.connect_ex`、`socket.getaddrinfo`。
- 纯函数 `decide(host, allow, deny, mode)` 返回 `loopback | allow | deny | observe`，可脱离 socket 单测。
- `strict` 模式下 `deny` → 抛 `ConnectionRefusedError`，**在 DNS 解析阶段就断**（这也顺带挡住了"域名解析成功但连接被拦"的信息泄漏）。`observe` 模式只记录。
- loopback 事件不写日志（那只是到代理的那一跳，纯噪声）。
- 若 `drygate` 包不可 import（比如被观测进程的 `PYTHONPATH` 被清了），`sitecustomize.py` 会降级到一段自包含的同等逻辑（`source: netguard-fallback`），保证"钩子永远在"。这个降级路径有独立测试。

**(b) 收录代理**（`RecordingProxy`，`http.server.ThreadingHTTPServer`）

- 绑定 `127.0.0.1:0`（随机端口），只对本机可见。
- 普通 HTTP：`http.client` 转发，记录 `method/url/host/port/status/bytes/decision`。
- HTTPS：`CONNECT` 先记录目标 `host:port`，允许则做**裸字节双向隧道**（`select` + `sendall`），拒绝则回 `502`。**故意不做 MITM**——不解析 TLS 内容，也就不会有人误以为这里有内容级审计。
- 事件先落内存 + 镜像写 `<obs>/proxy.jsonl`；隧道事件在建立时先写（`kind=connect`），中继结束后原地更新为 `kind=tunnel` 与最终字节数（镜像文件整体重写，保证一致）。
- 记录动作在锁内完成，handler 是多线程的。

环境注入（`ObservationSession.build_env`）：`PATH`（shim 前插）、`PYTHONPATH`（obs 目录 + drygate 包根）、`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` + 小写变体、`NO_PROXY`（含 loopback）、`DRYGATE_NET_CONFIG`、`DRYGATE_TOOL_LOG`、`DRYGATE_SHIM_DIR`、`DRYGATE_OBS_DIR`。

### 2.4 工具层（`DRYGATE_TOOL_LOG`）

被观测进程按约定把 `{"tool": "...", "args": {...}}` 逐行追加到 `DRYGATE_TOOL_LOG`。`drygate run` 收集成 `tools[]`，`require_tool_schema` 在 `check` 侧校验。

这是**协议**而不是拦截：agent 不声明就没有记录。要强约束就得在工具调度层（MCP client / function-calling router）把这条日志变成必写。

### 2.5 观测覆盖率（`observations.coverage`）与命令去重

前四层的共同毛病是**看不见的东西不会留下痕迹**：agent 起一个 Node 子进程去发请求，`network` 数组里什么都不会有，审阅者却会把「空数组」读成「没有出网」。所以 `plandiff.json` 现在同时回答两个问题：**发生了什么**，以及**我确实能看见什么**。

- `observations.coverage.runtimes[]`：本次出现过的每个运行时 + 它的观测级别 ——
  `python` → `socket-hook+proxy`；`shim:<cmd>` → `proxy-only`；其它（node / 原生二进制）→ `none`。
- `unobserved_runtimes[]` 非空 → `network_verified: false`，`note` 写明「不要把 network 为空当成没出网」。
- `drygate check` 对此发 `N003`（warning），把「判定不完整」这件事顶到 PR 上，而不是留在文档里。
- 命令去重：同一条命令在 Windows 上会被记三次（PATH shim 的 `git.CMD`、shim 转手真 exe 的 `git.exe`、agent 自己的 `python-popen` 钩）。`collapse_duplicate_commands()` 按「argv 归一化后相同 + cwd 相同 + **argv[0] 原始写法不同**」折叠成一条，合并出的 `layers` / `observed_as` 保留全部来源，折叠条数写进 `coverage.duplicates_collapsed`。同一写法出现两次（agent 连跑两次 `pytest`）不折叠 —— 那真的是两次。

---

## 3. 安全模型（诚实版）

### 3.1 drygate 保证什么

- 在**合作会话**下（被观测进程不主动反观测）给出高保真的"改了什么/连了哪/跑了啥"。
- `strict` 模式下未授权出网会被**真的拒绝**（两层：netguard 先拒，代理再兜底）。
- 策略与判定是**纯函数 + 纯 JSON**：同一份 `plandiff.json` + 同一份 policy，任何机器上判定结果一致。

### 3.2 drygate 不保证什么

- 不是内核级隔离。恶意 agent 可以：`os.environ.pop("PYTHONPATH")` 后重启解释器、用 `ctypes` 直接 syscall、用绝对路径调 `rm`、抄一份 `curl` 到 `/tmp` 再跑、把数据塞进 DNS 查询。
- 不是不可篡改审计。被观测进程对 `<obs>` 目录有写权限（它就在同一用户下）。真正的防篡改需要"观测者与被观测者分权"（不同 uid / 不同容器 / 外置 collector）。
- 不做 TLS 内容检查，所以"发了什么数据出去"看不到，只看"发给了谁、多少字节"。

### 3.3 与真沙箱的分工

| 问题 | 由谁解决 |
|---|---|
| 恶意代码别把宿主搞坏 | 容器 / VM / microVM（E2B、Daytona、Modal、devcontainer、gVisor） |
| agent 到底改了哪些文件、连了哪些域名、跑了哪些命令 | **drygate** |
| 这些改动是否越权、是否该在 PR 上被拦 | **drygate check** + 策略即代码 |
| 组织级统一策略/跨系统决策 | OPA/Rego 消费 `plandiff.json` |

---

## 4. 关键实现决定（以及为什么）

| 决定 | 理由 |
|---|---|
| 只用标准库 | CI 里零依赖安装；审计类工具最怕"为了跑起来先装 40 个包" |
| `plandiff.json` 是唯一产物，其余都是可丢弃的中间态 | 一份文件能进 git、进 PR、进 artifact，能被任意语言再实现 |
| 工作区默认 `copy` | 默认不产生副作用；`in-place` 留给"本来就在容器里"的场景 |
| 内容 stash 而不是"读原目录" | `in-place` 模式下原内容会被覆盖；stash 让两种模式行为一致 |
| 代理绝不做 MITM | 声明"不解析内容"比声明"解析了但很安全"更容易被信任 |
| 拒绝 host 用 `ConnectionRefusedError` | 与"服务不可达"同型，被观测进程不需要为 drygate 写特例 |
| `on_violation: warn` 而非 `--soft` | 一个开关决定"是否阻断"，语义单一 |
| 未知策略字段报错 | 防止 typo 静默放宽权限（`allow_writes` ≠ `allow_write`） |

---

## 5. 并发与生命周期

- 代理在 daemon 线程里 `serve_forever`；`stop()` 走 `shutdown()` + `server_close()` + `join(5)`。
- `drygate run` 的顺序是：`session.start()` → 快照 → 子进程 → `session.stop()` → after 快照 → `collect()`。**先停代理再收集**，避免"收集时日志还在长"。
- 隧道事件在建立时就落盘，因此即使客户端握着连接不放，`collect()` 也能看到目标域名；字节数是尽力更新。
- 异常路径统一走 `finally: session.stop()`，临时工作区在 `--keep-workdir` 为假时删除（`shutil.rmtree(..., ignore_errors=True)`）。
- `KeyboardInterrupt` / 观测失败 → 退出码 2，不会留下半份 `plandiff.json`（写文件是最后一步，且用 `write_text` 一次性写）。

---

## 6. 模块依赖方向

```
cli ──▶ observe ──▶ server ──▶ policy(host_matches/is_loopback)
 │         │         └──▶ (http.server, socket)
 │         ├──▶ shims ──▶ shim_launcher(独立脚本)
 │         └──▶ netguard / sitecustomize_template
 ├──▶ snapshot ──▶ ignore ──▶ globs
 ├──▶ plandiff ──▶ snapshot（stash 读取）、globs
 ├──▶ policy ──▶ plandiff(network_targets, summarize)、globs
 └──▶ report ──▶ policy(RULE_DOCS, Verdict)
```

- `globs` / `snapshot` / `plandiff` 不依赖任何观测实现，可单独使用（比如把别人家的 diff 拼成 `plandiff`）。
- `server` 只依赖 `policy` 的两个纯函数（`host_matches`、`is_loopback`），所以"代理、netguard、`check` 三者判定一致"是结构保证，不是靠人工同步。
- `policy` 不依赖 `server`/`observe`：裁定可以在完全没有观测环境的机器上跑（CI 上只装 drygate 就行）。

---

## 7. 测试策略

| 层 | 方式 |
|---|---|
| glob / host / command 匹配器 | 纯函数表驱动，覆盖 `**`、`*`、字符类、Windows 反斜杠、大小写 |
| 快照与 diff | 真建临时目录：增/改/删/二进制/超大/截断/缺 stash 降级 |
| shim | 真生成 wrapper 并**真的执行**（复制一份解释器当假命令），断言 cmdlog 恰好 1 条 → 直接证明无递归；另测深度上限与"拒绝执行 shim 目录内的路径" |
| netguard | 纯函数矩阵 + **子进程**行为（`install()` 是进程级全局，必须隔离）；`sitecustomize.py` 的"包可 import"与"降级 fallback"两条路径分别验证 |
| 代理 | 起本地 origin server：loopback 转发、未授权 403、允许但不可达 502、`CONNECT` 拒绝 502、`CONNECT` 允许后真隧道、JSONL 镜像 |
| 报告 | JSON 可解析、SARIF 2.1.0 基本形状 + ruleId 自洽、JUnit 用 `ElementTree` 解析 + failures 计数、markdown 结构标记 |
| CLI | 真起子进程跑 `init → run → check → report`，断言退出码、`plandiff` 形状、四种格式落盘 |

实测：`python -m unittest discover -s tests -t .` → 152 tests，`OK (skipped=2)`（Windows 上符号链接与 POSIX 可执行位各跳过 1 条）。

---

## 8. 性能与体积

- 快照/Diff 是 O(文件数)；sha256 流式读取（256 KiB 块）。
- 内容 stash 只在文本且 ≤ 512 KiB 时发生，同一内容只存一份。
- `plandiff` 体积主要来自内嵌 diff：用 `--max-diff-lines` 与 `--max-file-bytes` 控制。
- 代理是线程化的，隧道用 64 KiB 块转发；单次 `drygate run` 自身开销在 ~0.3–0.8 s 量级（不含被观测 agent）。
