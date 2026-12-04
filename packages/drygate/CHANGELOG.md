# Changelog

所有值得注意的变更都记在这里。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

## [0.1.2] - 2026-12-04

### Added
- `run --offline-proxy`：记录所有出网目标，但拒绝非 loopback 转发，供嵌套 cassette 回放使用。
- `run --copy-mode auto|reflink|copy`：优先 reflink / copy-on-write，失败后并行普通复制；
  `reflink` 模式在文件系统不支持时明确失败。
- `workspace_copy` 统计新增耗时、reflink 数、回退复制数和 worker 数。

### Changed
- 工作区复制从逐文件串行 `shutil.copy2()` 改为最多 8 个 I/O worker 的并行回退路径。
- 文件快照遇到无法读取或无法计算哈希的文件时明确失败，不再静默生成漏项的 plandiff。

## [0.1.1] - 2026-12-03

### Added
- **`observations.coverage`**：产物现在自己回答「你到底看见了什么」——
  `runtimes[]`（每个运行时的观测级别：`python` → `socket-hook+proxy`、
  `shim:<cmd>` → `proxy-only`、其它 → `none`）、`unobserved_runtimes[]`、
  `network_verified`、`duplicates_collapsed`、`note`。
  之前 agent 起一个 node 子进程去发请求时，`network` 数组是空的，而审阅者会把
  「空数组」读成「没有出网」—— 这是这个项目最危险的一种误导。
- **`N003 runtime-unobserved`（warning）**：只要本次运行里有未挂钩的运行时，门禁就把
  「网络判定不完整」顶到 PR 上，而不是留在文档里。
- `drygate report` 打印 `coverage` 段；`network` 为空但存在未挂钩运行时，会明确写
  「不能据此认为没出网」。
- `tests/test_coverage.py`（14 条）：去重、覆盖率、N003、旧产物向后兼容。

### Changed
- **命令去重**：同一条命令在 Windows 上会被记三次（PATH shim 的 `git.CMD`、shim 转手
  真 exe 的 `git.exe`、agent 自己的 `python-popen` 钩）。现在按「argv 归一化后相同 +
  cwd 相同 + argv[0] 原始写法不同」折叠成一条，`layers` / `observed_as` 保留全部来源。
  `cost.commands`、`max_commands` 与 deny_commands 的命中次数不再虚高；同一写法出现两次
  （agent 连跑两次 `pytest`）不折叠。
- `drygate run -- python agent.py` 里的裸 `python` / `python3` / `py` 现在解析为
  **当前解释器**，不再由 `PATH` 决定（venv 未激活、pipx、uvx、CI 里用绝对路径调用时，
  被观测进程会落到另一个解释器上）。显式写绝对路径则照办。
- CLI 错误边界：可预期的错误（缺文件 / 策略写错 / plandiff 坏了）只输出一行可操作的说明
  + 退出码 2；`--debug` 才打印完整 traceback。

## [0.1.0] - 2026-12-03

首个可用版本：把一次 agent 运行变成一份可裁定的 `plandiff.json`。

### Added

- `drygate init`：生成 `drygate.policy.json` 模板与 `.drygateignore`；已存在则拒绝覆盖（退出码 2）。
- `drygate run`：
  - `--workdir copy`（默认，临时副本，零副作用）/ `--workdir in-place`（先快照）。
  - before/after 文件快照（`size` / `sha256` / `mtime_ns`），内容 stash 支撑 unified diff。
  - 收录代理：普通 HTTP 转发 + `CONNECT` 目标记录；允许则裸字节隧道，拒绝回 403/502；**不做 MITM**。
  - PATH shim：`rm/del/git/curl/wget/ssh/scp/docker/npm/pnpm/pip/powershell/bash/sh` 共 14 个 wrapper，
    记录 `argv` / `cwd` / `pid` / `exit`；三重防递归（生成期排除、launcher 拒执行 shim 目录内路径、深度上限 8）。
  - `sitecustomize.py` 注入：钩 `socket.connect` / `connect_ex` / `getaddrinfo`；`strict` 模式未授权即抛
    `ConnectionRefusedError`，`observe` 模式只记录；包不可 import 时降级到自包含 fallback。
  - `DRYGATE_TOOL_LOG` 收集结构化工具调用。
  - `--json-out` / `--keep-workdir` / `--max-diff-lines` / `--max-file-bytes` / `--max-hash-bytes` / `--timeout` / `--echo` / `--verbose`。
- `drygate check`：策略裁定，支持 `allow_write` / `deny_write` / `allow_hosts` / `deny_hosts` / `deny_commands` /
  五个 `max_*` 预算 / `require_tool_schema` / `on_violation`，外加 `--baseline` 行为 diff（`D001`–`D004`）。
- 四种输出格式：`markdown`（PR comment）/ `json`（`drygate/verdict@1`）/ `sarif`（2.1.0）/ `junit`。
- `drygate report`：终端人读摘要，`--no-color` 可关颜色。
- `drygate doctor`：环境自检（python / git / 平台 / 临时目录 / shim 生成与防递归 / 代理绑定）。
- `plandiff.json` schema `drygate/plandiff@1`，含 `observations.limits` 自述观测上限。
- `examples/demo-agent`：越权写 `.github/`、写 `secrets/`、`git push --force`、`rm -rf`、访问未授权域名、
  调参数漂移工具的可运行「坏 agent」。
- 152 个 unittest，Windows / Linux 同一套；`.github/workflows/ci.yml` 双平台跑测试与 demo。

### Known limitations

- 观测是 best-effort（PATH shim + socket 钩子 + 代理 + 文件快照），**不是**内核级隔离。
- 绝对路径调用、shell 内建命令、非 Python 进程绕过代理的裸 TCP、TLS 内容均不可见。
- `--workdir copy` 需要复制整仓（大仓库慢）。
