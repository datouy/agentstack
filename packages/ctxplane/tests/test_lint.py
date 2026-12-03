"""Lint checks: conflicts, stale refs, vague, duplicate, drift, budget."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.lint import run_lint  # noqa: E402
from ctxplane.manifest import MANIFEST_NAME, build_manifest  # noqa: E402
from tests.helpers import (  # noqa: E402
    CLEAN_REPO,
    VIOLATION_REPO,
    TempRepoMixin,
    code_of,
)


class ConflictCheckTest(TempRepoMixin):
    def test_error_level_conflict_is_reported(self) -> None:
        root = self.repo(VIOLATION_REPO)
        report = run_lint(root)
        conflicts = code_of(report.findings, "CONFLICT_DIRECTIVE")
        self.assertTrue(conflicts, "expected at least one CONFLICT_DIRECTIVE")
        self.assertTrue(all(item.severity == "error" for item in conflicts))
        joined = " ".join(item.message for item in conflicts)
        self.assertIn("indentation", joined)
        self.assertIn("tests", joined)
        self.assertEqual(report.exit_code(strict=False), 1)

    def test_conflict_grouped_per_target_and_file_pair(self) -> None:
        root = self.repo(VIOLATION_REPO)
        report = run_lint(root)
        conflicts = code_of(report.findings, "CONFLICT_DIRECTIVE")
        messages = [item.message for item in conflicts]
        self.assertEqual(len(set(messages)), len(messages), "duplicate conflict findings")
        for finding in conflicts:
            self.assertTrue(finding.suggestion)
            self.assertIn("priority", finding.suggestion)
            self.assertIn("requires", finding.message)
            self.assertIn("while", finding.message)

    def test_no_false_positive_when_direction_agrees(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Always use tabs for indentation.\n",
                "CLAUDE.md": "- Use tabs, tabs are the house style.\n",
                "context.budget.json": CLEAN_REPO["context.budget.json"],
            }
        )
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "CONFLICT_DIRECTIVE"), [])

    def test_disjoint_scopes_are_not_a_conflict(self) -> None:
        root = self.repo(
            {
                ".cursor/rules/py.mdc": (
                    "---\nglobs: ['src/**/*.py']\npriority: 90\n---\n\n"
                    "- Always use tabs for indentation.\n"
                ),
                ".cursor/rules/docs.mdc": (
                    "---\nglobs: ['docs/**/*.md']\npriority: 90\n---\n\n"
                    "- Use 4 spaces, never tabs.\n"
                ),
                "src/app.py": "print('x')\n",
                "docs/index.md": "# docs\n",
            }
        )
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "CONFLICT_DIRECTIVE"), [])


class StalePathTest(TempRepoMixin):
    def test_missing_path_reported(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Read `src/legacy/parser_old.py` first.\n",
                "src/app.py": "print('x')\n",
            }
        )
        report = run_lint(root)
        stale = code_of(report.findings, "STALE_PATH")
        self.assertEqual(len(stale), 1)
        self.assertIn("parser_old.py", stale[0].evidence)
        self.assertEqual(stale[0].severity, "warning")

    def test_existing_path_directory_and_dotdir_are_fine(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": (
                    "- Read `src/app.py` and `src/` and `.cursor/rules/style.mdc`.\n"
                ),
                "src/app.py": "print('x')\n",
                ".cursor/rules/style.mdc": "---\nglobs: ['src/**']\n---\n\n- ok\n",
            }
        )
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "STALE_PATH"), [])

    def test_path_aliases_are_not_stale_paths(self) -> None:
        """真实仓库（xyzw_web_helper）里 `@/` 与 `@components/` 被误报过。"""
        root = self.repo(
            {
                "CLAUDE.md": (
                    "- 别名 `@/` 指向 src，`@components/` 指向组件目录。\n"
                    "- 依赖 `@scope/pkg`。\n"
                ),
                "src/app.ts": "export {}\n",
            }
        )
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "STALE_PATH"), [])

    def test_extension_drift_is_reported_separately(self) -> None:
        """文档写 tokenStore.js、仓库里是 tokenStore.ts —— 不能报成「路径没了」。"""
        root = self.repo(
            {
                "CLAUDE.md": "- Token store 在 `src/stores/tokenStore.js`。\n",
                "src/stores/tokenStore.ts": "export const x = 1;\n",
            }
        )
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "STALE_PATH"), [])
        drift = code_of(report.findings, "STALE_EXTENSION")
        self.assertEqual(len(drift), 1)
        self.assertEqual(drift[0].severity, "info")
        self.assertIn("tokenStore.ts", drift[0].message)

    def test_urls_globs_commands_and_abs_paths_are_filtered(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": (
                    "- Docs live at `https://example.com/x` and `src/**/*.py`.\n"
                    "- Never touch `/etc/passwd` or `npm run build`.\n"
                    "- Always run `pytest` somewhere.\n"
                ),
                "src/app.py": "print('x')\n",
            }
        )
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "STALE_PATH"), [])


class StaleCommandTest(TempRepoMixin):
    def test_missing_npm_script_and_make_target(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Run `npm run test:unit` and `make release`.\n",
                "package.json": '{"scripts": {"test": "python -m unittest"}}\n',
                "Makefile": "build:\n\techo build\n",
            }
        )
        report = run_lint(root)
        stale = code_of(report.findings, "STALE_COMMAND")
        messages = " ".join(item.message for item in stale)
        self.assertEqual(len(stale), 2)
        self.assertIn("test:unit", messages)
        self.assertIn("release", messages)
        self.assertTrue(all(item.severity == "warning" for item in stale))

    def test_existing_scripts_modules_and_targets_are_fine(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": (
                    "- Run `npm run test`, `make build` and `python -m unittest`.\n"
                ),
                "package.json": '{"scripts": {"test": "python -m unittest"}}\n',
                "Makefile": "build:\n\techo build\n",
            }
        )
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "STALE_COMMAND"), [])

    def test_python_module_in_repo_is_fine(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Run `python -m tools.deploy`.\n",
                "tools/deploy.py": "print('deploy')\n",
            }
        )
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "STALE_COMMAND"), [])


class VagueCheckTest(TempRepoMixin):
    def test_vague_rules_reported(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": (
                    "- Follow the best practices of the language.\n"
                    "- 遵循最佳实践，代码要优雅。\n"
                )
            }
        )
        report = run_lint(root)
        vague = code_of(report.findings, "VAGUE_RULE")
        self.assertGreaterEqual(len(vague), 2)
        self.assertTrue(all(item.severity == "warning" for item in vague))
        self.assertTrue(all(item.suggestion for item in vague))


class DuplicateCheckTest(TempRepoMixin):
    def test_duplicate_suggests_which_copy_to_keep(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Always add unit tests for every function.\n",
                ".clinerules": "- Always add unit tests for every function.\n",
                "context.budget.json": CLEAN_REPO["context.budget.json"],
            }
        )
        report = run_lint(root)
        dupes = code_of(report.findings, "DUPLICATE_RULE")
        self.assertEqual(len(dupes), 1)
        # AGENTS.md is shallower and not a dotfile, so it is the keeper
        self.assertIn("AGENTS.md", dupes[0].suggestion)
        self.assertEqual(dupes[0].path, ".clinerules")

    def test_near_duplicate_uses_jaccard(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Always add unit tests for every function you write.\n",
                "CLAUDE.md": "- Always add unit tests for every single function you write.\n",
                "context.budget.json": CLEAN_REPO["context.budget.json"],
            }
        )
        report = run_lint(root)
        self.assertTrue(code_of(report.findings, "DUPLICATE_RULE"))

    def test_single_file_has_no_duplicate_finding(self) -> None:
        root = self.repo({"AGENTS.md": "- Always add unit tests.\n"})
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "DUPLICATE_RULE"), [])


class DriftCheckTest(TempRepoMixin):
    def test_missing_manifest_is_reported(self) -> None:
        root = self.repo({"AGENTS.md": "- Always use tabs.\n"})
        report = run_lint(root)
        drift = code_of(report.findings, "MANIFEST_DRIFT")
        self.assertEqual(len(drift), 1)
        self.assertIn(MANIFEST_NAME, drift[0].path)

    def test_clean_manifest_has_no_drift(self) -> None:
        root = self.repo(CLEAN_REPO)
        build_manifest(root).dump(root / MANIFEST_NAME)
        report = run_lint(root)
        self.assertEqual(code_of(report.findings, "MANIFEST_DRIFT"), [])

    def test_modified_deleted_and_added_are_detected(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Always use tabs.\n",
                "CLAUDE.md": "- Be careful.\n",
                "GEMINI.md": "- Be careful too.\n",
            }
        )
        build_manifest(root).dump(root / MANIFEST_NAME)
        (root / "AGENTS.md").write_text("- Always use spaces.\n", encoding="utf-8")
        (root / "GEMINI.md").unlink()
        (root / "skills/deploy/SKILL.md").parent.mkdir(parents=True, exist_ok=True)
        (root / "skills/deploy/SKILL.md").write_text(
            "---\nname: deploy\n---\n\n- Deploy carefully.\n", encoding="utf-8"
        )
        report = run_lint(root)
        drift = code_of(report.findings, "MANIFEST_DRIFT")
        paths = {item.path for item in drift}
        self.assertIn("AGENTS.md", paths)
        self.assertIn("GEMINI.md", paths)
        self.assertIn("skills/deploy/SKILL.md", paths)
        messages = " ".join(item.message for item in drift)
        self.assertIn("hash drift", messages)
        self.assertIn("no longer on disk", messages)
        self.assertIn("not in the manifest", messages)


class BudgetCheckTest(TempRepoMixin):
    def test_global_overrun_is_an_error(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Always use tabs for indentation.\n" * 20,
                "context.budget.json": '{"max_context_tokens": 10, "per_file_tokens": 10000}',
            }
        )
        report = run_lint(root)
        budget = code_of(report.findings, "BUDGET_EXCEEDED")
        errors = [item for item in budget if item.severity == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("max_context_tokens", errors[0].message)

    def test_per_file_overrun_is_a_warning(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Always use tabs for indentation.\n" * 10,
                "context.budget.json": '{"max_context_tokens": 100000, "per_file_tokens": 5}',
            }
        )
        report = run_lint(root)
        budget = code_of(report.findings, "BUDGET_EXCEEDED")
        warnings = [item for item in budget if item.severity == "warning"]
        self.assertTrue(warnings)
        self.assertIn("per_file_tokens", warnings[0].message)

    def test_warn_at_pct_produces_warning(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Always use tabs for indentation.\n" * 5,
                "context.budget.json": '{"max_context_tokens": 80, "per_file_tokens": 10000, "warn_at_pct": 10}',
            }
        )
        report = run_lint(root)
        self.assertTrue(code_of(report.findings, "BUDGET_EXCEEDED"))


class ReportRenderingTest(TempRepoMixin):
    def test_text_json_and_sarif_render(self) -> None:
        root = self.repo(VIOLATION_REPO)
        report = run_lint(root)
        text = report.to_text()
        self.assertIn("CONFLICT_DIRECTIVE", text)
        self.assertIn("summary:", text)

        payload = json.loads(report.to_json())
        self.assertEqual(payload["schema"], "ctxplane/lint/v1")
        self.assertTrue(payload["findings"])
        self.assertEqual(
            payload["counts"]["error"],
            len([f for f in payload["findings"] if f["severity"] == "error"]),
        )

        sarif = json.loads(report.to_sarif())
        self.assertEqual(sarif["version"], "2.1.0")
        self.assertEqual(sarif["runs"][0]["tool"]["driver"]["name"], "ctxplane")
        self.assertTrue(sarif["runs"][0]["results"])
        for result in sarif["runs"][0]["results"]:
            self.assertIn("ruleId", result)
            self.assertIn("level", result)
            self.assertGreaterEqual(result["locations"][0]["physicalLocation"]["region"]["startLine"], 1)

    def test_strict_upgrades_warnings_to_non_zero(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Follow the best practices.\n",
                "context.budget.json": CLEAN_REPO["context.budget.json"],
            }
        )
        report = run_lint(root)
        self.assertFalse(report.errors)
        self.assertEqual(report.exit_code(strict=False), 0)
        self.assertEqual(report.exit_code(strict=True), 1)

    def test_only_filter_limits_checks(self) -> None:
        root = self.repo(VIOLATION_REPO)
        report = run_lint(root, only=["budget"])
        self.assertEqual(report.stats["checks"], ["budget"])
        self.assertEqual(code_of(report.findings, "CONFLICT_DIRECTIVE"), [])


if __name__ == "__main__":
    unittest.main()
