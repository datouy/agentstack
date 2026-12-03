#!/usr/bin/env python3
"""免安装入口：`python run.py <args>` 等价于 `replaykit <args>`。

这样克隆仓库后不需要 `pip install -e .` 就能跑演示与测试。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from replaykit.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
