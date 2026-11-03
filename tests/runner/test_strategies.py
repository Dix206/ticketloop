"""What the project's configuration switches in the runner."""

from __future__ import annotations

import dataclasses
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from runner import checks, ci, gate
from runner import findings as F
from runner import project as P
from tests.runner.conftest import TEST_PROJECT


class TestCommands(unittest.TestCase):
    def build(self, tests: P.Tests, mode: str, *, coverage: bool = False):
        return checks.test_command(
            tests,
            mode=mode,
            files=["src/a.ts"],
            report=Path("/out/tests.json"),
            coverage_dir=Path("/out/cov") if coverage else None,
            coverage_include=["src/a.ts"] if coverage else [],
        )

    def test_jest_related_with_coverage(self):
        cmd, env = self.build(
            P.Tests(runner="jest", command="node ./node_modules/jest/bin/jest.js", env={"NODE_OPTIONS": "x"}), "related", coverage=True
        )
        self.assertEqual(cmd[:2], ["node", "./node_modules/jest/bin/jest.js"])
        self.assertIn("--json", cmd)
        self.assertIn("--outputFile=/out/tests.json", cmd)
        self.assertIn("--collectCoverageFrom=src/a.ts", cmd)
        self.assertEqual(cmd[-2:], ["--findRelatedTests", "src/a.ts"])
        self.assertEqual(env, {"NODE_OPTIONS": "x"})

    def test_vitest_files_without_coverage(self):
        with mock.patch.object(checks, "available_cpus", return_value=3):
            cmd, env = self.build(P.Tests(runner="vitest", command="./node_modules/.bin/vitest", args=("--config", "v.mts")), "files")
        self.assertEqual(cmd[:3], ["./node_modules/.bin/vitest", "run", "--passWithNoTests"])
        self.assertIn("--config", cmd)
        self.assertIn("--maxWorkers=2", cmd)
        self.assertIn("--coverage.enabled=false", cmd)
        self.assertEqual(cmd[-1], "src/a.ts")
        self.assertEqual(env, {})

    def test_vitest_coverage_turns_global_thresholds_off(self):
        cmd, env = self.build(P.Tests(runner="vitest", command="vitest"), "related", coverage=True)
        self.assertIn("--coverage.include=src/a.ts", cmd)
        self.assertEqual(env, {"COVERAGE_THRESHOLDS": "off"})

    def test_playwright_reports_through_its_environment(self):
        cmd, env = self.build(P.Tests(runner="playwright", command="pnpm exec playwright test"), "files")
        self.assertEqual(cmd, ["pnpm", "exec", "playwright", "test", "--reporter=list,json", "src/a.ts"])
        self.assertEqual(env["PLAYWRIGHT_JSON_OUTPUT_FILE"], "/out/tests.json")


class StaticChecks(unittest.TestCase):
    def test_every_configured_check_runs_and_lands_in_one_manifest(self):
        ran = []

        def run(cmd, *, cwd, out_path, env=None):
            ran.append((cmd[-1], str(cwd)))
            return 1 if "knip" in cmd[-1] else 0

        with tempfile.TemporaryDirectory() as tmp:
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="b", deadline=time.monotonic() + 600)
            with mock.patch.object(checker, "_run", side_effect=run):
                found = checker.static("backend")
            manifest = json.loads(next((Path(tmp) / "out").glob("*/static-backend.json")).read_text())
        self.assertEqual([c["check"] for c in manifest["checks"]], ["eslint", "typecheck", "knip", "depcruise"])
        self.assertIn("--format json --output-file", ran[0][0])
        self.assertTrue(ran[1][0].endswith("--pretty false"))
        self.assertTrue(ran[0][1].endswith("apps/backend"))
        self.assertEqual([(f.app, f.check) for f in found], [("backend", "knip")])

    def test_autofix_regenerates_what_the_project_names_after_lint(self):
        ran = []
        spec = dataclasses.replace(TEST_PROJECT.app("backend"), autofix_extra=("pnpm run openapi:export",))
        project = dataclasses.replace(TEST_PROJECT, apps=(spec,))
        with tempfile.TemporaryDirectory() as tmp, P.use(project):
            (Path(tmp) / "apps/backend/src").mkdir(parents=True)
            (Path(tmp) / "apps/backend/src/a.ts").write_text("")
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="b", deadline=time.monotonic() + 600)
            with mock.patch.object(checker, "_run", side_effect=lambda cmd, **k: ran.append(cmd) or 0):
                checker.autofix(["apps/backend/src/a.ts", "apps/backend/README.md"])
        self.assertEqual(ran[0][:4], ["pnpm", "exec", "prettier", "--write"])
        self.assertEqual(ran[1][:4], ["pnpm", "exec", "eslint", "--fix"])
        self.assertEqual(ran[2], ["bash", "-c", "pnpm run openapi:export"])

    def test_project_scripts_run_from_the_trusted_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            trusted = Path(tmp) / "trusted"
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="b", deadline=time.monotonic() + 600, trusted_dir=trusted)
            with mock.patch.object(checker, "_run", return_value=0) as run:
                checker.script_check("legal-documents")
        self.assertEqual(run.call_args.args[0], ["bash", str(trusted / "scripts/quality/legal-documents-check.sh")])


class LintWarnings(unittest.TestCase):
    REPORT = [
        {"filePath": "/w/apps/web-app/src/a.ts", "messages": [{"severity": 1, "message": "w", "line": 1, "column": 1}]},
        {"filePath": "/w/apps/web-app/src/b.ts", "messages": [{"severity": 2, "message": "e", "line": 2, "column": 1}]},
    ]

    def test_warnings_count_where_the_project_says_so(self):
        self.assertEqual(len(F.from_eslint_report("web-app", self.REPORT, warnings_fail=True)), 2)

    def test_otherwise_only_files_with_errors_are_findings(self):
        found = F.from_eslint_report("web-app", self.REPORT, warnings_fail=False)
        self.assertEqual([f.file for f in found], ["apps/web-app/src/b.ts"])

    def test_a_project_static_check_counts_as_lint(self):
        project = dataclasses.replace(TEST_PROJECT, apps=(P.App(name="api", dir="api", static=(("ruff", "ruff check ."),)),))
        with P.use(project):
            self.assertEqual(F.Finding("api", "ruff").kind, "lint")


class CiMapping(unittest.TestCase):
    def test_check_names_map_to_apps_as_configured(self):
        self.assertEqual(ci.app_of_check("Web App Quality Checks / Tests"), "web-app")
        self.assertEqual(ci.app_of_check("Keycloak Theme"), "keycloak")
        self.assertEqual(ci.app_of_check("Semgrep"), "")

    def test_ci_only_steps_are_left_to_the_next_ci_run(self):
        found = [
            F.Finding("backend", "Backend Quality Checks", "", "Run Semgrep", "x"),
            F.Finding("backend", "Backend Quality Checks", "", "Check diff coverage", "x"),
            F.Finding("backend", "Backend Quality Checks", "", "Run ESLint", "x"),
        ]
        local = ci.to_local(found)
        self.assertEqual([(f.check, f.name) for f in local], [("static", "Run ESLint")])


class GateScope(unittest.TestCase):
    def test_scope_follows_the_gate_checks(self):
        self.assertEqual(gate.scope_for("develop"), gate.Scope(coverage=True, specs=True))
        self.assertEqual(gate.scope_for("epic/x"), gate.Scope(coverage=True, specs=False))
        with P.use(dataclasses.replace(TEST_PROJECT, gate_checks=("static", "related-tests"))):
            self.assertEqual(gate.scope_for("develop"), gate.Scope(coverage=False, specs=False))

    def test_the_test_db_comes_from_the_project(self):
        calls = []
        with mock.patch.object(gate, "run", side_effect=lambda cmd, **k: calls.append(cmd) or mock.Mock(returncode=0)):
            with P.use(dataclasses.replace(TEST_PROJECT, services_compose="docker-compose.local.yml", services_up=("db_test",))):
                self.assertIsNone(gate.preflight(Path("/w")))
        self.assertEqual(calls[-1], ["docker", "compose", "-f", "/w/docker-compose.local.yml", "up", "-d", "--wait", "db_test"])


class FromContext(unittest.TestCase):
    def test_the_supervisors_project_view_round_trips(self):
        from ticketloop import project as spec_module

        examples = Path(__file__).resolve().parents[2] / "examples"
        spec = spec_module.load(examples / "spec-driven/.ticketloop/project.yaml")
        project = P.from_context(json.loads(json.dumps(spec.runner_view())))
        self.assertEqual(project.app_names, spec.app_names)
        self.assertEqual(project.app("auth-theme").dir, "apps/auth/theme")
        self.assertEqual(project.app_of("apps/auth/theme/src/x.ts"), "auth-theme")
        self.assertEqual(project.test_apps, ("backend", "web-app", "cms", "auth-theme"))
        self.assertEqual(project.coverage_apps, ("backend", "web-app"))
        self.assertEqual(project.script("legal-documents"), "scripts/quality/legal-documents-check.sh")
        self.assertEqual(project.skill("review", "journey"), ".agents/skills/journey-review")


if __name__ == "__main__":
    unittest.main()
