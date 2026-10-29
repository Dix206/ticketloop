from __future__ import annotations

import dataclasses
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from runner import checks
from runner import project as P
from tests.runner.conftest import JEST, TEST_PROJECT


class ChangeShape(unittest.TestCase):
    def test_apps_and_files_of_a_change(self):
        files = ["apps/web-app/src/a.ts", "apps/backend/test/b.spec.ts", "docs/x.md", "scripts/q.sh"]
        self.assertEqual(checks.apps_of(files), ["backend", "web-app"])
        self.assertEqual(checks.files_of("web-app", files), ["apps/web-app/src/a.ts"])
        self.assertIsNone(checks.app_of("apps/unknown/x.ts"))

    def test_config_setup_and_lockfile_reach_every_test(self):
        self.assertTrue(checks.is_suite_wide("web-app", ["apps/web-app/vite.config.ts"]))
        self.assertTrue(checks.is_suite_wide("web-app", ["apps/web-app/src/test/setup.ts"]))
        self.assertTrue(checks.is_suite_wide("backend", ["apps/backend/package.json"]))
        self.assertTrue(checks.is_suite_wide("backend", ["apps/backend/test/mocks/payload.mock.ts"]))
        self.assertFalse(checks.is_suite_wide("web-app", ["apps/web-app/src/features/a.tsx", "apps/web-app/README.md"]))

    def test_env_files_reach_every_test_but_their_templates_do_not(self):
        self.assertTrue(checks.is_suite_wide("backend", ["apps/backend/.env"]))
        self.assertTrue(checks.is_suite_wide("backend", ["apps/backend/.env.e2e"]))
        self.assertFalse(checks.is_suite_wide("backend", ["apps/backend/.env.example"]))
        self.assertFalse(checks.is_suite_wide("backend", ["apps/backend/.env.e2e.example", "apps/backend/src/a.ts"]))

    def test_related_and_coverage_files(self):
        files = ["apps/web-app/src/a.tsx", "apps/web-app/src/a.test.tsx", "apps/web-app/src/i18n/de.json", "apps/web-app/README.md"]
        self.assertEqual(
            checks.related_files("web-app", files),
            ["apps/web-app/src/a.test.tsx", "apps/web-app/src/a.tsx", "apps/web-app/src/i18n/de.json"],
        )
        self.assertEqual(checks.coverage_sources("web-app", files), ["apps/web-app/src/a.tsx"])


class Lcov(unittest.TestCase):
    def test_round_trip_keeps_repo_relative_line_hits(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.info"
            source.write_text("TN:\nSF:src/a.ts\nFN:1,f\nDA:1,3\nDA:2,0\nend_of_record\n")
            coverage = checks.read_lcov(source, "web-app")
            self.assertEqual(coverage, {"apps/web-app/src/a.ts": {1: 3, 2: 0}})
            target = Path(tmp) / "out.info"
            checks.write_lcov(coverage, target)
            self.assertEqual(checks.read_lcov(target, "web-app"), coverage)

    def test_shards_add_up_their_line_hits(self):
        merged = checks.merge_lcov([{"a.ts": {1: 1, 2: 0}}, {"a.ts": {2: 3}, "b.ts": {1: 1}}, {}])
        self.assertEqual(merged, {"a.ts": {1: 1, 2: 3}, "b.ts": {1: 1}})


class Shards(unittest.TestCase):
    @staticmethod
    def project(count: int) -> P.Project:
        backend = dataclasses.replace(TEST_PROJECT.app("backend"), tests=dataclasses.replace(JEST, shards=count))
        return dataclasses.replace(TEST_PROJECT, apps=(backend,))

    def test_only_a_complete_jest_run_gets_the_shard_flag(self):
        def command(mode, shard):
            return checks.test_command(
                JEST, mode=mode, files=["a.spec.ts"], report=Path("r.json"), coverage_dir=None, coverage_include=[], shard=shard
            )[0]

        self.assertIn("--shard=2/4", command("all", (2, 4)))
        self.assertFalse([part for part in command("all", None) if part.startswith("--shard")])
        self.assertFalse([part for part in command("files", (2, 4)) if part.startswith("--shard")])

    def test_a_complete_run_is_one_process_per_shard_and_their_results_are_combined(self):
        with tempfile.TemporaryDirectory() as tmp, P.use(self.project(3)):
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            seen = []

            def run_tests(cmd, *, cwd, out_path, env=None):
                shard = next(part for part in cmd if part.startswith("--shard="))
                seen.append(shard)
                index = int(shard.removeprefix("--shard=").split("/")[0])
                directory = out_path.parent
                (directory / f"coverage-backend-{index}").mkdir()
                (directory / f"coverage-backend-{index}" / "lcov.info").write_text(f"SF:src/a.ts\nDA:1,{index}\nend_of_record\n")
                if index == 2:
                    out_path.write_text("Jest: a worker crashed")
                    return 1
                (directory / f"tests-backend-{index}.json").write_text(json.dumps({"testResults": []}))
                return 0

            with mock.patch.object(checker, "_run", side_effect=run_tests):
                found = checker.tests("backend", "all", coverage=["apps/backend/src/a.ts"])
        self.assertEqual(seen, ["--shard=1/3", "--shard=2/3", "--shard=3/3"])
        # A crashed shard is a finding of its own; the others' green reports do not hide it.
        self.assertEqual([(f.app, f.check, f.name) for f in found], [("backend", "test", "(run)")])
        self.assertIn("a worker crashed", found[0].message)
        self.assertEqual(checker.coverage["backend"], {"apps/backend/src/a.ts": {1: 6}})

    def test_related_tests_stay_one_process(self):
        with tempfile.TemporaryDirectory() as tmp, P.use(self.project(3)):
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            (Path(tmp) / "apps/backend/src").mkdir(parents=True)
            (Path(tmp) / "apps/backend/src/a.ts").write_text("")
            commands = []

            def run_tests(cmd, *, cwd, out_path, env=None):
                commands.append(cmd)
                (out_path.parent / "tests-backend.json").write_text(json.dumps({"testResults": []}))
                return 0

            with mock.patch.object(checker, "_run", side_effect=run_tests):
                checker.tests("backend", "related", ["apps/backend/src/a.ts"])
        self.assertEqual(len(commands), 1)
        self.assertFalse([part for part in commands[0] if part.startswith("--shard")])

    def test_a_test_run_reports_its_mode_files_shards_and_why(self):
        with tempfile.TemporaryDirectory() as tmp, P.use(self.project(3)):
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            (Path(tmp) / "apps/backend/src").mkdir(parents=True)
            (Path(tmp) / "apps/backend/src/a.ts").write_text("")

            def run_tests(cmd, *, cwd, out_path, env=None):
                (out_path.parent / "tests-backend.json").write_text(json.dumps({"testResults": []}))
                return 0

            with mock.patch.object(checker, "_run", side_effect=run_tests):
                checker.tests("backend", "related", ["apps/backend/src/a.ts"], why="1 changed code file(s)")
        (step,) = checker.take_steps()
        self.assertEqual(
            (step["check"], step["app"], step["mode"], step["files"], step["shards"], step["why"], step["exit_code"], step["ok"]),
            ("tests", "backend", "related", 1, 1, "1 changed code file(s)", 0, True),
        )
        self.assertIn("jest", step["command"])


class Coverage(unittest.TestCase):
    def test_a_run_replaces_only_the_files_it_measured_completely(self):
        with tempfile.TemporaryDirectory() as tmp:
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            checker.coverage["web-app"] = {"apps/web-app/src/a.ts": {1: 1}, "apps/web-app/src/b.ts": {1: 1}}
            (Path(tmp) / "apps/web-app/src").mkdir(parents=True)
            (Path(tmp) / "apps/web-app/src/a.ts").write_text("")

            def run_tests(cmd, *, cwd, out_path, env=None):
                directory = out_path.parent
                self.assertIn("--coverage.include=src/a.ts", cmd)
                (directory / "coverage-web-app").mkdir()
                # The run also reached b.ts partially; only a.ts was asked for.
                (directory / "coverage-web-app" / "lcov.info").write_text(
                    "SF:src/a.ts\nDA:1,0\nDA:2,0\nend_of_record\nSF:src/b.ts\nDA:1,0\nend_of_record\n"
                )
                (directory / "tests-web-app.json").write_text(json.dumps({"testResults": []}))
                return 0

            with mock.patch.object(checker, "_run", side_effect=run_tests):
                found = checker.tests(
                    "web-app", "related", ["apps/web-app/src/a.ts"], coverage=["apps/web-app/src/a.ts", "apps/web-app/src/gone.ts"]
                )
        self.assertEqual(found, [])
        self.assertEqual(checker.coverage["web-app"], {"apps/web-app/src/a.ts": {1: 0, 2: 0}, "apps/web-app/src/b.ts": {1: 1}})

    def test_red_run_without_a_report_is_one_run_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            (Path(tmp) / "apps/backend/src").mkdir(parents=True)
            (Path(tmp) / "apps/backend/src/a.ts").write_text("")

            def run_tests(cmd, *, cwd, out_path, env=None):
                out_path.write_text("Error: Cannot find module x")
                return 1

            with mock.patch.object(checker, "_run", side_effect=run_tests):
                found = checker.tests("backend", "related", ["apps/backend/src/a.ts"])
        self.assertEqual([(f.app, f.check, f.name) for f in found], [("backend", "test", "(run)")])
        self.assertIn("Cannot find module", found[0].message)

    def test_spent_budget_stops_before_the_next_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() - 1)
            with self.assertRaises(checks.GateTimeout):
                checker.static("web-app")
        self.assertEqual(checker.take_steps(), [])


class Steps(unittest.TestCase):
    def test_every_check_is_timed_on_its_own_with_its_kind_and_app_and_taken_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            with mock.patch.object(checks, "run_streamed", return_value=0):
                checker.static("backend")
                checker.specs_coverage()
        taken = checker.take_steps()
        self.assertEqual(
            [(s["step"], s["check"], s["app"]) for s in taken],
            [
                ("static-backend-eslint", "eslint", "backend"),
                ("static-backend-typecheck", "typecheck", "backend"),
                ("static-backend-knip", "knip", "backend"),
                ("static-backend-depcruise", "depcruise", "backend"),
                ("specs-coverage", "specs-coverage", ""),
            ],
        )
        self.assertTrue(all(isinstance(s["sec"], int) for s in taken))
        self.assertTrue(taken[0]["command"])
        self.assertEqual((taken[0]["exit_code"], taken[0]["ok"]), (0, True))
        self.assertEqual((taken[-1]["command"], taken[-1]["ok"]), ("scripts/quality/specs_coverage_check.sh --json", True))
        self.assertEqual(checker.take_steps(), [])

    def test_a_red_check_is_recorded_as_red_with_its_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            with mock.patch.object(checks, "run_streamed", return_value=2):
                checker.static("backend")
        taken = checker.take_steps()
        self.assertEqual({(s["exit_code"], s["ok"]) for s in taken}, {(2, False)})


if __name__ == "__main__":
    unittest.main()
