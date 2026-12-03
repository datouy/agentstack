# Changelog

所有值得注意的变更都记在这里。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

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
