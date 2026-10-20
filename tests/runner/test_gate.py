from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from runner import gate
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


def checks_with(checker: FakeChecker, *, change: list[str], scope=None) -> gate.Checks:
    checks = gate.Checks(checker=checker, workspace=Path("/w"), scope=scope or gate.Scope(coverage=True, specs=False))  # type: ignore[arg-type]
    checks.change = lambda: change  # type: ignore[method-assign]
    return checks


class Verify(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(gate, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_full_pass_checks_static_related_tests_with_coverage_and_diff_coverage(self):
        change = ["apps/web-app/src/a.tsx", "apps/web-app/src/a.test.tsx", "apps/backend/src/b.ts", "docs/x.md"]
        checker = FakeChecker()
        found = checks_with(checker, change=change).verify()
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
        checks_with(checker, change=["apps/web-app/vite.config.ts"]).verify()
        self.assertIn(("tests", "web-app", "all", (), ()), checker.calls)

    def test_red_typecheck_skips_that_apps_tests_and_coverage(self):
        checker = FakeChecker(**{"static:web-app": [[TYPES]]})
        found = checks_with(checker, change=["apps/web-app/src/a.tsx"]).verify()
        self.assertEqual(found, [TYPES])
        self.assertEqual(checker.calls, [("static", "web-app")])

    def test_red_tests_defer_diff_coverage(self):
        checker = FakeChecker(**{"tests:web-app:related": [[TEST_A]], "tests:web-app:files": [[TEST_A]]})
        found = checks_with(checker, change=["apps/web-app/src/a.tsx"]).verify()
        self.assertEqual(found, [TEST_A])
        self.assertNotIn(("diff-coverage", "web-app"), checker.calls)

    def test_specs_and_journeys_where_the_scope_says_so(self):
        checker = FakeChecker()
        scope = gate.Scope(coverage=False, specs=True, e2e_files=("apps/e2e/tests/journeys/j.spec.ts",))
        checks_with(checker, change=["apps/e2e/tests/pages/p.ts"], scope=scope).verify()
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
        found = checks_with(checker, change=["apps/web-app/src/a.tsx"], scope=gate.Scope(coverage=False)).verify()
        self.assertEqual({(f.file, f.flaky) for f in found}, {(TEST_A.file, True), (other.file, False)})
        self.assertIn(("tests", "web-app", "files", (TEST_A.file, other.file), ()), checker.calls)


class Verdict(unittest.TestCase):
    def test_only_flaky_left_is_green_with_a_note(self):
        flaky = Finding("web-app", "test", "apps/web-app/src/a.test.tsx", "A renders", flaky=True)
        with mock.patch.object(gate, "log"):
            self.assertEqual(gate.verdict([flaky], stalled=False, rounds=4), {"ok": True, "kind": "", "detail": "", "flaky": [flaky.key]})

    def test_red_names_the_kind_of_the_first_hard_finding_and_why_it_stopped(self):
        stalled = gate.verdict([TEST_B, LINT], stalled=True, rounds=4)
        self.assertEqual((stalled["ok"], stalled["kind"]), (False, "test"))
        self.assertIn("two rounds in a row", stalled["detail"])
        self.assertIn("4 fix round(s) spent", gate.verdict([LINT], stalled=False, rounds=4)["detail"])

    def test_a_timeout_reports_the_last_complete_pass(self):
        self.assertEqual(gate.timeout_verdict([])["detail"], "Wall-clock budget of the gate spent.")
        self.assertIn("eslint", gate.timeout_verdict([LINT])["detail"])


class ScopeFor(unittest.TestCase):
    def test_task_branches_skip_specs_coverage_standalone_tickets_run_it(self):
        self.assertTrue(gate.scope_for("develop").specs)
        self.assertFalse(gate.scope_for("epic/x").specs)
        self.assertEqual(gate.Scope.from_dict(gate.scope_for("develop", ("j.spec.ts",)).to_dict()).e2e_files, ("j.spec.ts",))


if __name__ == "__main__":
    unittest.main()
