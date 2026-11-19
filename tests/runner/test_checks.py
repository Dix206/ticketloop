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
from tests.runner.conftest import JEST, TEST_PROJECT, VITEST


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
    """A jest run is always split into sequential processes, in every mode."""

    @staticmethod
    def project(**tests) -> P.Project:
        backend = dataclasses.replace(TEST_PROJECT.app("backend"), tests=dataclasses.replace(JEST, **tests))
        return dataclasses.replace(TEST_PROJECT, apps=(backend,))

    @staticmethod
    def workspace(tmp: str, count: int) -> list[str]:
        """`count` test files in the backend; their absolute paths, as jest lists them."""
        source = Path(tmp) / "apps/backend/src"
        source.mkdir(parents=True)
        (source / "a.ts").write_text("")
        paths = []
        for number in range(count):
            spec = source / f"s{number:02d}.spec.ts"
            spec.write_text("")
            paths.append(str(spec))
        return paths

    @staticmethod
    def fake_run(listed: list[str], commands: list[list[str]], *, list_code: int = 0, crash: int | None = None):
        """A `_run` that answers `--listTests` with `listed` and writes the reports of the test processes."""

        def run(cmd, *, cwd, out_path, env=None):
            commands.append(list(cmd))
            if "--listTests" in cmd:
                out_path.write_text("\n".join(["warning: haste map is slow", *listed]) + "\n")
                return list_code
            index = len([c for c in commands if "--listTests" not in c])
            if crash == index:
                out_path.write_text("Jest: a worker crashed")
                return 1
            for part in cmd:
                if part.startswith("--outputFile="):
                    Path(part.removeprefix("--outputFile=")).write_text(json.dumps({"testResults": []}))
                if part.startswith("--coverageDirectory="):
                    coverage = Path(part.removeprefix("--coverageDirectory="))
                    coverage.mkdir(parents=True, exist_ok=True)
                    (coverage / "lcov.info").write_text(f"SF:src/a.ts\nDA:1,{index}\nend_of_record\n")
            return 0

        return run

    def test_the_test_files_go_to_the_processes_by_path(self):
        command = checks.test_command(
            JEST,
            mode="related",
            files=["a.ts"],
            report=Path("r.json"),
            coverage_dir=None,
            coverage_include=[],
            paths=["/w/a.spec.ts", "/w/b.spec.ts"],
        )[0]
        self.assertEqual(command[command.index("--runTestsByPath") + 1 :], ["/w/a.spec.ts", "/w/b.spec.ts"])
        self.assertNotIn("--findRelatedTests", command)
        # Without paths the mode is run its own way (the listing failed).
        alone = checks.test_command(JEST, mode="related", files=["a.ts"], report=Path("r.json"), coverage_dir=None, coverage_include=[])[0]
        self.assertEqual(alone[alone.index("--findRelatedTests") + 1 :], ["a.ts"])

    def test_the_files_are_dealt_out_by_the_size_of_a_process_or_a_fixed_count(self):
        paths = [f"/w/{number}.spec.ts" for number in range(60)]
        by_size = checks.split_tests(paths, dataclasses.replace(JEST, suites_per_process=25))
        self.assertEqual([len(group) for group in by_size], [20, 20, 20])
        self.assertEqual(sorted(path for group in by_size for path in group), sorted(paths))
        self.assertEqual(len(checks.split_tests(paths, dataclasses.replace(JEST, shards=4))), 4)
        self.assertEqual(checks.split_tests(paths[:5], dataclasses.replace(JEST, suites_per_process=25)), [paths[:5]])
        self.assertEqual(len(checks.split_tests(paths[:2], dataclasses.replace(JEST, shards=4))), 2)

    def test_only_paths_are_taken_from_the_listing(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "a.spec.ts"
            real.write_text("")
            self.assertEqual(checks.listed_tests(f"warning: slow\n{real}\n/not/there.spec.ts\n"), [str(real)])

    def test_a_related_run_is_split_too_and_each_process_runs_its_files(self):
        with tempfile.TemporaryDirectory() as tmp, P.use(self.project(suites_per_process=4)):
            listed = self.workspace(tmp, 10)
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            commands: list[list[str]] = []
            with mock.patch.object(checker, "_run", side_effect=self.fake_run(listed, commands)):
                checker.tests("backend", "related", ["apps/backend/src/a.ts"], why="1 changed code file(s)")
        listing, *processes = commands
        self.assertIn("--findRelatedTests", listing)
        self.assertEqual(len(processes), 3)
        run_files = [cmd[cmd.index("--runTestsByPath") + 1 :] for cmd in processes]
        self.assertEqual(sorted(path for files in run_files for path in files), sorted(listed))
        self.assertTrue(all("--findRelatedTests" not in cmd for cmd in processes))
        (step,) = checker.take_steps()
        self.assertEqual((step["mode"], step["files"], step["suites"], step["shards"]), ("related", 1, 10, 3))

    def test_a_complete_run_is_split_and_their_results_are_combined(self):
        with tempfile.TemporaryDirectory() as tmp, P.use(self.project(shards=3)):
            listed = self.workspace(tmp, 9)
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            commands: list[list[str]] = []
            with mock.patch.object(checker, "_run", side_effect=self.fake_run(listed, commands, crash=2)):
                found = checker.tests("backend", "all", coverage=["apps/backend/src/a.ts"])
        self.assertNotIn("--findRelatedTests", commands[0])
        self.assertEqual(len(commands) - 1, 3)
        # A crashed process is a finding of its own; the others' green reports do not hide it.
        self.assertEqual([(f.app, f.check, f.name) for f in found], [("backend", "test", "(run)")])
        self.assertIn("a worker crashed", found[0].message)
        self.assertEqual(checker.coverage["backend"], {"apps/backend/src/a.ts": {1: 4}})

    def test_files_given_by_path_are_split_without_listing(self):
        with tempfile.TemporaryDirectory() as tmp, P.use(self.project(suites_per_process=1)):
            self.workspace(tmp, 2)
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            commands: list[list[str]] = []
            with mock.patch.object(checker, "_run", side_effect=self.fake_run([], commands)):
                checker.tests("backend", "files", ["apps/backend/src/s00.spec.ts", "apps/backend/src/s01.spec.ts"])
        self.assertEqual(len(commands), 2)
        self.assertTrue(all("--listTests" not in cmd for cmd in commands))

    def test_a_listing_that_fails_runs_the_mode_in_one_process(self):
        with tempfile.TemporaryDirectory() as tmp, P.use(self.project()):
            self.workspace(tmp, 3)
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            commands: list[list[str]] = []
            with mock.patch.object(checker, "_run", side_effect=self.fake_run([], commands, list_code=1)):
                checker.tests("backend", "related", ["apps/backend/src/a.ts"])
        self.assertEqual(len(commands), 2)
        self.assertIn("--findRelatedTests", commands[1])
        self.assertNotIn("--runTestsByPath", commands[1])

    def test_a_test_run_reports_its_mode_files_suites_shards_and_why(self):
        with tempfile.TemporaryDirectory() as tmp, P.use(self.project(shards=3)):
            listed = self.workspace(tmp, 6)
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)
            commands: list[list[str]] = []
            with mock.patch.object(checker, "_run", side_effect=self.fake_run(listed, commands)):
                checker.tests("backend", "related", ["apps/backend/src/a.ts"], why="1 changed code file(s)")
        (step,) = checker.take_steps()
        self.assertEqual(
            (
                step["check"],
                step["app"],
                step["mode"],
                step["files"],
                step["suites"],
                step["shards"],
                step["why"],
                step["exit_code"],
                step["ok"],
            ),
            ("tests", "backend", "related", 1, 6, 3, "1 changed code file(s)", 0, True),
        )
        self.assertIn("jest", step["command"])


class ScopedLint(unittest.TestCase):
    def test_eslint_is_pointed_at_the_changed_files_and_keeps_its_options(self):
        files = ["src/a.ts", "src/b c.ts"]
        for command in ("pnpm exec eslint . --max-warnings=0", 'pnpm exec eslint "{src,test}/**/*.ts" --max-warnings 0 --fix'):
            line = checks.eslint_on_files(command, files)
            self.assertTrue(line.startswith("pnpm exec eslint"), line)
            self.assertNotIn(" . ", f"{line} ")
            self.assertNotIn("**", line)
            self.assertTrue(line.endswith("--no-warn-ignored src/a.ts 'src/b c.ts'"), line)
        self.assertIn("--max-warnings 0", checks.eslint_on_files("eslint --max-warnings 0 src", files))
        self.assertIn("--config eslint.custom.mjs", checks.eslint_on_files("eslint --config eslint.custom.mjs .", files))

    def test_anything_but_a_plain_eslint_call_is_left_alone(self):
        self.assertIsNone(checks.eslint_on_files("pnpm run lint", ["a.ts"]))
        self.assertIsNone(checks.eslint_on_files("eslint . && prettier --check .", ["a.ts"]))
        self.assertIsNone(checks.eslint_on_files("eslint 'unclosed", ["a.ts"]))

    def test_a_config_change_in_the_app_or_at_the_root_lints_everything(self):
        self.assertTrue(checks.lint_config_changed("backend", ["apps/backend/eslint.config.mjs"]))
        self.assertTrue(checks.lint_config_changed("backend", ["apps/backend/package.json"]))
        self.assertTrue(checks.lint_config_changed("backend", ["pnpm-lock.yaml"]))
        self.assertFalse(checks.lint_config_changed("backend", ["apps/web-app/package.json", "apps/backend/src/a.ts"]))

    @staticmethod
    def workspace(tmp: str) -> None:
        source = Path(tmp) / "apps/backend/src"
        source.mkdir(parents=True)
        for name in ("a.ts", "b.ts", "notes.md"):
            (source / name).write_text("")

    def static(self, files, *, codes=None):
        """The commands `static("backend", files)` ran, and the steps it timed."""
        commands: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            self.workspace(tmp)
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)

            def run(cmd, *, cwd, out_path, env=None):
                commands.append(cmd[-1])
                return (codes or {}).get(len([c for c in commands if "eslint" in c]) if "eslint" in cmd[-1] else 0, 0)

            with mock.patch.object(checker, "_run", side_effect=run):
                checker.static("backend", files)
        return commands, checker.take_steps()

    def test_only_the_changed_lintable_files_are_linted_the_other_checks_look_at_the_whole_app(self):
        commands, steps = self.static(["apps/backend/src/a.ts", "apps/backend/src/notes.md", "apps/backend/src/gone.ts", "docs/x.md"])
        eslint, *others = commands
        self.assertIn("src/a.ts", eslint)
        self.assertNotIn("notes.md", eslint)
        self.assertNotIn("gone.ts", eslint)
        self.assertEqual(len(others), 3)
        self.assertFalse([line for line in others if "src/a.ts" in line])
        self.assertEqual(steps[0]["files"], 1)

    def test_no_lintable_change_skips_eslint_and_no_change_given_lints_the_app(self):
        commands, steps = self.static(["apps/backend/src/notes.md"])
        self.assertFalse([line for line in commands if "eslint" in line])
        self.assertEqual([step["check"] for step in steps], ["typecheck", "knip", "depcruise"])
        commands, _ = self.static(None)
        self.assertEqual(len(commands), 4)
        self.assertIn("eslint", commands[0])
        self.assertNotIn("src/a.ts", commands[0])

    def test_a_config_change_lints_the_whole_app(self):
        commands, _ = self.static(["apps/backend/src/a.ts", "apps/backend/eslint.config.mjs"])
        self.assertNotIn("--no-warn-ignored", commands[0])

    def test_eslint_that_cannot_run_on_the_files_is_run_on_the_whole_app(self):
        commands, steps = self.static(["apps/backend/src/a.ts"], codes={1: 2})
        eslint = [line for line in commands if "eslint" in line]
        self.assertEqual(len(eslint), 2)
        self.assertIn("--no-warn-ignored", eslint[0])
        self.assertNotIn("--no-warn-ignored", eslint[1])
        self.assertEqual((steps[0]["exit_code"], steps[0]["ok"]), (0, True))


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


class VerifyAndCache(unittest.TestCase):
    def test_a_jest_run_warms_the_cache_volume(self):
        command = checks.test_command(
            JEST, mode="files", files=["a.ts"], report=Path("r.json"), coverage_dir=None, coverage_include=[], cache_dir="/c/jest/backend"
        )[0]
        self.assertIn("--cacheDirectory=/c/jest/backend", command)
        alone = checks.test_command(JEST, mode="files", files=["a.ts"], report=Path("r.json"), coverage_dir=None, coverage_include=[])[0]
        self.assertNotIn("--cacheDirectory", alone)

    def test_the_re_run_of_a_finding_is_the_bare_command_that_reproduces_it(self):
        jest = checks.verify_command(JEST, "a.spec.ts")
        self.assertEqual(jest[-2:], ["--runTestsByPath", "a.spec.ts"])
        self.assertNotIn("--json", jest)
        covered = checks.verify_command(JEST, "src/a.ts", coverage=True)
        self.assertIn("--collectCoverageFrom=src/a.ts", covered)
        self.assertIn("--findRelatedTests", covered)
        vitest = checks.verify_command(VITEST, "a.spec.ts")
        self.assertEqual(vitest[-3:], ["run", "--passWithNoTests", "a.spec.ts"])

    def test_the_re_run_line_says_where_to_run_it(self):
        line = checks.shell_line("apps/backend", ["pnpm", "exec", "jest", "a.spec.ts"], {"NODE_OPTIONS": "--max-old=4096"})
        self.assertEqual(line, "cd apps/backend && NODE_OPTIONS=--max-old=4096 pnpm exec jest a.spec.ts")

    def test_the_vitest_cache_lives_on_the_cache_volume_for_agents_and_gate(self):
        from runner import work

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "apps/backend"
            (app_dir / "node_modules").mkdir(parents=True)
            work.link_vitest_cache(app_dir, "backend")
            link = app_dir / "node_modules" / ".vite"
            self.assertTrue(link.is_symlink())
            self.assertIn("vitest/backend", str(link.resolve()))

    def test_a_static_finding_carries_the_command_that_reproduces_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            ScopedLint.workspace(tmp)
            checker = checks.Checker(Path(tmp), Path(tmp) / "out", compare_ref="base", deadline=time.monotonic() + 600)

            def run(cmd, *, cwd, out_path, env=None):
                line = cmd[-1]
                if "--output-file" in line:
                    report = line.split("--output-file ", 1)[1].split()[0]
                    Path(report).write_text(
                        json.dumps(
                            [
                                {
                                    "filePath": f"{tmp}/apps/backend/src/a.ts",
                                    "messages": [{"line": 1, "column": 1, "severity": 2, "message": "boom", "ruleId": "r"}],
                                }
                            ]
                        )
                    )
                    return 1
                if "typecheck" in line:
                    out_path.write_text(f"{tmp}/apps/backend/src/b.ts(1,1): error TS1: boom\n")
                    return 1
                return 0

            with mock.patch.object(checker, "_run", side_effect=run):
                found = checker.static("backend", ["apps/backend/src/a.ts", "apps/backend/src/b.ts"])
            rerun = {finding.check: finding.rerun for finding in found}
            self.assertEqual(rerun["typecheck"], "cd apps/backend && pnpm typecheck")
            self.assertTrue(rerun["eslint"].startswith("cd apps/backend && pnpm exec eslint"), rerun["eslint"])
            self.assertIn("src/a.ts", rerun["eslint"])


if __name__ == "__main__":
    unittest.main()
