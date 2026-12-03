"""Directive extraction: target mapping, polarity inversion, conflicts."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.directives import (  # noqa: E402
    Directive,
    all_targets,
    analyse_sentence,
    extract_directives,
    find_conflicts,
    normalise_text,
)


def polarity(sentence: str):
    analysed = analyse_sentence(sentence)
    if analysed is None:
        return None
    target, sign, _strength = analysed
    return target, sign


class PolarityTest(unittest.TestCase):
    def test_positive_directions(self) -> None:
        cases = {
            "Always use tabs for indentation.": ("indentation", 1),
            "Always add unit tests for every function.": ("tests", 1),
            "Use type annotations on public functions.": ("types", 1),
            "Write comments for every public function.": ("comments", 1),
            "Always commit your changes.": ("commits", 1),
            "Reply in Chinese to the user.": ("language", 1),
            "Only change the necessary files.": ("scope_of_change", 1),
        }
        for sentence, expected in cases.items():
            with self.subTest(sentence=sentence):
                self.assertEqual(polarity(sentence), expected)

    def test_negation_flips_polarity(self) -> None:
        cases = {
            "Never add unit tests.": ("tests", -1),
            "Do not write comments.": ("comments", -1),
            "Don't commit changes automatically.": ("commits", -1),
            "Avoid adding new dependencies.": ("dependencies", -1),
            "Answer in English only.": ("language", -1),
            "You may refactor broadly.": ("scope_of_change", -1),
        }
        for sentence, expected in cases.items():
            with self.subTest(sentence=sentence):
                self.assertEqual(polarity(sentence), expected)

    def test_negative_phrase_is_not_double_flipped(self) -> None:
        # "no tests" already carries the negation: it must stay -1, not flip to +1
        self.assertEqual(polarity("No test coverage for scripts."), ("tests", -1))
        self.assertEqual(polarity("Tests are optional here."), ("tests", -1))

    def test_chinese_negation(self) -> None:
        self.assertEqual(polarity("禁止新增依赖。"), ("dependencies", -1))
        self.assertEqual(polarity("不要写注释。"), ("comments", -1))
        self.assertEqual(polarity("必须写单元测试。"), ("tests", 1))

    def test_opposite_directions_inside_one_sentence_agree(self) -> None:
        directives = extract_directives("- Use spaces, never tabs.\n")
        signs = {item.polarity for item in directives if item.target == "indentation"}
        self.assertEqual(signs, {-1})

    def test_non_directive_sentences_are_ignored(self) -> None:
        for sentence in (
            "Read the diff before running anything.",
            "This file is read by several agents.",
            "The editor configuration follows it.",
        ):
            with self.subTest(sentence=sentence):
                self.assertIsNone(analyse_sentence(sentence))

    def test_strength_detection(self) -> None:
        hard = extract_directives("- Never use tabs.\n")
        soft = extract_directives("- Prefer spaces here.\n")
        self.assertEqual(hard[0].strength, "hard")
        self.assertEqual(soft[0].strength, "soft")

    def test_code_spans_do_not_create_directives(self) -> None:
        # a path named 0001-use-tabs.md must not be read as "use tabs"
        directives = extract_directives("- See `docs/adr/0001-use-tabs.md` for history.\n")
        self.assertEqual([item for item in directives if item.target == "indentation"], [])

    def test_headings_and_fences_are_skipped(self) -> None:
        body = "# Use tabs\n\n```\nuse tabs\n```\n"
        self.assertEqual(extract_directives(body), [])


class ConflictTest(unittest.TestCase):
    def _directives(self) -> list:
        return extract_directives(
            "- Always use tabs for indentation.\n- Never add unit tests.\n",
            path="AGENTS.md",
        ) + extract_directives(
            "- Use 4 spaces, never tabs.\n- Always add unit tests.\n",
            path="CLAUDE.md",
        )

    def test_conflict_detected_across_files(self) -> None:
        pairs = find_conflicts(
            self._directives(),
            {"AGENTS.md": ["**/*"], "CLAUDE.md": ["**/*"]},
        )
        targets = {left.target for left, _right in pairs}
        self.assertEqual(targets, {"indentation", "tests"})

    def test_no_conflict_when_scopes_do_not_overlap(self) -> None:
        pairs = find_conflicts(
            self._directives(),
            {"AGENTS.md": ["src/**"], "CLAUDE.md": ["docs/**"]},
        )
        self.assertEqual(pairs, [])

    def test_no_conflict_when_polarity_agrees(self) -> None:
        directives = extract_directives(
            "- Always use tabs.\n", path="A.md"
        ) + extract_directives("- Use tabs everywhere.\n", path="B.md")
        self.assertEqual(find_conflicts(directives, {"A.md": ["**/*"], "B.md": ["**/*"]}), [])

    def test_label_is_human_readable(self) -> None:
        directive = Directive(text="x", target="tests", polarity=-1, strength="hard", line=3)
        self.assertEqual(directive.label(), "tests=-1 (skip tests)")


class NormaliseTest(unittest.TestCase):
    def test_normalise_text_collapses_noise(self) -> None:
        self.assertEqual(
            normalise_text("  Always   ADD unit-tests!! "), "always add unit tests"
        )

    def test_target_vocabulary_is_complete(self) -> None:
        self.assertGreaterEqual(
            set(all_targets()),
            {
                "indentation",
                "tests",
                "types",
                "comments",
                "formatting",
                "dependencies",
                "commits",
                "error_handling",
                "logging",
                "language",
                "scope_of_change",
            },
        )


if __name__ == "__main__":
    unittest.main()
