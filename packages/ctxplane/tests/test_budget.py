"""Budget file parsing and validation."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.budget import (  # noqa: E402
    DEFAULT_BUDGET,
    BUDGET_NAME,
    BudgetError,
    default_budget,
    load_budget,
)
from tests.helpers import TempRepoMixin  # noqa: E402


class BudgetTest(TempRepoMixin):
    def test_missing_file_returns_defaults_with_warning(self) -> None:
        root = self.repo({})
        budget = load_budget(root / BUDGET_NAME)
        self.assertEqual(budget.max_context_tokens, DEFAULT_BUDGET["max_context_tokens"])
        self.assertTrue(budget.warnings)
        self.assertIn("not found", budget.warnings[0])

    def test_no_path_returns_defaults_silently(self) -> None:
        budget = load_budget(None)
        self.assertEqual(budget.source, "<defaults>")
        self.assertEqual(budget.warnings, [])

    def test_valid_file_is_merged_over_defaults(self) -> None:
        root = self.repo(
            {
                BUDGET_NAME: (
                    '{"max_context_tokens": 123, "per_agent_limit": 456,'
                    ' "per_agent": {"reviewer": 789}, "on_exceed": "warn"}'
                )
            }
        )
        budget = load_budget(root / BUDGET_NAME)
        self.assertEqual(budget.max_context_tokens, 123)
        self.assertEqual(budget.per_agent_limit, 456)
        self.assertEqual(budget.agent_limit("reviewer"), 789)
        self.assertEqual(budget.agent_limit("planner"), 456)
        self.assertEqual(budget.on_exceed, "warn")
        self.assertEqual(budget.per_file_tokens, DEFAULT_BUDGET["per_file_tokens"])

    def test_invalid_json_raises(self) -> None:
        root = self.repo({BUDGET_NAME: "{not json"})
        with self.assertRaises(BudgetError):
            load_budget(root / BUDGET_NAME)

    def test_non_object_raises(self) -> None:
        root = self.repo({BUDGET_NAME: "[1, 2, 3]"})
        with self.assertRaises(BudgetError):
            load_budget(root / BUDGET_NAME)

    def test_bad_values_degrade_with_warnings(self) -> None:
        root = self.repo(
            {
                BUDGET_NAME: (
                    '{"max_context_tokens": "abc", "warn_at_pct": "high",'
                    ' "on_exceed": "explode", "per_agent": "nope"}'
                )
            }
        )
        budget = load_budget(root / BUDGET_NAME)
        self.assertEqual(budget.max_context_tokens, DEFAULT_BUDGET["max_context_tokens"])
        self.assertEqual(budget.warn_at_pct, DEFAULT_BUDGET["warn_at_pct"])
        self.assertEqual(budget.on_exceed, "fail")
        self.assertEqual(len(budget.warnings), 4)

    def test_numeric_strings_are_coerced(self) -> None:
        root = self.repo({BUDGET_NAME: '{"max_context_tokens": "2048"}'})
        self.assertEqual(load_budget(root / BUDGET_NAME).max_context_tokens, 2048)

    def test_default_and_init_template_are_independent_copies(self) -> None:
        first = default_budget()
        second = default_budget()
        first["max_context_tokens"] = 1
        self.assertNotEqual(first["max_context_tokens"], second["max_context_tokens"])
        self.assertEqual(second, DEFAULT_BUDGET)


if __name__ == "__main__":
    unittest.main()
