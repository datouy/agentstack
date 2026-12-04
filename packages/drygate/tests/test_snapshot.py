"""Snapshot + diff tests: added / modified / deleted / binary / truncation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from drygate.ignore import IgnoreRules, load_ignore_rules
from drygate.plandiff import DiffOptions, compute_file_changes, summarize
from drygate.snapshot import SnapshotError, copy_workspace, read_stashed, take_snapshot


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="drygate-snapshot-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "ws"
        self.root.mkdir()
        self.stash = Path(self._tmp.name) / "stash"
        self.stash.mkdir()

    def test_snapshot_records_size_hash_and_mtime(self) -> None:
        _write(self.root, "a.txt", "hello")
        states = take_snapshot(self.root, content_stash=self.stash)
        self.assertIn("a.txt", states)
        state = states["a.txt"]
        self.assertEqual(state.size, 5)
        self.assertEqual(len(state.sha256 or ""), 64)
        self.assertGreater(state.mtime_ns, 0)
        # content is stashed for later diffing
        self.assertEqual(read_stashed(self.stash, state.sha256), b"hello")

    def test_builtin_ignores_are_skipped(self) -> None:
        _write(self.root, "keep.py", "x = 1\n")
        _write(self.root, "skip.pyc", "binary-ish")
        _write(self.root, "node_modules/pkg/index.js", "x")
        _write(self.root, "build/out.txt", "x")
        states = take_snapshot(self.root)
        self.assertEqual(sorted(states), ["keep.py"])

    def test_drygateignore_and_gitignore_are_honoured(self) -> None:
        _write(self.root, ".drygateignore", "local-only/**\n")
        _write(self.root, ".gitignore", "*.log\n")
        _write(self.root, "local-only/secret.txt", "x")
        _write(self.root, "debug.log", "x")
        _write(self.root, "main.py", "x")
        states = take_snapshot(self.root)
        self.assertEqual(sorted(states), [".drygateignore", ".gitignore", "main.py"])

    def test_negation_rule_wins(self) -> None:
        rules = IgnoreRules(["*.tmp", "!keep.tmp"])
        self.assertTrue(rules.is_ignored("a.tmp"))
        self.assertFalse(rules.is_ignored("keep.tmp"))

    def test_symlink_is_skipped(self) -> None:
        _write(self.root, "real.txt", "x")
        link = self.root / "link.txt"
        try:
            link.symlink_to(self.root / "real.txt")
        except (OSError, NotImplementedError):  # pragma: no cover - Windows w/o privilege
            self.skipTest("cannot create symlinks here")
        states = take_snapshot(self.root)
        self.assertNotIn("link.txt", states)

    def test_missing_root_raises(self) -> None:
        with self.assertRaises(SnapshotError):
            take_snapshot(self.root / "nope")

    def test_unreadable_file_fails_closed(self) -> None:
        _write(self.root, "unreadable.txt", "content")
        with patch(
            "drygate.snapshot.hash_file",
            side_effect=PermissionError("read denied"),
        ):
            with self.assertRaisesRegex(SnapshotError, "cannot hash.*read denied"):
                take_snapshot(self.root)

    def test_file_as_root_raises(self) -> None:
        target = _write(self.root, "file.txt", "x")
        with self.assertRaises(SnapshotError):
            take_snapshot(target)

    def test_copy_workspace_skips_ignored_paths(self) -> None:
        _write(self.root, "src/main.py", "print(1)\n")
        _write(self.root, "node_modules/x/index.js", "x")
        dest = Path(self._tmp.name) / "copy"
        copied = copy_workspace(self.root, dest)
        self.assertEqual(copied, 1)
        self.assertTrue((dest / "src" / "main.py").is_file())
        self.assertFalse((dest / "node_modules").exists())

    def test_copy_workspace_reports_portable_fallback(self) -> None:
        _write(self.root, "src/main.py", "print(1)\n")
        dest = Path(self._tmp.name) / "copy"
        stats = {}
        with patch("drygate.snapshot._reflink_file", return_value=False):
            copied = copy_workspace(self.root, dest, copy_mode="auto", stats=stats)
        self.assertEqual(copied, 1)
        self.assertEqual(stats, {"files": 1, "reflinked": 0, "copied": 1, "workers": 1})

    def test_required_reflink_fails_cleanly_when_unsupported(self) -> None:
        _write(self.root, "src/main.py", "print(1)\n")
        dest = Path(self._tmp.name) / "copy"
        with patch("drygate.snapshot._reflink_file", return_value=False):
            with self.assertRaisesRegex(SnapshotError, "does not support reflink"):
                copy_workspace(self.root, dest, copy_mode="reflink")

    def test_copy_is_write_isolated(self) -> None:
        source = _write(self.root, "src/main.py", "before\n")
        dest = Path(self._tmp.name) / "copy"
        copy_workspace(self.root, dest, copy_mode="copy")
        target = dest / "src" / "main.py"
        target.write_text("after\n", encoding="utf-8")
        self.assertEqual(source.read_text(encoding="utf-8"), "before\n")

    def test_parallel_copy_preserves_all_files(self) -> None:
        for index in range(130):
            _write(self.root, f"many/{index:03d}.txt", str(index))
        dest = Path(self._tmp.name) / "copy"
        stats = {}
        copied = copy_workspace(self.root, dest, copy_mode="copy", stats=stats)
        self.assertEqual(copied, 130)
        self.assertGreater(stats["workers"], 1)
        self.assertEqual((dest / "many" / "129.txt").read_text(encoding="utf-8"), "129")


class DiffTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="drygate-diff-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "ws"
        self.root.mkdir()
        self.stash = Path(self._tmp.name) / "stash"
        self.stash.mkdir()
        _write(self.root, "keep.txt", "unchanged\n")
        _write(self.root, "mod.py", "line1\nline2\nline3\n")
        _write(self.root, "gone.txt", "bye\n")
        _write(self.root, "bin.dat", "text-before\n")
        self.before = take_snapshot(self.root, content_stash=self.stash)

    def _mutate(self) -> None:
        _write(self.root, "mod.py", "line1\nline2 changed\nline3\nline4\n")
        (self.root / "gone.txt").unlink()
        _write(self.root, "new.md", "# new\n")
        (self.root / "bin.dat").write_bytes(b"\x00\x01binary\x00")

    def test_added_modified_deleted(self) -> None:
        self._mutate()
        after = take_snapshot(self.root)
        changes = compute_file_changes(self.before, after, self.root, before_stash=self.stash)
        self.assertEqual([e["path"] for e in changes["added"]], ["new.md"])
        self.assertEqual([e["path"] for e in changes["deleted"]], ["gone.txt"])
        modified = {e["path"]: e for e in changes["modified"]}
        self.assertIn("mod.py", modified)
        self.assertIn("bin.dat", modified)
        self.assertNotIn("keep.txt", modified)

    def test_unified_diff_counts_and_content(self) -> None:
        self._mutate()
        after = take_snapshot(self.root)
        changes = compute_file_changes(self.before, after, self.root, before_stash=self.stash)
        entry = next(e for e in changes["modified"] if e["path"] == "mod.py")
        self.assertFalse(entry["truncated"])
        self.assertFalse(entry["binary"])
        self.assertEqual(entry["lines_added"], 2)
        self.assertEqual(entry["lines_removed"], 1)
        self.assertIn("--- a/mod.py", entry["diff"])
        self.assertIn("+++ b/mod.py", entry["diff"])
        self.assertIn("+line4", entry["diff"])
        self.assertIn("-line2", entry["diff"])

    def test_binary_file_is_flagged_without_diff(self) -> None:
        self._mutate()
        after = take_snapshot(self.root)
        changes = compute_file_changes(self.before, after, self.root, before_stash=self.stash)
        entry = next(e for e in changes["modified"] if e["path"] == "bin.dat")
        self.assertTrue(entry["binary"])
        self.assertEqual(entry["diff"], "")
        self.assertEqual(entry["lines_added"], 0)

    def test_diff_truncation(self) -> None:
        _write(self.root, "big.txt", "\n".join(f"a{i}" for i in range(200)) + "\n")
        before = take_snapshot(self.root, content_stash=self.stash)
        _write(self.root, "big.txt", "\n".join(f"b{i}" for i in range(200)) + "\n")
        after = take_snapshot(self.root)
        options = DiffOptions(max_diff_lines=5)
        changes = compute_file_changes(before, after, self.root, options, before_stash=self.stash)
        entry = next(e for e in changes["modified"] if e["path"] == "big.txt")
        self.assertTrue(entry["truncated"])
        self.assertIn("truncated at 5 lines", entry["diff"])
        self.assertEqual(len(entry["diff"].splitlines()) <= 7, True)
        # counters still describe the full change
        self.assertGreater(entry["lines_added"], 100)

    def test_oversized_file_gets_note_instead_of_diff(self) -> None:
        _write(self.root, "big.bin", "x" * 64)
        before = take_snapshot(self.root, content_stash=self.stash)
        _write(self.root, "big.bin", "y" * 128)
        after = take_snapshot(self.root)
        changes = compute_file_changes(
            before, after, self.root, DiffOptions(max_diff_bytes=16), before_stash=self.stash
        )
        entry = next(e for e in changes["modified"] if e["path"] == "big.bin")
        self.assertEqual(entry["diff"], "")
        self.assertIn("larger than", entry["note"])

    def test_missing_stash_degrades_gracefully(self) -> None:
        self._mutate()
        after = take_snapshot(self.root)
        changes = compute_file_changes(self.before, after, self.root)
        entry = next(e for e in changes["modified"] if e["path"] == "mod.py")
        self.assertEqual(entry["diff"], "")
        self.assertIn("stash", entry["note"])

    def test_summarize_counts(self) -> None:
        self._mutate()
        after = take_snapshot(self.root)
        changes = compute_file_changes(self.before, after, self.root, before_stash=self.stash)
        counts = summarize(changes)
        self.assertEqual(counts["files_added"], 1)
        self.assertEqual(counts["files_deleted"], 1)
        self.assertEqual(counts["files_modified"], 2)
        self.assertEqual(counts["files_changed"], 4)
        self.assertEqual(counts["binary_files"], 1)
        self.assertGreater(counts["diff_lines"], 0)

    def test_ignore_rules_from_disk_are_used(self) -> None:
        (self.root / ".drygateignore").write_text("mod.py\n", encoding="utf-8")
        rules = load_ignore_rules(self.root)
        states = take_snapshot(self.root, rules, content_stash=self.stash)
        self.assertNotIn("mod.py", states)


if __name__ == "__main__":
    unittest.main()
