"""agentstack —— 把 replaykit / ctxplane / drygate 串成「一次任务，三份证据」。

三个包各自独立、各自可装；这一层只做三件事：

1. 把三次观测收进同一个 run 目录（``.agentstack/runs/<id>/``）；
2. 用一份 ``session.json`` 记下版本、git sha、命令、每个阶段的结果；
3. 做一致性校验 —— 防止拿上一次的 cassette 或别人的 plandiff 来判这次。

刻意不做的事：不重写三个包的任何逻辑，不做 dashboard，不做打分。
"""

from __future__ import annotations

__version__ = "0.3.1"

#: 写进每一份 session.json 的标识。
SESSION_SCHEMA = "agentstack/session@1"

__all__ = ["__version__", "SESSION_SCHEMA"]
