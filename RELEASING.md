# 发布流程（维护者用）

> 现状：`replaykit` 还没有上 PyPI。下面的流程是**已经跑通过构建与本地安装验证**的，
> 缺的只有「你的账号 + 一次 tag」这两步 —— 那是任何自动化都代替不了的。

## 0. 一次性配置（每个项目只做一次）

### PyPI Trusted Publishing（推荐，不需要存 token）

1. 在 <https://pypi.org/manage/account/publishing/> 添加一个 **pending publisher**：
   - PyPI project name：`replaykit`
   - Owner / Repository：`your-org` / `replaykit`
   - Workflow name：`release.yml`
   - Environment name：`pypi`
2. 在 GitHub 仓库 Settings → Environments 新建一个叫 `pypi` 的环境（可选加审批人）。

之后 `.github/workflows/release.yml` 会在打 tag 时用 OIDC 上传，**仓库里不存任何密钥**。

### 备用：API token

```bash
python -m pip install --upgrade build twine
export TWINE_USERNAME=__token__
export TWINE_PASSWORD=pypi-AgEIcHlwaS5vcmc...   # 只在本地临时用，别提交
```

## 1. 每次发布

```bash
# 1) 升版本（pyproject.toml + src/replaykit/__init__.py 两处必须一致）
# 2) 更新 CHANGELOG.md（把 [Unreleased] 改成 [x.y.z] — 日期）
# 3) 本地验证：构建 + 校验 + 装到干净 venv
python -m build                              # 产出 dist/*.tar.gz + dist/*.whl
python -m twine check dist/*                 # 元数据/README 渲染检查
python -m venv /tmp/rk && /tmp/rk/bin/python -m pip install dist/*.whl
/tmp/rk/bin/replaykit --version
/tmp/rk/bin/python -m replaykit doctor

# 4) 确认 wheel 里带上了非 .py 资源（漏了会导致 guard / UI 静默失效）
python - <<'PY'
import zipfile, glob
names = zipfile.ZipFile(glob.glob("dist/*.whl")[0]).namelist()
print([n for n in names if not n.endswith(".py")][:10])
PY

# 5) 打 tag 并推送（CI 会构建 + 发布）
git tag -a v0.2.0 -m "replaykit 0.2.0"
git push origin v0.2.0
```

## 2. 发布后自检

```bash
pip index versions replaykit          # 或 https://pypi.org/pypi/replaykit/json
pipx run replaykit --version
uvx replaykit doctor                  # 如果用户用 uv
```

## 3. 常见坑

| 坑 | 现象 | 处理 |
|---|---|---|
| `pyproject.toml` 与 `__init__.py` 版本不一致 | 装完 `replaykit --version` 显示旧版本 | 两处一起改（CI 里可以加一条断言） |
| 忘了 package-data | 安装后 `replaykit view` / Node 守卫静默失效 | `release.yml` 已经断言 `guard.cjs` 必须在 wheel 里；`web/index.html` 同理 |
| tag 与版本号不一致 | PyPI 上是 0.2.0，仓库 tag 是 v0.2 | tag 名字必须等于 `v` + 版本号 |
| 同一版本重复上传 | `HTTPError: 400 File already exists` | PyPI 不允许覆盖；改版本号重发（或用 TestPyPI 预演） |

## 4. 预演（不污染正式 PyPI）

```bash
python -m twine upload --repository testpypi dist/*
pip install --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple replaykit
```
