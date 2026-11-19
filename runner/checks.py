"""The gate's checks, results as Findings.

What runs comes from the project's configuration (project.py): the static checks and test
commands of each app, and project scripts (diff coverage, spec coverage, script checks) taken
from the integration branch of the trusted clone (`trusted_dir`), never from the branch under
work. A run cannot change what judges it. What the checks look at (configs, the tests) is the
workspace's.

Machine-readable results land in one directory per check call (`out_dir/NNN-<label>/`):
`static-<app>.json` ({"app", "checks": [{"check", "ok", "exit_code", "log", "report"}]}),
`tests-<app>.json` (Jest, Vitest or Playwright JSON), coverage as lcov.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from runner import findings as F
from runner import project as P
from runner.findings import Finding
from runner.shell import log, run, run_streamed, tail

TRUSTED_DIR = Path(os.environ.get("RUNNER_TRUSTED_DIR", "/vol/trusted"))


def tool_cache(kind: str, app: str) -> Path:
    """One tool's cache directory for one app on the container's cache volume (RUNNER_CACHE_DIR), created.

    The caches survive the jobs of a warm container; the agents' own runs share them."""
    path = Path(os.environ.get("RUNNER_CACHE_DIR", "/vol/cache")) / kind / app
    path.mkdir(parents=True, exist_ok=True)
    return path


_CODE_DIRS = ("src/", "test/", "tests/")
_CODE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json")
_TEST_FILE = re.compile(r"\.(test|spec|e2e-spec)\.tsx?$")
# `.env.example` and friends document variables; no test loads them.
_ENV_TEMPLATE_SUFFIX = ".example"


class GateTimeout(Exception):
    """The gate's wall-clock budget is spent."""


# ── what a change touches ────────────────────────────────────────────────────


def app_of(path: str) -> str | None:
    return P.active().app_of(path)


def files_of(app: str, files: Iterable[str]) -> list[str]:
    return sorted({path for path in files if app_of(path) == app})


def apps_of(files: Iterable[str]) -> list[str]:
    touched = {app_of(path) for path in files}
    return [app for app in P.active().app_names if app in touched]


def app_inner(app: str, path: str) -> str:
    """A repo-relative path of `app`, relative to the app's directory."""
    spec = P.active().app(app)
    return path.removeprefix(spec.prefix) if spec else path


def suite_wide_files(app: str, files: Iterable[str]) -> list[str]:
    """The files of the change that can reach every test of the app (config, setup, lockfile), not a module graph."""
    spec = P.active().app(app)
    if spec is None:
        return []
    wide = []
    for path in files_of(app, files):
        inner = app_inner(app, path)
        if inner.startswith(spec.suite_wide_paths):
            wide.append(path)
            continue
        if "/" in inner:
            continue
        is_env = inner.startswith(".env") and not inner.endswith(_ENV_TEMPLATE_SUFFIX)
        if inner in spec.suite_wide_names or inner.startswith("tsconfig") or is_env or ".config." in inner:
            wide.append(path)
    return wide


def is_suite_wide(app: str, files: Iterable[str]) -> bool:
    """Whether the change can reach every test of the app."""
    return bool(suite_wide_files(app, files))


def related_files(app: str, files: Iterable[str]) -> list[str]:
    """The files of the change whose module graph decides which tests run."""
    return [path for path in files_of(app, files) if app_inner(app, path).startswith(_CODE_DIRS) and path.endswith(_CODE_SUFFIXES)]


def coverage_sources(app: str, files: Iterable[str]) -> list[str]:
    """Changed sources whose coverage counts (the diff-coverage script narrows them further)."""
    return [
        path
        for path in files_of(app, files)
        if app_inner(app, path).startswith("src/") and path.endswith((".ts", ".tsx")) and not _TEST_FILE.search(path)
    ]


def changed_files(workspace: Path, since: str) -> list[str]:
    """Files that differ from `since` in the working tree (committed or not), plus untracked; no deletions."""
    tracked = run(["git", "-C", str(workspace), "diff", "--name-only", "--diff-filter=d", since]).stdout
    untracked = run(["git", "-C", str(workspace), "ls-files", "--others", "--exclude-standard"]).stdout
    return sorted({line for line in (tracked + "\n" + untracked).splitlines() if line.strip()})


def _matches(path: str, patterns: Sequence[str]) -> bool:
    # fnmatch's `*` crosses `/`, as a shell `case` pattern does.
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def available_cpus() -> int:
    """CPUs this process may really use: a container limited with --cpus is throttled by a cgroup
    quota while os.cpu_count() reports the host's cores."""
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max" and int(period) > 0:
            return max(1, -(-int(quota) // int(period)))
    except (OSError, ValueError):
        pass
    return os.cpu_count() or 1


def test_max_workers() -> int:
    """Vitest workers: TEST_MAX_WORKERS, else the container's CPUs - 1 (min 1)."""
    value = os.environ.get("TEST_MAX_WORKERS", "").strip()
    if value.isdigit():
        return int(value)
    return max(1, available_cpus() - 1)


# ── coverage bookkeeping ─────────────────────────────────────────────────────


def read_lcov(path: Path, app: str) -> dict[str, dict[int, int]]:
    """Line hits per repo-relative file (SF/DA records only, as the diff-coverage script reads them)."""
    coverage: dict[str, dict[int, int]] = {}
    current: dict[int, int] | None = None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return coverage
    for line in lines:
        if line.startswith("SF:"):
            current = coverage.setdefault(F.repo_path(line[3:], app), {})
        elif line.startswith("DA:") and current is not None:
            number, hits, *_ = line[3:].split(",")
            current[int(number)] = int(hits)
        elif line == "end_of_record":
            current = None
    return coverage


def write_lcov(coverage: dict[str, dict[int, int]], path: Path) -> None:
    records = []
    for file in sorted(coverage):
        lines = [f"DA:{number},{hits}" for number, hits in sorted(coverage[file].items())]
        records.append("\n".join(["TN:", f"SF:{file}", *lines, "end_of_record"]))
    path.write_text("\n".join(records) + ("\n" if records else ""), encoding="utf-8")


def merge_lcov(parts: Iterable[dict[str, dict[int, int]]]) -> dict[str, dict[int, int]]:
    """Line hits summed over runs that each ran other tests (the shards of one complete run)."""
    merged: dict[str, dict[int, int]] = {}
    for part in parts:
        for file, lines in part.items():
            target = merged.setdefault(file, {})
            for number, hits in lines.items():
                target[number] = target.get(number, 0) + hits
    return merged


# ── test commands ────────────────────────────────────────────────────────────


def test_command(
    tests: P.Tests,
    *,
    mode: str,
    files: Sequence[str],
    report: Path,
    coverage_dir: Path | None,
    coverage_include: Sequence[str],
    paths: Sequence[str] = (),
    cache_dir: str = "",
) -> tuple[list[str], dict[str, str]]:
    """argv and extra environment of one test run; `files` and `coverage_include` are app-relative.

    `paths`: the test files one process of a split jest run runs (see list_command), whatever the mode."""
    base = shlex.split(tests.command)
    env: dict[str, str] = dict(tests.env)
    if tests.runner == "jest":
        args = [*base, *tests.args, "--runInBand", "--forceExit", "--passWithNoTests", "--json", f"--outputFile={report}"]
        if cache_dir:
            args.append(f"--cacheDirectory={cache_dir}")
        if coverage_dir is not None:
            args += ["--coverage", f"--coverageDirectory={coverage_dir}", "--coverageReporters=lcov", "--coverageThreshold={}"]
            args += [f"--collectCoverageFrom={include}" for include in coverage_include]
        if paths:
            args += ["--runTestsByPath", *paths]
        elif mode == "related":
            args += ["--findRelatedTests", *files]
        elif mode == "files":
            args += ["--runTestsByPath", *files]
        return args, env
    if tests.runner == "vitest":
        verb = {"all": ["run"], "related": ["related", "--run", "--passWithNoTests"], "files": ["run", "--passWithNoTests"]}[mode]
        args = [
            *base,
            *verb,
            *tests.args,
            "--reporter=default",
            "--reporter=json",
            f"--outputFile.json={report}",
            f"--maxWorkers={test_max_workers()}",
        ]
        if coverage_dir is not None:
            # reportOnFailure: a red run's coverage still counts for the files its green tests reach.
            args += [
                "--coverage.enabled=true",
                "--coverage.reporter=lcov",
                "--coverage.reportOnFailure=true",
                f"--coverage.reportsDirectory={coverage_dir}",
            ]
            args += [f"--coverage.include={include}" for include in coverage_include]
            env.setdefault("COVERAGE_THRESHOLDS", "off")
        else:
            args.append("--coverage.enabled=false")
        return [*args, *(files if mode != "all" else ())], env
    # playwright: the JSON reporter writes where these variables say.
    env.update(PLAYWRIGHT_JSON_OUTPUT_FILE=str(report), PLAYWRIGHT_JSON_OUTPUT_NAME=str(report))
    return [*base, *tests.args, "--reporter=list,json", *(files if mode != "all" else ())], env


def list_command(tests: P.Tests, *, mode: str, files: Sequence[str]) -> list[str]:
    """The jest command that prints the test files a run of this mode would run, one absolute path per line."""
    args = [*shlex.split(tests.command), *tests.args, "--listTests"]
    if mode == "related":
        args += ["--findRelatedTests", *files]
    elif mode == "files":
        args += ["--runTestsByPath", *files]
    return args


def listed_tests(output: str) -> list[str]:
    """The test files in jest's `--listTests` output; warnings and other noise in it are not paths of files."""
    return [line for line in output.splitlines() if line.startswith("/") and os.path.isfile(line)]


def split_tests(paths: Sequence[str], tests: P.Tests) -> list[list[str]]:
    """The test files as the sequential processes that run them: `tests.shards` of them, else one per
    `tests.suites_per_process` files. Dealt out in turn, so the slow files of one directory do not end up in one process."""
    count = tests.shards or -(-len(paths) // tests.suites_per_process)
    count = max(1, min(count, len(paths)))
    return [list(paths[index::count]) for index in range(count)]


def verify_command(tests: P.Tests, file: str = "", *, coverage: bool = False) -> list[str]:
    """The minimal argv that reproduces one finding, without any report: a fixer verifies with it and nothing else.

    `file` is the failing test file to run, or with `coverage` the changed source file whose lines to measure."""
    base = [*shlex.split(tests.command), *tests.args]
    if not file:
        return [*base, "run", "--passWithNoTests"] if tests.runner == "vitest" else list(base)
    if tests.runner == "jest":
        if coverage:
            return [*base, "--coverage", f"--collectCoverageFrom={file}", "--findRelatedTests", file]
        return [*base, "--runTestsByPath", file]
    if tests.runner == "vitest":
        if coverage:
            return [*base, "related", "--run", "--passWithNoTests", file, "--coverage.enabled=true", f"--coverage.include={file}"]
        return [*base, "run", "--passWithNoTests", file]
    return [*base, file]


def shell_line(directory: str, args: Sequence[str], env: Mapping[str, str] | None = None) -> str:
    """The command line a prompt shows: `cd` into the app, its environment, the argv."""
    prefix = " ".join(f"{name}={shlex.quote(value)}" for name, value in (env or {}).items())
    return f"cd {shlex.quote(directory)}" + (f" && {prefix} {shlex.join(args)}" if prefix else f" && {shlex.join(args)}")


# eslint options that take the next word as their value (`--max-warnings 0`), so it is not mistaken for a file.
_ESLINT_VALUE_FLAGS = frozenset(
    "-c --config --ext --parser --parser-options --plugin --rulesdir --resolve-plugins-relative-to -f --format -o --output-file "
    "--ignore-path --ignore-pattern --rule --env --global --max-warnings --cache-location --cache-strategy "
    "--report-unused-disable-directives-severity --stdin-filename --flag --concurrency".split()
)
# Files whose change can change what eslint says about files that did not change.
_LINT_CONFIG = ("eslint.config.*", ".eslintrc*", ".eslintignore", "package.json", "pnpm-lock.yaml", "tsconfig*.json")


def eslint_on_files(command: str, files: Sequence[str]) -> str | None:
    """`command`, an eslint call, with the paths it lints replaced by `files`; None if it is not a plain eslint call."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if any(part in ("&&", "||", "|", ";", "&") or "$(" in part or "`" in part for part in parts):
        return None
    start = next((index for index, part in enumerate(parts) if os.path.basename(part) == "eslint"), None)
    if start is None:
        return None
    kept, takes_value = parts[: start + 1], False
    for part in parts[start + 1 :]:
        if takes_value or part.startswith("-"):
            kept.append(part)
            takes_value = not takes_value and part in _ESLINT_VALUE_FLAGS
    # Named files that eslint ignores are not a warning of their own.
    return " ".join(shlex.quote(part) for part in [*kept, "--no-warn-ignored", *files])


def lint_config_changed(app: str, files: Iterable[str]) -> bool:
    """Whether the change touches eslint's or the package's configuration, in the app or at the repo root."""
    spec = P.active().app(app)
    prefix = spec.prefix if spec else ""
    return any((path.startswith(prefix) or "/" not in path) and _matches(os.path.basename(path), _LINT_CONFIG) for path in files)


# ── running checks ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _TestRun:
    """One test process: a whole run, or one shard of it."""

    cmd: list[str]
    env: dict[str, str]
    report: Path
    coverage_dir: Path | None
    out_path: Path


@dataclass
class Checker:
    """Runs checks in one workspace under one deadline and keeps the coverage it measured."""

    workspace: Path
    out_dir: Path
    # Diff coverage measures the change against this commit (the ticket's merge base).
    compare_ref: str
    # time.monotonic() at which the gate's budget is spent.
    deadline: float
    trusted_dir: Path = TRUSTED_DIR
    coverage: dict[str, dict[str, dict[int, int]]] = field(default_factory=dict)
    # Wall time of every check since the last take_steps(): the gate's time table per step, each with its check kind and app.
    steps: list[dict[str, Any]] = field(default_factory=list)
    _calls: int = 0
    # The apps of one pass run side by side (gate._side_by_side): their output directories get their number here.
    _calls_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def take_steps(self) -> list[dict[str, Any]]:
        steps, self.steps = self.steps, []
        return steps

    def remaining(self) -> int:
        left = int(self.deadline - time.monotonic())
        if left <= 0:
            raise GateTimeout()
        return left

    def _next(self, label: str) -> Path:
        with self._calls_lock:
            self._calls += 1
            directory = self.out_dir / f"{self._calls:03d}-{label}"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _run(self, cmd: Sequence[str], *, cwd: Path, out_path: Path, env: Mapping[str, str] | None = None) -> int:
        """One command under the deadline, output into `out_path`; 124 on timeout (GateTimeout past the deadline)."""
        code = run_streamed(list(cmd), cwd=cwd, out_path=out_path, env=env, timeout=self.remaining())
        if code == 124 and time.monotonic() >= self.deadline:
            raise GateTimeout()
        return code

    def _timed(self, directory: Path, check: str, app: str = "", label: str = "") -> _Timer:
        # A spent budget stops before the check, not half-way into its time table.
        self.remaining()
        return _Timer(self.steps, label or directory.name.split("-", 1)[-1], check, app)

    def _app_dir(self, spec: P.App) -> Path:
        return self.workspace / spec.dir

    def _script(
        self, directory: Path, script: str, check: str, app: str = "", args: Sequence[str] = (), env: Mapping[str, str] | None = None
    ) -> tuple[int, Path]:
        """A project script from the integration branch, run from the workspace root."""
        out_path = directory / "output.log"
        with self._timed(directory, check, app) as timer:
            code = self._run(["bash", str(self.trusted_dir / script), *args], cwd=self.workspace, out_path=out_path, env=env)
            timer.detail = {"command": " ".join([script, *args]), "exit_code": code, "ok": code == 0}
        return code, out_path

    def autofix(self, files: Sequence[str]) -> None:
        """Formatter and `eslint --fix` on the changed files the app formats and lints; never a finding."""
        for app in apps_of(files):
            spec = P.active().app(app)
            if spec is None:
                continue
            directory = self._next(f"autofix-{app}")
            app_dir = self._app_dir(spec)
            inner = [app_inner(app, path) for path in files_of(app, files) if (app_dir / app_inner(app, path)).is_file()]
            format_files = [path for path in inner if _matches(path, spec.format)]
            lint_files = [path for path in inner if _matches(path, spec.lint)]
            out_path = directory / "output.log"
            with self._timed(directory, "autofix", app) as timer:
                timer.detail = {"files": len(inner)}
                if format_files:
                    log(f"autofix {app}: prettier --write on {len(format_files)} file(s)")
                    self._run(["pnpm", "exec", "prettier", "--write", *format_files], cwd=app_dir, out_path=out_path)
                if lint_files:
                    log(f"autofix {app}: eslint --fix on {len(lint_files)} file(s)")
                    # What eslint cannot fix is the static check's finding, not this step's failure.
                    self._run(["pnpm", "exec", "eslint", "--fix", "--no-warn-ignored", *lint_files], cwd=app_dir, out_path=out_path)
                    for extra in spec.autofix_extra:
                        log(f"autofix {app}: {extra}")
                        if self._run(["bash", "-c", extra], cwd=app_dir, out_path=out_path) != 0:
                            log(f"autofix {app}: `{extra}` failed (the static checks will say why)")

    def _lint_files(self, spec: P.App, app: str, files: Sequence[str] | None) -> list[str] | None:
        """The files eslint looks at: the app's lintable files of the change, app-relative; None: the whole app.

        The whole app when there is no change to look at or the change touches eslint's configuration."""
        if files is None or lint_config_changed(app, files):
            return None
        app_dir = self._app_dir(spec)
        inner = (app_inner(app, path) for path in files_of(app, files))
        return [path for path in inner if (app_dir / path).is_file() and _matches(path, spec.lint)]

    def static(self, app: str, files: Sequence[str] | None = None) -> list[Finding]:
        """The static checks of `app`. eslint looks only at the lintable files of `files` (the change), the others at the whole app."""
        spec = P.active().app(app)
        directory = self._next(f"static-{app}")
        if spec is None or not spec.static:
            return []
        lint_files = self._lint_files(spec, app, files)
        checks = []
        for check, command in spec.static:
            log_path = directory / f"static-{app}-{check}.log"
            report = ""
            extra: list[str] = []
            scoped = None
            if check == "eslint":
                report = str(directory / f"eslint-{app}.json")
                cache = tool_cache("eslint", app) / "eslintcache"
                extra = ["--cache", "--cache-location", str(cache), "--format", "json", "--output-file", report]
                if lint_files is not None:
                    if not lint_files:
                        log(f"static {app}: eslint: no lintable file changed; nothing to lint")
                        continue
                    scoped = eslint_on_files(command, lint_files)
                    if scoped is None:
                        log(f"static {app}: eslint: not a plain eslint command; the whole app")
            elif check == "typecheck":
                extra = ["--pretty", "false"]
            log(f"static {app}: {check}" + (f" ({len(lint_files or ())} changed file(s))" if scoped else ""))
            tail_args = " ".join(shlex.quote(part) for part in extra)
            with self._timed(directory, check, app, label=f"static-{app}-{check}") as timer:
                code = self._run(["bash", "-c", f"{scoped or command} {tail_args}".rstrip()], cwd=self._app_dir(spec), out_path=log_path)
                if scoped and code == 2:
                    # eslint's own failure (a flag it did not take, a config error), not a finding: look at the whole app as before.
                    log(f"static {app}: eslint on the changed files failed to run; the whole app")
                    scoped = None
                    code = self._run(["bash", "-c", f"{command} {tail_args}".rstrip()], cwd=self._app_dir(spec), out_path=log_path)
                timer.detail = {"command": (scoped or command)[:300], "exit_code": code, "ok": code == 0}
                if scoped:
                    timer.detail["files"] = len(lint_files or ())
            checks.append({"check": check, "ok": code == 0, "exit_code": code, "log": str(log_path), "report": report or None})
        manifest = {"app": app, "checks": checks}
        (directory / f"static-{app}.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        found = F.from_static_manifest(manifest, warnings_fail=P.active().lint_warnings_fail)
        commands = dict(spec.static)
        proven: list[Finding] = []
        for finding in found:
            command = commands.get(finding.check, "")
            if finding.check == "eslint" and finding.file:
                command = eslint_on_files(command, [app_inner(app, finding.file)]) or command
            proven.append(replace(finding, rerun=f"cd {spec.dir} && {command}") if command else finding)
        return proven

    def tests(self, app: str, mode: str, files: Sequence[str] = (), *, coverage: Sequence[str] = (), why: str = "") -> list[Finding]:
        """One test run; with `coverage`, the measured hits of exactly those files replace what was known. `why`: what chose this run."""
        spec = P.active().app(app)
        directory = self._next(f"tests-{app}")
        if spec is None or spec.tests is None:
            return []
        app_dir = self._app_dir(spec)
        # A deleted file has no module graph to follow.
        existing = [app_inner(app, path) for path in files if (app_dir / app_inner(app, path)).exists()]
        if mode != "all" and not existing:
            log(f"tests {app}: no existing files for mode '{mode}'; nothing to run")
            return []
        include = [app_inner(app, path) for path in coverage]
        outcomes: list[tuple[int, _TestRun]] = []
        with self._timed(directory, "tests", app) as timer:
            groups, suites = self._test_groups(spec.tests, app_dir, mode, existing, directory)
            shards = len(groups)
            # A jest run is a series of processes, so the memory one process piles up over hundreds of files is given back.
            runs = []
            for index, group in enumerate(groups, 1):
                suffix = f"-{index}" if shards > 1 else ""
                report = directory / f"tests-{app}{suffix}.json"
                coverage_dir = directory / f"coverage-{app}{suffix}" if coverage else None
                cmd, env = test_command(
                    spec.tests,
                    mode=mode,
                    files=existing,
                    report=report,
                    coverage_dir=coverage_dir,
                    coverage_include=include,
                    paths=group,
                    cache_dir=str(tool_cache(spec.tests.runner, app)),
                )
                runs.append(_TestRun(cmd, env, report, coverage_dir, directory / f"output{suffix}.log"))
            code = 0
            if spec.tests.before:
                code = self._run(["bash", "-c", spec.tests.before], cwd=app_dir, out_path=runs[0].out_path, env=runs[0].env)
            if code != 0:
                outcomes.append((code, runs[0]))
            else:
                for position, run in enumerate(runs, 1):
                    part = f" (process {position}/{shards}, {len(groups[position - 1])} suites)" if shards > 1 else ""
                    log(f"tests {app}: {mode}{part}{f' ({why})' if why else ''} {' '.join(existing)}".rstrip())
                    outcomes.append((self._run(run.cmd, cwd=app_dir, out_path=run.out_path, env=run.env), run))
            codes = [code for code, _ in outcomes]
            timer.detail = {
                "command": " ".join(runs[0].cmd)[:300],
                "exit_code": next((code for code in codes if code != 0), 0),
                "ok": all(code == 0 for code in codes),
                "mode": mode,
                "files": len(existing),
                **({"suites": suites} if suites else {}),
                "shards": shards,
                **({"why": why[:300]} if why else {}),
            }
        if coverage:
            measured = merge_lcov(read_lcov(run.coverage_dir / "lcov.info", app) for run in runs if run.coverage_dir is not None)
            known = self.coverage.setdefault(app, {})
            for file in coverage:
                if file in measured:
                    known[file] = measured[file]
                else:
                    known.pop(file, None)
        found: list[Finding] = []
        for code, run in outcomes:
            parsed = F.read_json(run.report)
            if parsed is None:
                if code != 0:
                    found.append(Finding(app, "test", "", "(run)", F.clean(tail(run.out_path, 20_000), tail=True)))
                continue  # green without a report: nothing related to run
            part_found = F.from_playwright_report(parsed, app) if spec.tests.runner == "playwright" else F.from_test_report(app, parsed)
            if code != 0 and not part_found:
                # Red without a failing test: an unhandled error, a crashed worker.
                part_found = [Finding(app, "test", "", "(run)", F.clean(tail(run.out_path, 20_000), tail=True))]
            found += part_found
        return [
            replace(
                finding,
                rerun=shell_line(
                    spec.dir, verify_command(spec.tests, app_inner(app, finding.file) if finding.file else ""), spec.tests.env
                ),
            )
            for finding in found
        ]

    def _test_groups(
        self, tests: P.Tests, app_dir: Path, mode: str, existing: Sequence[str], directory: Path
    ) -> tuple[list[list[str]], int]:
        """The test files of each process of a run, and how many there are in all (0: not known).

        A jest run lists the files it would run (`--listTests`) and splits them. If the listing fails, it is one process in
        the mode's own way, as it would be without the split: a run that cannot be split is still run."""
        if tests.runner != "jest":
            return [[]], 0
        if mode == "files":
            paths = list(existing)
        else:
            out_path = directory / "list.log"
            code = self._run(list_command(tests, mode=mode, files=existing), cwd=app_dir, out_path=out_path, env=tests.env)
            paths = listed_tests(tail(out_path, 4_000_000)) if code == 0 else []
        if not paths:
            log(f"tests: the test files could not be listed; one process in mode '{mode}'")
            return [[]], 0
        return split_tests(paths, tests), len(paths)

    def diff_coverage(self, app: str) -> list[Finding]:
        directory = self._next(f"diff-coverage-{app}")
        lcov, result = directory / "lcov.info", directory / "diff-coverage.json"
        write_lcov(self.coverage.get(app, {}), lcov)
        env = {"DIFF_COVERAGE_LCOV": str(lcov), "DIFF_COVERAGE_JSON": str(result), "DIFF_COVERAGE_COMPARE_REF": self.compare_ref}
        code, out_path = self._script(directory, P.active().diff_coverage_script, "diff-coverage", app, [app], env)
        report = F.read_json(result)
        if report is None:
            return [] if code == 0 else [Finding(app, "diff-coverage", "", "", F.clean(tail(out_path, 20_000), tail=True))]
        spec = P.active().app(app)
        proven: list[Finding] = []
        for finding in F.from_diff_coverage(report):
            inner = app_inner(app, finding.file)
            rerun = ""
            if finding.file and spec is not None and spec.tests is not None:
                rerun = shell_line(spec.dir, verify_command(spec.tests, inner, coverage=True), spec.tests.env)
            proven.append(replace(finding, rerun=rerun))
        return proven

    def specs_coverage(self) -> list[Finding]:
        directory = self._next("specs-coverage")
        script = P.active().specs_coverage_script
        code, out_path = self._script(directory, script, "specs-coverage", args=["--json"])
        rerun = f"bash {self.trusted_dir / script} --json"
        # stdout (the JSON line) and stderr (log lines) share the output file.
        for line in reversed(tail(out_path, 2_000_000).splitlines()):
            if line.startswith("{"):
                try:
                    return [replace(finding, rerun=rerun) for finding in F.from_specs_coverage(json.loads(line))]
                except json.JSONDecodeError:
                    break
        return [Finding("", "specs-coverage", "", "", F.clean(tail(out_path, 20_000), tail=True) or f"exit {code}", rerun=rerun)]

    def script_check(self, check: str) -> list[Finding]:
        directory = self._next(check)
        script = P.active().script(check)
        if script is None:
            return []
        code, out_path = self._script(directory, script, check)
        rerun = f"bash {self.trusted_dir / script}"
        return [] if code == 0 else [Finding("", check, "", "", F.clean(tail(out_path, 20_000), tail=True), rerun=rerun)]


class _Timer:
    """Records the wall time of one check under its label (the gate's time table per step): which check it was, for which app."""

    def __init__(self, steps: list[dict[str, Any]], label: str, check: str, app: str) -> None:
        self.steps, self.label, self.check, self.app = steps, label, check, app
        # What the check did, set by the caller inside the block: command, exit_code, ok, mode, files, shards, why.
        self.detail: dict[str, Any] = {}

    def __enter__(self) -> _Timer:
        self.started = time.monotonic()
        return self

    def __exit__(self, *exc: object) -> None:
        self.steps.append(
            {"step": self.label, "check": self.check, "app": self.app, "sec": round(time.monotonic() - self.started), **self.detail}
        )
