# Contributing

## 开发环境

需要 Python 3.10+。构建发行包需要 `build` 和 `twine`；`replaykit` 的 Node 守卫测试需要 Node 20。

```bash
python -m venv .venv
. .venv/bin/activate              # Windows: .venv\Scripts\Activate.ps1
python -m pip install -e .
python -m unittest discover -s tests -t .
```

三个子包有各自测试：

```bash
cd packages/replaykit && python -m unittest discover -s tests -t .
cd packages/ctxplane  && python -m unittest discover -s tests -t .
cd packages/drygate   && python -m unittest discover -s tests -t .
```

## 修改约定

- 新行为必须写入 `session.json`，不能只存在终端输出里。
- 环境失败和门禁失败必须保持不同的退出码与状态。
- 不静默吞掉观测盲区；需要写入 `observations.coverage` 或一致性告警。
- 不新增硬依赖，除非先说明标准库无法满足的原因。
- 修改 CLI 参数、发行名、产物 schema 或策略格式时，同时更新文档和 CHANGELOG。
- 不在日志、测试夹具或文档中加入真实密钥、cookie、私有 prompt 或生产数据。

## Pull Request

PR 描述需要包含：

- 要解决的问题和用户可见行为
- 变更范围与明确不处理的边界
- 执行过的测试和端到端场景
- 新增或变化的产物字段、退出码、兼容性影响
- 与敏感数据有关的风险

提交保持功能聚焦，并使用清晰的 Conventional Commits 消息。
