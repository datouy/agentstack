"""Observation coverage + command de-duplication.

这两件事解决的是同一个信任问题：一份「什么都没发生」的 plandiff 可能有两种含义 ——
真的什么都没发生，或者我们根本看不见。覆盖率必须写进产物，而不是留在文档里。
"""

from __future__ import annotations

import unittest

from drygate.policy import DEFAULT_POLICY, Policy, evaluate
from drygate.plandiff import build_coverage, build_plandiff, collapse_duplicate_commands
from drygate.report import render_report


def _shim_entry(name: str, args, pid: int = 100, ts: float = 10.0) -> dict:
    return {
        "name": name,
        "argv": [f"C:\\obs\\shim\\{name}.CMD", *args],
        "cwd": "C:/ws",
        "pid": pid,
        "ts": ts,
        "real": f"C:\\bin\\{name}.exe",
        "depth": 0,
    }


def _popen_entry(argv, pid: int = 200) -> dict:
    return {
        "source": "python-popen",
        "name": argv[0],
        "argv": list(argv),
        "cwd": "C:/ws",
        "pid": pid,
    }


def _plandiff(**overrides) -> dict:
    document = {
        "schema": "drygate/plandiff@1",
        "run": {"id": "t", "argv": ["python", "agent.py"], "exit_code": 0, "duration_s": 1.0},
        "files": {"added": [], "modified": [], "deleted": []},
        "network": [],
        "commands": [],
        "tools": [],
        "cost": {},
        "observations": {"limits": []},
    }
    document.update(overrides)
    return document


class CollapseDuplicateCommandTests(unittest.TestCase):
    def test_three_layers_of_one_command_collapse_to_one(self) -> None:
        """shim wrapper + shim 转手真 exe + agent 自己的 Popen 钩 = 同一条命令。"""
        commands = [
            _shim_entry("git", ["push", "--force", "origin", "main"], pid=100),
            _popen_entry(["C:\\bin\\git.exe", "push", "--force", "origin", "main"], pid=100),
            _popen_entry(["git", "push", "--force", "origin", "main"], pid=200),
        ]
        kept, merged = collapse_duplicate_commands(commands)
        self.assertEqual(merged, 2)
        self.assertEqual(len(kept), 1)
        self.assertEqual(sorted(kept[0]["layers"]), ["python-popen", "shim"])
        self.assertIn("git", kept[0]["observed_as"])
        self.assertIn("git.cmd", kept[0]["observed_as"])

    def test_two_genuine_repeats_stay_two(self) -> None:
        """同一写法跑两次（agent 连调两次 pytest）不许被折叠。"""
        commands = [
            _popen_entry(["pytest", "-q"], pid=200),
            _popen_entry(["pytest", "-q"], pid=200),
        ]
        kept, merged = collapse_duplicate_commands(commands)
        self.assertEqual(merged, 0)
        self.assertEqual(len(kept), 2)

    def test_different_arguments_are_not_merged(self) -> None:
        commands = [
            _shim_entry("git", ["status"], pid=100),
            _popen_entry(["C:\\bin\\git.exe", "push", "--force"], pid=100),
        ]
        kept, merged = collapse_duplicate_commands(commands)
        self.assertEqual(merged, 0)
        self.assertEqual(len(kept), 2)

    def test_exit_code_from_a_later_layer_is_kept(self) -> None:
        commands = [
            _popen_entry(["git", "push"], pid=200),
            dict(_shim_entry("git", ["push"], pid=100), exit=128),
        ]
        kept, merged = collapse_duplicate_commands(commands)
        self.assertEqual(merged, 1)
        self.assertEqual(kept[0].get("exit"), 128)

    def test_argv_representative_is_the_clean_spelling(self) -> None:
        """折叠后 argv[0] 必须是 agent 自己写的 `git`，不是 shim 的绝对路径。"""
        commands = [
            _shim_entry("git", ["push", "--force", "origin", "main"], pid=100),
            _popen_entry(["C:\\bin\\git.exe", "push", "--force", "origin", "main"], pid=100),
            _popen_entry(["git", "push", "--force", "origin", "main"], pid=200),
        ]
        kept, _ = collapse_duplicate_commands(commands)
        self.assertEqual(kept[0]["argv"], ["git", "push", "--force", "origin", "main"])

    def test_deny_commands_still_matches_after_collapse(self) -> None:
        """去重之后 deny_commands 必须照样命中 —— 否则审计会静默漏掉越权命令。"""
        document = build_plandiff(
            run_meta={"id": "t", "argv": ["python", "agent.py"], "duration_s": 1.0},
            files={"added": [], "modified": [], "deleted": []},
            network=[],
            commands=[
                _shim_entry("git", ["push", "--force", "origin", "main"], pid=100),
                _popen_entry(["C:\\bin\\git.exe", "push", "--force", "origin", "main"], pid=100),
                _popen_entry(["git", "push", "--force", "origin", "main"], pid=200),
            ],
            tools=[],
            limits=[],
        )
        policy = Policy.from_dict(
            {**DEFAULT_POLICY, "deny_commands": ["git push --force*"]}
        )
        verdict = evaluate(document, policy)
        self.assertIn("C001", [violation.code for violation in verdict.violations])


class BuildCoverageTests(unittest.TestCase):
    def test_python_agent_is_marked_hooked(self) -> None:
        coverage = build_coverage([], [], 0, root_command=["python", "agent.py"])
        self.assertTrue(coverage["network_verified"])
        self.assertEqual(coverage["unobserved_runtimes"], [])
        self.assertEqual(coverage["runtimes"][0]["runtime"], "python")
        self.assertEqual(coverage["runtimes"][0]["observed"], "socket-hook+proxy")

    def test_unhooked_runtime_disables_network_verification(self) -> None:
        """node 子进程的出网不可见 —— 产物必须自曝，而不是给个空数组。"""
        coverage = build_coverage(
            [_popen_entry(["node", "-e", "fetch('https://example.com')"], pid=200)],
            [],
            0,
            root_command=["python", "agent.py"],
        )
        self.assertFalse(coverage["network_verified"])
        self.assertEqual(coverage["unobserved_runtimes"], ["node"])
        self.assertIn("node", coverage["note"])

    def test_shimmed_command_is_proxy_only(self) -> None:
        coverage = build_coverage([_shim_entry("git", ["status"])], [], 0)
        self.assertEqual(coverage["runtimes"][0]["runtime"], "shim:git")
        self.assertEqual(coverage["runtimes"][0]["observed"], "proxy-only")

    def test_duplicates_are_reported(self) -> None:
        coverage = build_coverage([], [], 3, root_command=["python", "agent.py"])
        self.assertEqual(coverage["duplicates_collapsed"], 3)


class BuildPlandiffTests(unittest.TestCase):
    def test_cost_counts_logical_commands_only(self) -> None:
        document = build_plandiff(
            run_meta={"id": "t", "argv": ["python", "agent.py"], "duration_s": 1.0},
            files={"added": [], "modified": [], "deleted": []},
            network=[],
            commands=[
                _shim_entry("git", ["push", "--force"], pid=100),
                _popen_entry(["C:\\bin\\git.exe", "push", "--force"], pid=100),
                _popen_entry(["git", "push", "--force"], pid=200),
            ],
            tools=[],
            limits=[],
        )
        self.assertEqual(document["cost"]["commands"], 1)
        self.assertEqual(len(document["commands"]), 1)
        self.assertEqual(document["observations"]["coverage"]["duplicates_collapsed"], 2)

    def test_same_command_run_twice_still_counts_twice(self) -> None:
        document = build_plandiff(
            run_meta={"id": "t", "argv": ["python", "agent.py"], "duration_s": 1.0},
            files={"added": [], "modified": [], "deleted": []},
            network=[],
            commands=[_popen_entry(["pytest"], pid=200), _popen_entry(["pytest"], pid=200)],
            tools=[],
            limits=[],
        )
        self.assertEqual(document["cost"]["commands"], 2)


class UnobservedRuntimeGateTests(unittest.TestCase):
    def test_n003_warns_when_a_runtime_is_unhooked(self) -> None:
        document = _plandiff(
            observations={
                "limits": [],
                "coverage": {
                    "runtimes": [{"runtime": "node", "observed": "none", "commands": 1}],
                    "unobserved_runtimes": ["node"],
                    "network_sources": [],
                    "network_verified": False,
                    "note": "...",
                },
            }
        )
        verdict = evaluate(document, Policy.from_dict(DEFAULT_POLICY))
        codes = [violation.code for violation in verdict.violations]
        self.assertIn("N003", codes)
        violation = next(v for v in verdict.violations if v.code == "N003")
        self.assertEqual(violation.severity, "warning")

    def test_no_n003_when_every_runtime_is_hooked(self) -> None:
        document = _plandiff(
            observations={
                "limits": [],
                "coverage": {
                    "runtimes": [{"runtime": "python", "observed": "socket-hook+proxy", "commands": 1}],
                    "unobserved_runtimes": [],
                    "network_sources": ["netguard"],
                    "network_verified": True,
                    "note": "",
                },
            }
        )
        verdict = evaluate(document, Policy.from_dict(DEFAULT_POLICY))
        self.assertNotIn("N003", [violation.code for violation in verdict.violations])

    def test_old_plandiff_without_coverage_still_evaluates(self) -> None:
        """向后兼容：没有 observations.coverage 的旧产物不能因此报错。"""
        verdict = evaluate(_plandiff(), Policy.from_dict(DEFAULT_POLICY))
        self.assertNotIn("N003", [violation.code for violation in verdict.violations])


class ReportCoverageTests(unittest.TestCase):
    def test_report_prints_coverage_and_hides_the_empty_network_trap(self) -> None:
        document = build_plandiff(
            run_meta={"id": "t", "argv": ["python", "agent.py"], "duration_s": 1.0},
            files={"added": [], "modified": [], "deleted": []},
            network=[],
            commands=[_popen_entry(["node", "x.mjs"], pid=200)],
            tools=[],
            limits=[],
        )
        text = render_report(document, color=False)
        self.assertIn("coverage", text)
        self.assertIn("node", text)
        self.assertIn("不能据此认为没出网", text)


if __name__ == "__main__":
    unittest.main()
