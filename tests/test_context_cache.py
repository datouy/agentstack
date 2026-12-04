"""Context cache must cover every source that ctxplane can compile."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
import sys

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agentstack import context_cache


class ContextCacheKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agentstack-cache-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_nested_repomap_is_part_of_the_cache_key(self) -> None:
        repomap = self.root / "service" / ".ctx" / "repomap.md"
        repomap.parent.mkdir(parents=True)
        repomap.write_text("# service map\n", encoding="utf-8")
        key = context_cache.build_key(self.root, "0.1.1")
        self.assertEqual(
            [item["path"] for item in key["files"]],
            ["service/.ctx/repomap.md"],
        )

    def test_context_file_symlink_hashes_target_content(self) -> None:
        shared = self.root / "shared-rules.md"
        shared.write_text("- use tabs\n", encoding="utf-8")
        link = self.root / "AGENTS.md"
        try:
            link.symlink_to(shared)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        first = context_cache.fingerprint(context_cache.build_key(self.root, "0.1.1"))
        shared.write_text("- use spaces\n", encoding="utf-8")
        second = context_cache.fingerprint(context_cache.build_key(self.root, "0.1.1"))
        self.assertNotEqual(first, second)


if __name__ == "__main__":
    unittest.main()
