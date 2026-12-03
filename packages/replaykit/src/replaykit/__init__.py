"""replaykit — Agent 的 `rr` + VCR + `git bisect`。

核心闭环（全部本地、零账号、零后端）：

    record  → cassette（纯 JSON，可 git diff、可 code review）
    run     → 断网、固定时钟/RNG，按 cassette 回放你的真实 agent 代码
    diff    → 事件级语义对齐，定位「第几步、哪个字段」首次分歧
    gate    → CI 门禁（步数/成本/工具白名单/基线分歧）
    bisect  → 把 cassette 当判定器，二分出引入回归的那个 commit
    fork    → 反事实：只换一个变量（模型/prompt/单步响应）重跑

设计红线：
  1. cassette 是人类可读的 JSON，不是私有二进制；
  2. 只做调试闭环，不做 dashboard、不做打分、不做 prompt 管理；
  3. 与 Langfuse / LangSmith / Phoenix / OTLP 互补 —— 它们是 importer 的上游。
"""

from __future__ import annotations

__version__ = "0.2.1"

from .cassette import Cassette, build_cassette, load_cassette, save_cassette  # noqa: E402
from .diff import DiffResult, diff_events, diff_runs  # noqa: E402
from .local import emit, tool_call  # noqa: E402
from .schema import CASSETTE_SCHEMA, SCHEMA_VERSION  # noqa: E402

__all__ = [
    "__version__",
    "CASSETTE_SCHEMA",
    "SCHEMA_VERSION",
    "Cassette",
    "build_cassette",
    "load_cassette",
    "save_cassette",
    "DiffResult",
    "diff_events",
    "diff_runs",
    "emit",
    "tool_call",
]
