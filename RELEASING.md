# 发布流程

主仓库 `datouy/agentstack` 是四个发行包的权威来源：

| 发行名 | 源码目录 | 命令 |
|---|---|---|
| `agentstack-run` | `.` | `agentstack` |
| `agent-replaykit` | `packages/replaykit` | `replaykit` |
| `ctxplane` | `packages/ctxplane` | `ctx` |
| `drygate` | `packages/drygate` | `drygate` |

`datouy/replaykit`、`datouy/ctxplane`、`datouy/drygate` 是从本仓库通过
`git subtree split` 同步出来的独立仓库。发布版本必须从本仓库构建，独立仓库不单独修改版本。

## 发布前检查

```bash
python scripts/verify_release.py
python -m pip install build twine
rm -rf dist
for project in packages/replaykit packages/ctxplane packages/drygate .; do
  python -m build --sdist --wheel --outdir dist "$project"
done
python scripts/verify_release.py --dist dist
python -m twine check dist/*
```

主包版本在以下位置必须一致：

- `pyproject.toml`
- `src/agentstack/__init__.py`
- `CHANGELOG.md` 中的版本标题
- Git tag，例如 `0.3.0` 对应 `v0.3.0`

子包同样校验各自的 `pyproject.toml` 和 `__init__.py`。

## GitHub Release

1. 更新主包和需要发布的子包版本。
2. 把 `CHANGELOG.md` 的 `[Unreleased]` 内容移到对应版本标题。
3. 提交并推送 `main`。
4. 创建并推送 tag：

```bash
git tag -a v0.3.0 -m "agentstack 0.3.0"
git push origin v0.3.0
```

`.github/workflows/release.yml` 会构建四个 wheel 和 sdist，验证资源文件、入口点、
版本与 tag，在仓库外安装完整 wheel，然后创建 GitHub Release 并附加发行包。

发布提交完成后同步三个独立镜像仓库：

```bash
python scripts/sync_subtrees.py          # 只检查，不推送
python scripts/sync_subtrees.py --push   # 审阅后推送三个 main
```

镜像 URL 和 split SHA 会直接输出。正式发布以 monorepo tag 为准；独立仓库缺少 tag 时不影响
PyPI 或 GitHub Release。

## PyPI Trusted Publishing

第一次发布前，需要在 PyPI 为下面四个项目分别创建 Trusted Publisher：

| PyPI project | Owner | Repository | Workflow | Environment |
|---|---|---|---|---|
| `agent-replaykit` | `datouy` | `agentstack` | `release.yml` | `pypi` |
| `ctxplane` | `datouy` | `agentstack` | `release.yml` | `pypi` |
| `drygate` | `datouy` | `agentstack` | `release.yml` | `pypi` |
| `agentstack-run` | `datouy` | `agentstack` | `release.yml` | `pypi` |

在 GitHub 仓库中创建 `pypi` environment，并添加仓库变量
`PUBLISH_TO_PYPI=true`。完成这些外部配置后，下一次 tag 发布会自动上传到 PyPI。

发布任务会查询 PyPI，只上传尚不存在的文件名和版本。后续仅主包升版时，不会重复上传
已经发布过的子包版本；如果需要发布子包改动，必须同时提升该子包版本。

不要在仓库中保存 `TWINE_PASSWORD` 或 PyPI API token。工作流使用 OIDC 和
Trusted Publishing。

## 发布后检查

```bash
python -m pip index versions agentstack-run
python -m pip index versions agent-replaykit
python -m pip index versions ctxplane
python -m pip index versions drygate
python -m venv /tmp/agentstack-release
/tmp/agentstack-release/bin/python -m pip install "agentstack-run[all]"
/tmp/agentstack-release/bin/agentstack --version
/tmp/agentstack-release/bin/agentstack doctor --dir /tmp
```

如果任一项目已经发布过同一版本，PyPI 会拒绝覆盖。此时必须提升该包版本；不要删除或移动已发布 tag。
