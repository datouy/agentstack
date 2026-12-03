"""Source-checkout bootstrap so ``python -m ctxplane`` works without installing.

The real package lives in ``src/ctxplane`` (src-layout).  ``python -m`` puts the
current directory on ``sys.path`` but not ``src``, so on a fresh clone
``python -m ctxplane ...`` would fail with ``No module named ctxplane``.

This file therefore loads the real package *into this same module object*: after
import, ``sys.modules["ctxplane"]`` is the one and only ctxplane module, with
``__path__`` pointing at ``src/ctxplane`` and ``__version__`` / schema constants
taken from the real ``__init__.py``.  There is no second copy and no duplicated
state.

If you ``pip install -e .``, ``src`` ends up on ``sys.path`` through the
editable-install hook; either import path converges on the same files.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

_REAL_DIR = pathlib.Path(__file__).resolve().parent.parent / "src" / "ctxplane"

if _REAL_DIR.is_dir():
    # Point submodule search at the real package directory.
    __path__ = [str(_REAL_DIR)]
    _spec = importlib.util.spec_from_file_location(
        __name__,
        str(_REAL_DIR / "__init__.py"),
        submodule_search_locations=[str(_REAL_DIR)],
    )
    if _spec is not None and _spec.loader is not None:  # pragma: no branch
        _spec.loader.exec_module(sys.modules[__name__])
