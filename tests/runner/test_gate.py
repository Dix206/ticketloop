from __future__ import annotations

import dataclasses
import threading
import unittest
from pathlib import Path
from unittest import mock

from runner import gate
from runner import project as P
from runner.checks import GateTimeout
from runner.findings import Finding
from tests.runner.conftest import TEST_PROJECT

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
        self.reasons: list[str] = []
        self.compare_ref = "base"

    def _next(self, key: str) -> list[Finding]:
        queue = self.queues.get(key) or []
        return queue.pop(0) if queue else []

    def autofix(self, files):
        self.calls.append(("autofix", tuple(files)))

    def static(self, app, files=None):
        self.calls.append(("static", app))
        return self._next(f"static:{app}")

    def tests(self, app, mode, files=(), *, coverage=(), why=""):
        self.calls.append(("tests", app, mode, tuple(files), tuple(coverage)))
        self.reasons.append(why)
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


class SpentChecker(FakeChecker):
    """The budget runs out in the tests of `app` (the checks before it ran)."""

    def __init__(self, app: str, **queues: list[list[Finding]]) -> None:
        super().__init__(**queues)
        self.app = app

    def tests(self, app, mode, files=(), *, coverage=(), why=""):
        if app == self.app:
            raise GateTimeout()
        return super().tests(app, mode, files, coverage=coverage, why=why)


def checks_with(checker: FakeChecker, *, change: list[str], scope=None, tests_change: list[str] | None = None) -> gate.Checks:
    checks = gate.Checks(checker=checker, workspace=Path("/w"), scope=scope or gate.Scope(coverage=True, specs=False))  # type: ignore[arg-type]
    checks.change = lambda: change  # type: ignore[method-assign]
    if tests_change is not None:
        checks.test_change = lambda: tests_change  # type: ignore[method-assign]
    return checks


def with_suite_wide(app: str, **fields) -> P.Project:
    """The test project with `fields` set on `app`."""
    return dataclasses.replace(
        TEST_PROJECT, apps=tuple(dataclasses.replace(a, **fields) if a.name == app else a for a in TEST_PROJECT.apps)
    )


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
            sorted(checker.calls),
            sorted(
                [
                    ("static", "backend"),
                    ("static", "web-app"),
                    ("tests", "backend", "related", ("apps/backend/src/b.ts",), ("apps/backend/src/b.ts",)),
                    ("tests", "web-app", "related", ("apps/web-app/src/a.test.tsx", "apps/web-app/src/a.tsx"), ("apps/web-app/src/a.tsx",)),
                    ("diff-coverage", "backend"),
                    ("diff-coverage", "web-app"),
                ]
            ),
        )
        # The apps of one phase run side by side; every static check ends before the first test run.
        kinds = [call[0] for call in checker.calls]
        self.assertLess(
            max(index for index, kind in enumerate(kinds) if kind == "static"),
            min(index for index, kind in enumerate(kinds) if kind == "tests"),
        )

    def test_every_test_run_says_why_it_was_chosen(self):
        checker = FakeChecker()
        checks_with(checker, change=["apps/web-app/src/a.tsx", "apps/backend/src/b.ts"]).verify()
        self.assertEqual(checker.reasons, ["1 changed code file(s) and the tests that reach them"] * 2)
        checker = FakeChecker()
        checks_with(checker, change=["apps/web-app/vite.config.ts", "apps/web-app/src/a.tsx"]).verify()
        self.assertEqual(
            checker.reasons, ["related tests only: apps/web-app/vite.config.ts can reach every test, the rest is CI's on the PR"]
        )
        checker = FakeChecker()
        with P.use(with_suite_wide("web-app", suite_wide_tests="all")):
            checks_with(checker, change=["apps/web-app/vite.config.ts", "apps/web-app/package.json"]).verify()
        self.assertEqual(checker.reasons, ["the whole suite: apps/web-app/package.json, apps/web-app/vite.config.ts can reach every test"])

    def test_a_config_change_leaves_the_complete_suite_to_ci(self):
        checker = FakeChecker()
        checks = checks_with(checker, change=["apps/web-app/vite.config.ts"])
        self.assertEqual(checks.verify(), [])
        self.assertEqual(checker.calls, [("static", "web-app")])
        self.assertEqual(checks.deferred, {"web-app"})

    def test_a_suite_wide_change_still_runs_the_tests_reachable_from_the_rest_of_it(self):
        checker = FakeChecker()
        checks = checks_with(checker, change=["apps/web-app/vite.config.ts", "apps/web-app/src/a.tsx"])
        checks.verify()
        self.assertIn(("tests", "web-app", "related", ("apps/web-app/src/a.tsx",), ("apps/web-app/src/a.tsx",)), checker.calls)
        self.assertFalse([call for call in checker.calls if call[:3] == ("tests", "web-app", "all")])
        self.assertEqual(checks.deferred, {"web-app"})

    def test_an_app_can_ask_for_the_complete_suite_or_name_smoke_tests(self):
        checker = FakeChecker()
        with P.use(with_suite_wide("web-app", suite_wide_tests="all")):
            checks = checks_with(checker, change=["apps/web-app/vite.config.ts"])
            checks.verify()
        self.assertIn(("tests", "web-app", "all", (), ()), checker.calls)
        self.assertEqual(checks.deferred, set())
        checker = FakeChecker()
        with P.use(with_suite_wide("web-app", suite_wide_smoke=("src/smoke.test.tsx",))):
            checks_with(checker, change=["apps/web-app/vite.config.ts"]).verify()
        self.assertIn(("tests", "web-app", "related", ("src/smoke.test.tsx",), ()), checker.calls)

    def test_a_refactoring_runs_the_tests_of_what_it_changed_but_checks_the_whole_change_statically(self):
        checker = FakeChecker()
        scope = gate.Scope(coverage=False, tests_since="abc")
        change = ["apps/backend/src/a.ts", "apps/web-app/src/b.tsx"]
        checks_with(checker, change=change, scope=scope, tests_change=["apps/web-app/src/b.tsx"]).verify()
        self.assertEqual(
            sorted(checker.calls),
            sorted([("static", "backend"), ("static", "web-app"), ("tests", "web-app", "related", ("apps/web-app/src/b.tsx",), ())]),
        )

    def test_a_budget_spent_in_the_tests_ends_the_pass_green_with_the_rest_left_to_ci(self):
        checker = SpentChecker("web-app")
        checks = checks_with(checker, change=["apps/backend/src/b.ts", "apps/web-app/src/a.tsx"])
        self.assertEqual(checks.verify(), [])
        self.assertEqual(checks.unverified, ["web-app tests", "backend diff coverage", "web-app diff coverage"])

    def test_a_budget_spent_after_red_static_checks_stays_a_timeout(self):
        checker = SpentChecker("web-app", **{"static:web-app": [[LINT]]})
        with self.assertRaises(GateTimeout):
            checks_with(checker, change=["apps/web-app/src/a.tsx"]).verify()

    def test_a_budget_spent_after_red_tests_stays_a_timeout(self):
        checker = SpentChecker("web-app", **{"tests:backend:related": [[TEST_B]], "tests:backend:files": [[TEST_B]]})
        with self.assertRaises(GateTimeout):
            checks_with(checker, change=["apps/backend/src/b.ts", "apps/web-app/src/a.tsx"]).verify()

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


class Parallel(unittest.TestCase):
    """The apps of one phase run at the same time; each blocks on a barrier the other must reach."""

    CHANGE = ["apps/backend/src/b.ts", "apps/web-app/src/a.tsx", "apps/web-app/src/a.test.tsx"]

    def setUp(self):
        patcher = mock.patch.object(gate, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_static_checks_of_both_apps_are_in_flight_at_the_same_time(self):
        barrier = threading.Barrier(2, timeout=10)

        class Blocking(FakeChecker):
            def static(self, app, files=None):
                barrier.wait()
                return super().static(app, files)

        checker = Blocking()
        checks_with(checker, change=self.CHANGE).verify()
        self.assertIn(("static", "backend"), checker.calls)
        self.assertIn(("static", "web-app"), checker.calls)

    def test_the_test_runs_of_both_apps_are_in_flight_at_the_same_time(self):
        barrier = threading.Barrier(2, timeout=10)

        class Blocking(FakeChecker):
            def tests(self, app, mode, files=(), *, coverage=(), why=""):
                barrier.wait()
                return super().tests(app, mode, files, coverage=coverage, why=why)

        checker = Blocking()
        checks_with(checker, change=self.CHANGE).verify()
        self.assertIn(("tests", "backend", "related", ("apps/backend/src/b.ts",), ("apps/backend/src/b.ts",)), checker.calls)
        self.assertIn(
            ("tests", "web-app", "related", ("apps/web-app/src/a.test.tsx", "apps/web-app/src/a.tsx"), ("apps/web-app/src/a.tsx",)),
            checker.calls,
        )


class Recheck(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(gate, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    # A CI test finding without a file (a crashed run) used to re-run the complete suite of the app.
    CRASHED = Finding("web-app", "test", "", "(run)", "the worker crashed")

    def test_a_crashed_run_re_checks_the_change_not_the_complete_suite(self):
        checks = checks_with(FakeChecker(), change=["apps/web-app/src/a.tsx"], scope=gate.Scope(coverage=False))
        plan = checks.recheck_plan([self.CRASHED], ["apps/web-app/src/a.tsx"])
        self.assertEqual(plan.tests["web-app"], ("related", ["apps/web-app/src/a.tsx"], []))
        self.assertEqual(plan.reasons["web-app"], "the last run crashed")
        self.assertEqual(checks.deferred, {"web-app"})

    def test_an_app_asking_for_the_complete_suite_gets_it_after_a_crash(self):
        with P.use(with_suite_wide("web-app", suite_wide_tests="all")):
            checks = checks_with(FakeChecker(), change=["apps/web-app/src/a.tsx"], scope=gate.Scope(coverage=False))
            plan = checks.recheck_plan([self.CRASHED], ["apps/web-app/src/a.tsx"])
        self.assertEqual(plan.tests["web-app"], ("all", [], []))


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

    def test_maintenance_tickets_skip_specs_coverage(self):
        self.assertFalse(gate.scope_for("develop", ticket_type="security").specs)
        self.assertTrue(gate.scope_for("develop", ticket_type="fix").specs)

    def test_the_commit_a_refactoring_started_from_survives_the_round_trip_to_the_runner(self):
        scope = dataclasses.replace(gate.scope_for("develop"), coverage=False, tests_since="abc123")
        self.assertEqual(gate.Scope.from_dict(scope.to_dict()), scope)


if __name__ == "__main__":
    unittest.main()
