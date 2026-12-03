"""Glob matcher tests: ``**`` vs ``*``, case folding, Windows separators."""

from __future__ import annotations

import unittest

from drygate.globs import (
    compile_glob,
    iter_prefixes,
    match_any,
    match_path,
    matches_segment,
    normalize_path,
    PLATFORM_CASEFOLD,
)


class NormalizePathTests(unittest.TestCase):
    def test_backslashes_become_forward_slashes(self) -> None:
        self.assertEqual(normalize_path("src\\drygate\\cli.py"), "src/drygate/cli.py")
        self.assertEqual(normalize_path("./a//b/"), "a/b")
        self.assertEqual(normalize_path("C:\\tmp\\a.py"), "C:/tmp/a.py")

    def test_platform_casefold_constant(self) -> None:
        self.assertIsInstance(PLATFORM_CASEFOLD, bool)


class DoubleStarTests(unittest.TestCase):
    def test_double_star_crosses_directories(self) -> None:
        self.assertTrue(match_path("src/deep/nested/file.py", "src/**"))
        self.assertTrue(match_path("src/file.py", "src/**"))

    def test_single_star_does_not_cross_directories(self) -> None:
        self.assertFalse(match_path("src/deep/file.py", "src/*"))
        self.assertTrue(match_path("src/file.py", "src/*"))

    def test_leading_double_star_matches_zero_directories(self) -> None:
        self.assertTrue(match_path("file.py", "**/*.py"))
        self.assertTrue(match_path("a/b/file.py", "**/*.py"))

    def test_middle_double_star(self) -> None:
        self.assertTrue(match_path("a/b/c/d.md", "a/**/d.md"))
        self.assertTrue(match_path("a/d.md", "a/**/d.md"))

    def test_double_star_suffix_in_path(self) -> None:
        self.assertTrue(match_path("docs/readme.md", "docs/**"))


class SegmentRuleTests(unittest.TestCase):
    def test_pattern_without_slash_matches_any_segment(self) -> None:
        self.assertTrue(match_path("a/b/c.pyc", "*.pyc"))
        self.assertTrue(match_path("node_modules", "node_modules"))
        self.assertTrue(match_path("pkg/node_modules/index.js", "node_modules"))

    def test_pattern_with_slash_is_anchored(self) -> None:
        self.assertTrue(match_path(".github/workflows/ci.yml", ".github/**"))
        self.assertFalse(match_path("vendor/.github/ci.yml", ".github/**"))

    def test_matches_segment_helper(self) -> None:
        self.assertTrue(matches_segment("ab.py", "*.py"))
        self.assertFalse(matches_segment("a/b.py", "*.py"))


class CharacterClassAndQuestionTests(unittest.TestCase):
    def test_question_mark(self) -> None:
        self.assertTrue(match_path("a/b.txt", "a/?.txt"))
        self.assertFalse(match_path("a/bc.txt", "a/?.txt"))

    def test_character_class_and_negation(self) -> None:
        self.assertTrue(match_path("a/b1.txt", "a/[bc]1.txt"))
        self.assertTrue(match_path("a/c1.txt", "a/[bc]1.txt"))
        self.assertFalse(match_path("a/d1.txt", "a/[bc]1.txt"))
        self.assertTrue(match_path("a/d1.txt", "a/[!bc]1.txt"))

    def test_unterminated_class_is_literal(self) -> None:
        self.assertTrue(match_path("a[", "a["))
        pattern = compile_glob("a[")
        self.assertIsNotNone(pattern.match("a["))


class CaseSensitivityTests(unittest.TestCase):
    def test_explicit_case_insensitive(self) -> None:
        self.assertTrue(match_path("SRC/App.PY", "src/**", casefold=True))
        self.assertTrue(match_path("src/App.PY", "src/*.py", casefold=True))

    def test_explicit_case_sensitive(self) -> None:
        self.assertFalse(match_path("SRC/App.PY", "src/**", casefold=False))
        self.assertTrue(match_path("src/app.py", "src/**", casefold=False))

    def test_default_follows_platform(self) -> None:
        expected = match_path("SRC/app.py", "src/**", casefold=PLATFORM_CASEFOLD)
        self.assertEqual(match_path("SRC/app.py", "src/**"), expected)


class WindowsSeparatorTests(unittest.TestCase):
    def test_backslash_paths_match_slash_patterns(self) -> None:
        self.assertTrue(match_path("src\\nested\\a.py", "src/**/*.py"))
        self.assertTrue(match_path("src\\a.py", "src/*.py"))

    def test_backslash_patterns_match(self) -> None:
        self.assertTrue(match_path("src/a.py", "src\\*.py"))


class HelperTests(unittest.TestCase):
    def test_match_any_returns_matching_pattern(self) -> None:
        patterns = ["docs/**", "**/*.pem", "src/**"]
        self.assertEqual(match_any("src/main.py", patterns), "src/**")
        self.assertEqual(match_any("certs/key.pem", patterns), "**/*.pem")
        self.assertIsNone(match_any("evil/x.sh", patterns))

    def test_match_any_handles_empty_pattern_list(self) -> None:
        self.assertIsNone(match_any("a", []))

    def test_match_path_rejects_empty_pattern(self) -> None:
        self.assertFalse(match_path("a/b", ""))
        self.assertFalse(match_path("a/b", "   "))

    def test_iter_prefixes(self) -> None:
        self.assertEqual(list(iter_prefixes("a/b/c")), ["a", "a/b", "a/b/c"])


if __name__ == "__main__":
    unittest.main()
