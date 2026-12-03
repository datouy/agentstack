"""Front-matter: the hand written YAML subset parser."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.frontmatter import (  # noqa: E402
    FrontMatterError,
    parse_yaml_subset,
    read_front_matter,
    split_front_matter,
)


class ParseYamlSubsetTest(unittest.TestCase):
    def test_scalars_and_types(self) -> None:
        data = parse_yaml_subset(
            "\n".join(
                [
                    "name: review",
                    "priority: 80",
                    "ratio: 0.5",
                    "enabled: true",
                    "draft: false",
                    "empty: null",
                    'quoted: "hello world"',
                    "single: 'it''s fine'",
                ]
            )
        )
        self.assertEqual(data["name"], "review")
        self.assertEqual(data["priority"], 80)
        self.assertAlmostEqual(data["ratio"], 0.5)
        self.assertIs(data["enabled"], True)
        self.assertIs(data["draft"], False)
        self.assertIsNone(data["empty"])
        self.assertEqual(data["quoted"], "hello world")
        self.assertEqual(data["single"], "it's fine")

    def test_inline_and_block_lists(self) -> None:
        data = parse_yaml_subset(
            "\n".join(
                [
                    'globs: ["src/**/*.py", "tests/**"]',
                    "paths:",
                    "  - src/",
                    "  - docs/",
                ]
            )
        )
        self.assertEqual(data["globs"], ["src/**/*.py", "tests/**"])
        self.assertEqual(data["paths"], ["src/", "docs/"])

    def test_comments_are_ignored(self) -> None:
        data = parse_yaml_subset("name: review  # the skill name\n# whole line comment\n")
        self.assertEqual(data["name"], "review")

    def test_nested_mapping_one_level(self) -> None:
        data = parse_yaml_subset("meta:\n  owner: me\n  team: core\n")
        self.assertEqual(data["meta"], {"owner": "me", "team": "core"})

    def test_deep_nesting_is_rejected(self) -> None:
        with self.assertRaises(FrontMatterError):
            parse_yaml_subset("a:\n  b:\n      c: 1\n")


class SplitFrontMatterTest(unittest.TestCase):
    def test_present(self) -> None:
        text = "---\nname: review\n---\n# Title\n\nbody\n"
        data, body, body_line, present, raw = split_front_matter(text)
        self.assertTrue(present)
        self.assertEqual(data["name"], "review")
        self.assertEqual(body, "# Title\n\nbody")
        self.assertEqual(body_line, 4)
        self.assertEqual(raw, "name: review")

    def test_absent(self) -> None:
        text = "# Title\n\n- rule\n"
        data, body, body_line, present, _ = split_front_matter(text)
        self.assertFalse(present)
        self.assertEqual(data, {})
        self.assertEqual(body, text)
        self.assertEqual(body_line, 1)

    def test_unterminated_fence_raises(self) -> None:
        with self.assertRaises(FrontMatterError):
            split_front_matter("---\nname: x\n# no closing fence\n")

    def test_read_front_matter_never_raises(self) -> None:
        parsed = read_front_matter("---\nbroken: [\n")
        # unterminated fence -> treated as plain text body, no crash
        self.assertIn("broken", parsed.body)


class FrontMatterHelperTest(unittest.TestCase):
    def test_get_list_prefers_first_present_key(self) -> None:
        parsed = read_front_matter("---\nglobs: ['a/**']\npaths: ['b/**']\n---\nbody")
        self.assertEqual(parsed.get_list("globs", "paths"), ["a/**"])

    def test_get_list_accepts_comma_string(self) -> None:
        parsed = read_front_matter("---\nglobs: a/**, b/**\n---\nbody")
        self.assertEqual(parsed.get_list("globs"), ["a/**", "b/**"])

    def test_get_list_returns_empty_when_missing(self) -> None:
        parsed = read_front_matter("body")
        self.assertEqual(parsed.get_list("globs", "paths"), [])


if __name__ == "__main__":
    unittest.main()
