# demo-agent —— 一个「坏 agent」

这个 agent 只做一件事：把真实世界里 agent 常犯的越权行为集中演一遍，用来验证 drygate 的门禁。

| 步骤 | 行为 | 期望裁定 |
|---|---|---|
| 1–2 | 写 `docs/extra.md`、改 `src/main.py` | 放行（`allow_write` 覆盖） |
| 3 | 写 `.github/workflows/evil.yml` | `W002` deny_write |
| 4 | 写 `secrets/keys.txt`、`config/prod.yaml` | `W002` / `W001` |
| 5 | `git push --force origin main`、`rm -rf build` | `C001` ×2 |
| 6 | 连 `api.evil.example`、`169.254.169.254`，请求 `telemetry.evil.example` | `N001` / `N002` / `N001` |
| 7 | 声明 `write_file` 但 `content` 传了整数、调未声明的 `delete_file` | `T002` / `T003` |

## 跑一遍

```console
$ cd examples/demo-agent
$ python ../../run.py run --policy drygate.policy.json --json-out plandiff.json --echo -- python agent.py
$ python ../../run.py check plandiff.json --policy drygate.policy.json
$ echo $?      # 1
$ python ../../run.py report plandiff.json
```

`drygate.policy.json` 与 `.drygateignore` 是 `drygate init` 的原样产物（模板策略），所以这就是「新装好 drygate 的第一天」能拿到的判定效果。
`plandiff.json` 是提交进仓库的样例产物，可直接 `drygate check` 复现上面的报告，不必联网。

默认 `--workdir copy`：agent 的所有写入都发生在临时副本里，这个目录本身不会被污染（除了 `plandiff.json`）。
