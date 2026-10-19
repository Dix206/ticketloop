from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner import gate
from runner.agents import AgentResult
from runner.findings import Finding

LINT = Finding("web-app", "eslint", "apps/web-app/src/a.tsx", "", "no-unused-vars")
TYPES = Finding("web-app", "typecheck", "apps/web-app/src/a.tsx", "", "TS2322")
TEST_A = Finding("web-app", "test", "apps/web-app/src/a.test.tsx", "A renders", "expected")
TEST_B = Finding("backend", "test", "apps/backend/src/b.spec.ts", "B works", "expected")
SHORT = Finding("web-app", "diff-coverage", "apps/web-app/src/a.tsx", "", "3/10")


class FakeChecker:
    """Records every check; each kind of call returns the next queued result (default: green)."""

    def __init__(self, **queues: list[list[Finding]]) -> None:
        self.queues = {key: list(value) for key, value in queues.items()}
        self.calls: list[tuple] = []
        self.compare_ref = "base"

    def _next(self, key: str) -> list[Finding]:
        queue = self.queues.get(key) or []
        return queue.pop(0) if queue else []

    def autofix(self, files):
        self.calls.append(("autofix", tuple(files)))

    def static(self, app):
        self.calls.append(("static", app))
        return self._next(f"static:{app}")

    def tests(self, app, mode, files=(), *, coverage=()):
        self.calls.append(("tests", app, mode, tuple(files), tuple(coverage)))
        return self._next(f"tests:{app}:{mode}")

    def diff_coverage(self, app):
        self.calls.append(("diff-coverage", app))
        return self._next(f"coverage:{app}")

    def specs_coverage(self):
        self.calls.append(("specs",))
        return self._next("specs")

    def script_check(self, check):
        self.calls.append(("script", check))
        return self._next(f"script:{check}")

    def take_steps(self):
        return []


class FakeAgents:
    def __init__(self, changes: list[list[str]] | None = None) -> None:
        self.prompts: list[str] = []
        self.changes = list(changes or [])

    def opencode(self, *, agent, prompt, workspace, read_only=False, model=None):
        self.prompts.append(prompt)
        return AgentResult(0, "done")


def loop_with(checker: FakeChecker, agents: FakeAgents, tmp: str, *, change: list[str], rounds: int = 4, scope=None):
    loop = gate.FixLoop(
        checker=checker,  # type: ignore[arg-type]
        agents=agents,  # type: ignore[arg-type]
        workspace=Path(tmp),
        job_dir=Path(tmp),
        scope=scope or gate.Scope(coverage=True, specs=False),
        agent="fixer",
        model="m",
        rounds=rounds,
        context="Ticket #1",
    )
    loop.change = lambda: change  # type: ignore[method-assign]
    return loop


def patched_git(fixer_changes: list[list[str]]):
    """head/commit/diff without git; each fix round 'changes' the next list of files."""
    changes = list(fixer_changes)
    return mock.patch.multiple(
        gate,
        head=mock.Mock(return_value="sha"),
        commit=mock.Mock(return_value=True),
        changed_between=mock.Mock(side_effect=lambda *_: changes.pop(0) if changes else []),
        run=mock.Mock(return_value=mock.Mock(stdout="")),
        log=mock.Mock(),
    )


class Verify(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(gate, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_full_pass_checks_static_related_tests_with_coverage_and_diff_coverage(self):
        change = ["apps/web-app/src/a.tsx", "apps/web-app/src/a.test.tsx", "apps/backend/src/b.ts", "docs/x.md"]
        checker = FakeChecker()
        with tempfile.TemporaryDirectory() as tmp:
            found = loop_with(checker, FakeAgents(), tmp, change=change).verify()
        self.assertEqual(found, [])
        self.assertEqual(
            checker.calls,
            [
                ("static", "backend"),
                ("static", "web-app"),
                ("tests", "backend", "related", ("apps/backend/src/b.ts",), ("apps/backend/src/b.ts",)),
                ("tests", "web-app", "related", ("apps/web-app/src/a.test.tsx", "apps/web-app/src/a.tsx"), ("apps/web-app/src/a.tsx",)),
                ("diff-coverage", "backend"),
                ("diff-coverage", "web-app"),
            ],
        )

    def test_a_config_change_runs_the_whole_suite(self):
        checker = FakeChecker()
        with tempfile.TemporaryDirectory() as tmp:
            loop_with(checker, FakeAgents(), tmp, change=["apps/web-app/vite.config.ts"]).verify()
        self.assertIn(("tests", "web-app", "all", (), ()), checker.calls)

    def test_red_typecheck_skips_that_apps_tests_and_coverage(self):
        checker = FakeChecker(**{"static:web-app": [[TYPES]]})
        with tempfile.TemporaryDirectory() as tmp:
            found = loop_with(checker, FakeAgents(), tmp, change=["apps/web-app/src/a.tsx"]).verify()
        self.assertEqual(found, [TYPES])
        self.assertEqual(checker.calls, [("static", "web-app")])

    def test_red_tests_defer_diff_coverage(self):
        checker = FakeChecker(**{"tests:web-app:related": [[TEST_A]], "tests:web-app:files": [[TEST_A]]})
        with tempfile.TemporaryDirectory() as tmp:
            found = loop_with(checker, FakeAgents(), tmp, change=["apps/web-app/src/a.tsx"]).verify()
        self.assertEqual(found, [TEST_A])
        self.assertNotIn(("diff-coverage", "web-app"), checker.calls)

    def test_specs_and_journeys_where_the_scope_says_so(self):
        checker = FakeChecker()
        scope = gate.Scope(coverage=False, specs=True, e2e_files=("apps/e2e/tests/journeys/j.spec.ts",))
        with tempfile.TemporaryDirectory() as tmp:
            loop_with(checker, FakeAgents(), tmp, change=["apps/e2e/tests/pages/p.ts"], scope=scope).verify()
        self.assertEqual(
            checker.calls,
            [("static", "e2e"), ("tests", "e2e", "files", ("apps/e2e/tests/journeys/j.spec.ts",), ()), ("specs",)],
        )


class Flaky(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(gate, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failed_files_rerun_unchanged_and_passing_ones_are_flaky(self):
        other = Finding("web-app", "test", "apps/web-app/src/c.test.tsx", "C", "boom")
        checker = FakeChecker(**{"tests:web-app:related": [[TEST_A, other]], "tests:web-app:files": [[other]]})
        with tempfile.TemporaryDirectory() as tmp:
            found = loop_with(checker, FakeAgents(), tmp, change=["apps/web-app/src/a.tsx"], scope=gate.Scope(coverage=False)).verify()
        self.assertEqual({(f.file, f.flaky) for f in found}, {(TEST_A.file, True), (other.file, False)})
        self.assertIn(("tests", "web-app", "files", (TEST_A.file, other.file), ()), checker.calls)


class Loop(unittest.TestCase):
    def test_fixer_gets_all_findings_and_the_recheck_is_targeted(self):
        change = ["apps/web-app/src/a.tsx", "apps/web-app/src/a.test.tsx"]
        checker = FakeChecker()
        agents = FakeAgents()
        with tempfile.TemporaryDirectory() as tmp, patched_git([["apps/web-app/src/a.test.tsx"]]):
            loop = loop_with(checker, agents, tmp, change=change)
            loop.coverage_open = {"web-app"}
            result = loop.run([LINT, TEST_A])
        self.assertTrue(result.ok)
        self.assertEqual(len(agents.prompts), 1)
        self.assertIn("web-app | eslint | apps/web-app/src/a.tsx", agents.prompts[0])
        self.assertIn("web-app | test | apps/web-app/src/a.test.tsx | A renders", agents.prompts[0])
        self.assertEqual(
            checker.calls,
            [
                ("autofix", ("apps/web-app/src/a.test.tsx",)),
                ("static", "web-app"),
                ("tests", "web-app", "related", ("apps/web-app/src/a.test.tsx",), ()),
                ("diff-coverage", "web-app"),
            ],
        )
        self.assertEqual([entry["round"] for entry in result.rounds], [1])

    def test_short_coverage_is_remeasured_through_the_files_that_fell_short(self):
        checker = FakeChecker()
        with tempfile.TemporaryDirectory() as tmp, patched_git([["apps/web-app/src/a.test.tsx"]]):
            loop = loop_with(checker, FakeAgents(), tmp, change=["apps/web-app/src/a.tsx", "apps/web-app/src/a.test.tsx"])
            result = loop.run([SHORT])
        self.assertTrue(result.ok)
        self.assertIn(
            ("tests", "web-app", "related", ("apps/web-app/src/a.test.tsx", "apps/web-app/src/a.tsx"), ("apps/web-app/src/a.tsx",)),
            checker.calls,
        )
        self.assertIn(("diff-coverage", "web-app"), checker.calls)

    def test_only_flaky_left_after_the_budget_is_green_with_a_note(self):
        flaky = Finding("web-app", "test", "apps/web-app/src/a.test.tsx", "A renders", flaky=True)
        checker = FakeChecker(**{"tests:web-app:related": [[TEST_A]], "tests:web-app:files": [[]]})
        with tempfile.TemporaryDirectory() as tmp, patched_git([["apps/web-app/src/a.test.tsx"]]):
            result = loop_with(checker, FakeAgents(), tmp, change=[], rounds=1, scope=gate.Scope(coverage=False)).run([flaky])
        self.assertTrue(result.ok)
        self.assertEqual(result.flaky, [TEST_A.key])

    def test_two_rounds_without_progress_stop_the_loop(self):
        checker = FakeChecker(**{"static:web-app": [[LINT], [LINT], [LINT]]})
        agents = FakeAgents()
        with tempfile.TemporaryDirectory() as tmp, patched_git([["apps/web-app/src/a.tsx"]] * 5):
            result = loop_with(checker, agents, tmp, change=["apps/web-app/src/a.tsx"], scope=gate.Scope(coverage=False)).run([LINT])
        self.assertFalse(result.ok)
        self.assertEqual(result.kind, "lint")
        self.assertEqual(len(agents.prompts), 2)
        self.assertIn("two rounds in a row", result.detail)

    def test_spent_round_budget_fails_with_the_kind_of_what_is_left(self):
        checker = FakeChecker(**{"tests:backend:related": [[TEST_B]], "tests:backend:files": [[TEST_B]]})
        agents = FakeAgents()
        with tempfile.TemporaryDirectory() as tmp, patched_git([["apps/backend/src/b.ts"]]):
            result = loop_with(checker, agents, tmp, change=["apps/backend/src/b.ts"], rounds=1, scope=gate.Scope(coverage=False)).run(
                [LINT, TEST_B]
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.kind, "test")
        self.assertEqual(len(agents.prompts), 1)

    def test_a_round_that_changes_nothing_is_not_rechecked(self):
        checker = FakeChecker()
        agents = FakeAgents()
        with tempfile.TemporaryDirectory() as tmp, patched_git([]):
            result = loop_with(checker, agents, tmp, change=[], rounds=2, scope=gate.Scope(coverage=False)).run([LINT])
        self.assertFalse(result.ok)
        self.assertEqual(checker.calls, [])
        self.assertEqual(len(agents.prompts), 2)

    def test_a_large_report_goes_into_a_file(self):
        big = [Finding("web-app", "test", f"apps/web-app/src/{n}.test.tsx", "case", "x" * 2_000) for n in range(40)]
        agents = FakeAgents()
        with tempfile.TemporaryDirectory() as tmp, patched_git([]), mock.patch.object(gate, "scratch_dir", return_value=Path(tmp)):
            loop_with(FakeChecker(), agents, tmp, change=[], rounds=1, scope=gate.Scope(coverage=False)).run(big)
            self.assertTrue((Path(tmp) / "gate-round-1.md").is_file())
            self.assertIn(f"`{Path(tmp) / 'gate-round-1.md'}`", agents.prompts[0])
        self.assertLess(len(agents.prompts[0]), 20_000)

    def test_rate_limit_of_the_fixer_surfaces(self):
        class LimitedAgents(FakeAgents):
            def opencode(self, **kwargs):
                return AgentResult(1, "Error: 429 Too Many Requests")

        with tempfile.TemporaryDirectory() as tmp, patched_git([]):
            with self.assertRaises(gate.RateLimited):
                loop_with(FakeChecker(), LimitedAgents(), tmp, change=[]).run([LINT])


class RunGate(unittest.TestCase):
    def test_standalone_ticket_runs_specs_coverage_task_branch_does_not(self):
        for base, specs in (("develop", True), ("epic/x", False)):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as tmp:
                seen = {}

                def verify(loop):
                    seen["specs"] = loop.scope.specs  # noqa: B023 (called inside this iteration)
                    return []

                with (
                    mock.patch.object(gate, "preflight", return_value=None),
                    mock.patch.object(gate, "merge_base", return_value="base"),
                    mock.patch.object(gate, "commit", return_value=False),
                    mock.patch.object(gate.FixLoop, "change", return_value=[]),
                    mock.patch.object(gate.FixLoop, "verify", verify),
                    mock.patch.object(gate.Checker, "autofix"),
                ):
                    result = gate.run_gate(
                        gate.GateSettings(fixer_model="m"),
                        Path(tmp),
                        base=base,
                        job_dir=Path(tmp),
                        agents=FakeAgents(),
                        context="c",  # type: ignore[arg-type]
                    )
                self.assertTrue(result.ok)
                self.assertEqual(seen["specs"], specs)
                self.assertEqual(result.rounds[0]["round"], 0)

    def test_infra_before_anything_runs(self):
        with mock.patch.object(gate, "preflight", return_value="docker info: down"):
            result = gate.run_gate(
                gate.GateSettings(fixer_model="m"), Path("/tmp"), base="develop", job_dir=Path("/tmp"), agents=FakeAgents(), context="c"
            )  # type: ignore[arg-type]
        self.assertEqual((result.ok, result.kind), (False, "infra"))


if __name__ == "__main__":
    unittest.main()
