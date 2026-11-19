from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from runner import findings as F
from runner.findings import Finding


class Paths(unittest.TestCase):
    def test_reports_from_any_machine_end_up_repo_relative(self):
        self.assertEqual(F.repo_path("/work/apps/web-app/src/a.test.tsx", "web-app"), "apps/web-app/src/a.test.tsx")
        self.assertEqual(F.repo_path("/home/runner/work/app/app/apps/backend/src/x.spec.ts", "backend"), "apps/backend/src/x.spec.ts")
        self.assertEqual(F.repo_path("src/a.ts", "web-app"), "apps/web-app/src/a.ts")
        self.assertEqual(F.repo_path("./src/a.ts", "web-app"), "apps/web-app/src/a.ts")
        self.assertEqual(F.repo_path("apps/web-app/src/a.ts", "web-app"), "apps/web-app/src/a.ts")

    def test_a_similar_directory_name_is_not_the_app(self):
        self.assertEqual(F.repo_path("/x/myapps/web-app/a.ts", "web-app"), "/x/myapps/web-app/a.ts")


class Parsers(unittest.TestCase):
    def test_jest_and_vitest_report_one_finding_per_failing_case(self):
        report = {
            "testResults": [
                {
                    "name": "/work/apps/web-app/src/a.test.tsx",
                    "status": "failed",
                    "assertionResults": [
                        {"fullName": "A shows x", "status": "failed", "failureMessages": ["\x1b[31mexpected 1\x1b[0m"]},
                        {"fullName": "A shows y", "status": "passed", "failureMessages": []},
                    ],
                },
                {"name": "/work/apps/web-app/src/b.test.tsx", "status": "failed", "message": "SyntaxError", "assertionResults": []},
                {"name": "/work/apps/web-app/src/c.test.tsx", "status": "passed", "assertionResults": []},
            ]
        }
        found = F.from_test_report("web-app", report)
        self.assertEqual(
            [(f.file, f.name) for f in found],
            [("apps/web-app/src/a.test.tsx", "A shows x"), ("apps/web-app/src/b.test.tsx", "(file)")],
        )
        self.assertEqual(found[0].message, "expected 1")

    def test_playwright_reports_tests_that_failed_every_retry(self):
        report = {
            "config": {"rootDir": "/work/apps/e2e/tests/journeys"},
            "suites": [
                {
                    "title": "dashboard.spec.ts",
                    "file": "dashboard.spec.ts",
                    "specs": [],
                    "suites": [
                        {
                            "title": "Dashboard",
                            "specs": [
                                {
                                    "title": "shows the class",
                                    "file": "dashboard.spec.ts",
                                    "tests": [
                                        {
                                            "status": "unexpected",
                                            "projectName": "chromium",
                                            "results": [{"status": "failed", "error": {"message": "locator timeout"}}],
                                        }
                                    ],
                                },
                                {"title": "retried green", "file": "dashboard.spec.ts", "tests": [{"status": "flaky", "results": []}]},
                            ],
                        }
                    ],
                }
            ],
            "errors": [],
        }
        found = F.from_playwright_report(report)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].file, "apps/e2e/tests/journeys/dashboard.spec.ts")
        self.assertEqual(found[0].name, "Dashboard › shows the class [chromium]")
        self.assertIn("locator timeout", found[0].message)

    def test_eslint_warnings_count_too(self):
        report = [
            {
                "filePath": "/work/apps/e2e/tests/a.spec.ts",
                "messages": [{"line": 3, "column": 1, "severity": 1, "message": "no", "ruleId": "r"}],
            },
            {"filePath": "/work/apps/e2e/tests/b.spec.ts", "messages": []},
        ]
        found = F.from_eslint_report("e2e", report)
        self.assertEqual([(f.check, f.file) for f in found], [("eslint", "apps/e2e/tests/a.spec.ts")])
        self.assertIn("3:1 warning no (r)", found[0].message)

    def test_tsc_errors_are_grouped_per_file(self):
        text = (
            "src/a.ts(1,2): error TS2322: Type 'x' is not assignable.\n"
            "  Details on the next line.\n"
            "src/a.ts(5,1): error TS2304: Cannot find name 'y'.\n"
            "src/b.tsx(9,9): error TS7006: Parameter implicitly any.\n"
        )
        found = F.from_tsc_output("web-app", text)
        self.assertEqual([f.file for f in found], ["apps/web-app/src/a.ts", "apps/web-app/src/b.tsx"])
        self.assertIn("Details on the next line.", found[0].message)
        self.assertIn("5:1 TS2304", found[0].message)

    def test_unparsable_static_failures_keep_the_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "knip.log"
            log.write_text("Unused export foo")
            manifest = {
                "app": "backend",
                "checks": [
                    {"check": "eslint", "ok": True, "log": "", "report": None},
                    {"check": "knip", "ok": False, "exit_code": 1, "log": str(log), "report": None},
                ],
            }
            found = F.from_static_manifest(manifest)
        self.assertEqual([(f.app, f.check, f.message) for f in found], [("backend", "knip", "Unused export foo")])

    def test_diff_coverage_names_the_files_below_the_threshold(self):
        report = {
            "app": "backend",
            "ok": False,
            "threshold": 90,
            "covered": 18,
            "coverable": 25,
            "files": [
                {"file": "apps/backend/src/a.ts", "covered": 15, "coverable": 15, "percent": 100.0},
                {"file": "apps/backend/src/b.ts", "covered": 3, "coverable": 10, "percent": 30.0},
            ],
        }
        found = F.from_diff_coverage(report)
        self.assertEqual([f.file for f in found], ["apps/backend/src/b.ts"])
        self.assertEqual(F.from_diff_coverage({**report, "ok": True}), [])

    def test_specs_coverage_reports_each_uncovered_scenario(self):
        found = F.from_specs_coverage({"uncovered": ["REQ-A-001-S1", "REQ-A-001-S2"]})
        self.assertEqual([f.key for f in found], ["specs-coverage | REQ-A-001-S1", "specs-coverage | REQ-A-001-S2"])


class Identity(unittest.TestCase):
    def test_digest_ignores_order_messages_and_flakiness(self):
        a = Finding("web-app", "test", "f.ts", "x", "one")
        b = Finding("backend", "eslint", "g.ts", "", "two")
        self.assertEqual(
            F.digest([a, b]),
            F.digest([Finding("backend", "eslint", "g.ts", "", "other"), Finding("web-app", "test", "f.ts", "x", flaky=True)]),
        )
        self.assertNotEqual(F.digest([a]), F.digest([a, b]))

    def test_kind_names_the_gate_failure(self):
        self.assertEqual(Finding("web-app", "typecheck").kind, "lint")
        self.assertEqual(Finding("web-app", "test").kind, "test")
        self.assertEqual(Finding("web-app", "diff-coverage").kind, "coverage")
        self.assertEqual(Finding("", "Specs Coverage Check").kind, "ci")


class Report(unittest.TestCase):
    def test_groups_and_cuts_at_a_group_boundary(self):
        found = [Finding("web-app", "test", f"apps/web-app/src/{n}.test.ts", "case", "x" * 500) for n in range(20)]
        report = F.render_report(found, title="T", limit=3_000)
        self.assertIn("## test · web-app · `apps/web-app/src/0.test.ts`", report)
        self.assertIn("more finding(s) left out", report)
        self.assertLess(len(report), 3_500)

    def test_summary_marks_flaky(self):
        self.assertEqual(F.summary([Finding("web-app", "test", "a", "b", flaky=True)]), "- `web-app | test | a | b` (flaky)")


class RerunReport(unittest.TestCase):
    def test_the_report_gives_the_fixer_the_command_that_reproduces_a_finding(self):
        finding = Finding(
            "web-app", "test", "apps/web-app/src/a.test.tsx", "case", "boom", rerun="cd apps/web-app && vitest run src/a.test.tsx"
        )
        report = F.render_report([finding], title="Findings")
        self.assertIn("`re-run`: `cd apps/web-app && vitest run src/a.test.tsx`", report)
        self.assertIn("```text\nboom\n```", report)
        self.assertNotIn("`re-run`:", F.render_report([Finding("web-app", "test", "a", "b")], title="Findings"))


if __name__ == "__main__":
    unittest.main()
