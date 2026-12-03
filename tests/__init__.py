"""测试包：把 ``tests/`` 自己放进 sys.path，这样 ``-t .`` 与 ``-t tests`` 都能裸 import support。"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
