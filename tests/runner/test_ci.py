from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from runner import ci
from runner.findings import Finding

VITEST = {
    "testResults": [
        {
            "name": "/home/runner/work/app/app/apps/web-app/src/a.test.tsx",
            "status": "failed",
            "assertionResults": [{"fullName": "A renders", "status": "failed", "failureMessages": ["expected"]}],
        }
    ]
}
LOG = (
    "Web App Quality Checks\tRun tests with coverage thresholds\t2026-10-12T10:00:00.1Z FAIL src/a.test.tsx\n"
    "Web App Quality Checks\tRun ESLint\t2026-10-12T10:00:00.2Z error  no-unused-vars\n"
)


def ci_dir(tmp: str, checks: list[dict], logs: dict[str, str], reports: dict[str, dict]) -> Path:
    root = Path(tmp)
    (root / "logs").mkdir()
    for name, text in logs.items():
        (root / "logs" / name).write_text(text)
    for relative, report in reports.items():
        path = root / "artifacts" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report))
    (root / "checks.json").write_text(json.dumps(checks))
    return root


class Findings(unittest.TestCase):
    def test_test_cases_from_reports_and_other_failed_steps_from_the_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = ci_dir(
                tmp,
                [{"name": "Web App Quality Checks", "run_id": 1, "job_id": 2, "log": "logs/2.log"}],
                {"2.log": LOG},
                {"1/web-app-test-report/vitest.json": VITEST},
            )
            found = ci.findings(root)
        self.assertEqual(
            [f.key for f in found],
            [
                "web-app | test | apps/web-app/src/a.test.tsx | A renders",
                "web-app | Web App Quality Checks | Run ESLint",
            ],
        )
        self.assertEqual(found[1].message, "error  no-unused-vars")

    def test_a_test_step_without_a_report_stays_a_step_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = ci_dir(
                tmp,
                [{"name": "Backend Quality Checks", "log": "logs/3.log"}],
                {"3.log": "Backend\tRun tests with coverage thresholds\tthreshold not met\n"},
                {},
            )
            found = ci.findings(root)
        self.assertEqual([f.key for f in found], ["backend | Backend Quality Checks | Run tests with coverage thresholds"])

    def test_script_checks_and_specs_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = ci_dir(
                tmp,
                [
                    {"name": "Legal Document Check / legal", "log": "logs/4.log"},
                    {"name": "Specs Coverage Check", "log": "logs/5.log"},
                ],
                {"4.log": "Legal\tCheck\tversion not raised\n", "5.log": "Specs\tRun\t    - REQ-A-001-S1\n"},
                {},
            )
            found = ci.findings(root)
        self.assertEqual([f.key for f in found], ["legal-documents", "specs-coverage | REQ-A-001-S1"])


class Local(unittest.TestCase):
    def test_what_the_container_can_recheck(self):
        found = [
            Finding("web-app", "test", "apps/web-app/src/a.test.tsx", "A"),
            Finding("e2e", "test", "apps/e2e/tests/journeys/j.spec.ts", "J"),
            Finding("web-app", "Web App Quality Checks", "", "Run ESLint"),
            Finding("web-app", "Web App Quality Checks", "", "Check diff coverage (80%)"),
            Finding("", "Backend Semgrep Scan", "", "Run semgrep"),
            Finding("", "legal-documents"),
        ]
        self.assertEqual(
            [f.key for f in ci.to_local(found)],
            ["web-app | test | apps/web-app/src/a.test.tsx | A", "web-app | static | Run ESLint", "legal-documents"],
        )


class Preexisting(unittest.TestCase):
    def test_only_what_develop_reports_too(self):
        same = Finding("backend", "test", "apps/backend/src/cron.spec.ts", "runs on weekdays")
        mine = Finding("backend", "test", "apps/backend/src/new.spec.ts", "new")

        class Develop:
            def __init__(self):
                self.calls = []

            def tests(self, app, mode, files=(), *, coverage=()):
                self.calls.append((app, mode, tuple(files)))
                return [same]

            def script_check(self, check):
                return []

            def specs_coverage(self):
                return []

        develop = Develop()
        red = ci.preexisting([same, mine, Finding("", "legal-documents")], develop)  # type: ignore[arg-type]
        self.assertEqual(red, [same])
        self.assertEqual(develop.calls, [("backend", "files", ("apps/backend/src/cron.spec.ts", "apps/backend/src/new.spec.ts"))])

    def test_journeys_are_never_preexisting(self):
        class Develop:
            def tests(self, *args, **kwargs):
                raise AssertionError("journeys are not run on develop")

        self.assertEqual(ci.preexisting([Finding("e2e", "test", "apps/e2e/tests/journeys/j.spec.ts", "J")], Develop()), [])  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
