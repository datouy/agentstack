"""Manifest building, source discovery, globs and direct-invocation parity."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane import MANIFEST_SCHEMA, __version__  # noqa: E402
from ctxplane.manifest import (  # noqa: E402
    MANIFEST_NAME,
    build_manifest,
    detect_drift,
    discover_sources,
    load_manifest,
)
from ctxplane.util import (  # noqa: E402
    globs_overlap,
    normalize_globs,
    path_matches_globs,
)
from tests.helpers import TempRepoMixin  # noqa: E402


class DiscoverTest(TempRepoMixin):
    def test_every_source_kind_is_found(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "# a\n",
                "CLAUDE.md": "# c\n",
                "GEMINI.md": "# g\n",
                ".cursorrules": "- rule\n",
                ".clinerules": "- rule\n",
                ".github/copilot-instructions.md": "# copilot\n",
                ".cursor/rules/style.mdc": "---\nglobs: ['src/**']\n---\n\n- rule\n",
                ".ctx/repomap.md": "# map\n",
                "mcp.json": '{"mcpServers": {"fs": {}}}\n',
                "docs/adr/0001-x.md": "# adr\n",
                "skills/review/SKILL.md": "---\nname: review\n---\n",
                "src/app.py": "print('x')\n",
            }
        )
        kinds = {}
        for kind, path in discover_sources(root):
            kinds.setdefault(kind, []).append(path.name)
        self.assertEqual(len(kinds["rule"]), 7)
        self.assertEqual(kinds["adr"], ["0001-x.md"])
        self.assertEqual(kinds["skill"], ["SKILL.md"])
        self.assertEqual(kinds["mcp"], ["mcp.json"])
        self.assertEqual(kinds["repomap"], ["repomap.md"])

    def test_no_duplicate_entries_and_sorted_output(self) -> None:
        root = self.repo({"AGENTS.md": "# a\n", "CLAUDE.md": "# c\n"})
        found = discover_sources(root)
        names = [path.name for _kind, path in found]
        self.assertEqual(names, sorted(names))
        self.assertEqual(len(names), len(set(names)))


class BuildManifestTest(TempRepoMixin):
    def test_entry_fields(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": (
                    "# AGENTS\n\n## Style\n\n- Always use tabs for indentation.\n"
                )
            }
        )
        manifest = build_manifest(root)
        self.assertEqual(manifest.schema, MANIFEST_SCHEMA)
        self.assertEqual(manifest.tool["version"], __version__)
        self.assertEqual(len(manifest.entries), 1)
        entry = manifest.entries[0]
        self.assertEqual(entry.id, "rule:AGENTS.md")
        self.assertEqual(entry.kind, "rule")
        self.assertEqual(entry.scope, ["**/*"])
        self.assertEqual(entry.priority, 100)
        self.assertEqual(len(entry.hash), 12)
        self.assertGreater(entry.tokens_est, 0)
        self.assertEqual(entry.headings, ["AGENTS", "Style"])
        self.assertIn("generated_at", entry.provenance)
        self.assertEqual(entry.directives[0]["target"], "indentation")
        self.assertEqual(entry.directives[0]["polarity"], 1)

    def test_front_matter_scope_and_priority(self) -> None:
        root = self.repo(
            {
                ".cursor/rules/py.mdc": (
                    "---\ndescription: py\nglobs:\n  - src/**/*.py\npriority: 77\n---\n\n"
                    "- Use type annotations.\n"
                ),
                "skills/review/SKILL.md": (
                    "---\nname: review\nglobs: ['docs/**']\n---\n\n- Read first.\n"
                ),
            }
        )
        entries = {entry.path: entry for entry in build_manifest(root).entries}
        self.assertEqual(entries[".cursor/rules/py.mdc"].scope, ["src/**/*.py"])
        self.assertEqual(entries[".cursor/rules/py.mdc"].priority, 77)
        self.assertEqual(entries[".cursor/rules/py.mdc"].front_matter["description"], "py")
        self.assertEqual(entries["skills/review/SKILL.md"].scope, ["docs/**"])
        self.assertEqual(entries["skills/review/SKILL.md"].priority, 70)

    def test_mcp_servers_are_extracted(self) -> None:
        root = self.repo(
            {"mcp.json": json.dumps({"mcpServers": {"zeta": {}, "alpha": {}}})}
        )
        entry = build_manifest(root).entries[0]
        self.assertEqual(entry.front_matter["servers"], ["alpha", "zeta"])

    def test_broken_mcp_json_does_not_crash(self) -> None:
        root = self.repo({"mcp.json": "{broken"})
        manifest = build_manifest(root)
        self.assertEqual(len(manifest.entries), 1)
        self.assertNotIn("servers", manifest.entries[0].front_matter)

    def test_manifest_round_trip(self) -> None:
        root = self.repo({"AGENTS.md": "- Always use tabs.\n"})
        manifest = build_manifest(root)
        manifest.dump(root / MANIFEST_NAME)
        data = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertEqual(data["stats"]["entries"], 1)
        loaded = load_manifest(root / MANIFEST_NAME)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.entries[0].path, "AGENTS.md")
        self.assertEqual(loaded.entries[0].hash, manifest.entries[0].hash)

    def test_load_manifest_missing_or_broken(self) -> None:
        root = self.repo({"broken.json": "{not json"})
        self.assertIsNone(load_manifest(root / "nope.json"))
        self.assertIsNone(load_manifest(root / "broken.json"))

    def test_drift_detects_change(self) -> None:
        root = self.repo({"AGENTS.md": "- Always use tabs.\n"})
        build_manifest(root).dump(root / MANIFEST_NAME)
        self.assertTrue(detect_drift(root, root / MANIFEST_NAME).empty)
        (root / "AGENTS.md").write_text("- Always use spaces.\n", encoding="utf-8")
        drift = detect_drift(root, root / MANIFEST_NAME)
        self.assertFalse(drift.empty)
        self.assertEqual(len(drift.modified), 1)


class GlobTest(unittest.TestCase):
    def test_glob_matching(self) -> None:
        self.assertTrue(path_matches_globs("src/app.py", ["src/**/*.py"]))
        self.assertTrue(path_matches_globs("src/deep/nested/app.py", ["src/**"]))
        self.assertTrue(path_matches_globs("AGENTS.md", ["**/*"]))
        self.assertTrue(path_matches_globs(".cursor/rules/x.mdc", ["**/*"]))
        self.assertFalse(path_matches_globs("docs/x.md", ["src/**"]))

    def test_glob_overlap(self) -> None:
        self.assertTrue(globs_overlap("**/*", "src/**"))
        self.assertTrue(globs_overlap("src/**", "src/**/*.py"))
        self.assertFalse(globs_overlap("src/**", "docs/**"))
        self.assertTrue(globs_overlap("src/**/*.py", "src/**/*.py"))

    def test_normalize_globs(self) -> None:
        self.assertEqual(normalize_globs(None), ["**/*"])
        self.assertEqual(normalize_globs("a/**, b/**"), ["a/**", "b/**"])
        self.assertEqual(normalize_globs(["a/**"]), ["a/**"])
        self.assertEqual(normalize_globs(["./src/**"]), ["src/**"])
        self.assertEqual(normalize_globs(""), ["**/*"])

    def test_dot_directory_survives_normalisation(self) -> None:
        self.assertEqual(normalize_globs([".cursor/**"]), [".cursor/**"])


if __name__ == "__main__":
    unittest.main()
