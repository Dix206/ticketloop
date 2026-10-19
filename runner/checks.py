"""The gate's checks: calls of scripts/quality/check.sh and its neighbours, results as Findings.

The scripts come from the image (built from develop), not from the branch under work, so a
run cannot change what judges it. What they check (configs, the tests) is the workspace's.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from runner import findings as F
from runner.findings import Finding
from runner.shell import run, run_streamed, tail

SCRIPTS_DIR = Path(os.environ.get("RUNNER_SCRIPTS_DIR", "/opt/veridu-runner/scripts"))
APPS = F.APPS
TEST_APPS = ("backend", "web-app", "payload-cms", "keycloak")
COVERAGE_APPS = ("backend", "web-app")
# CI checks that are one script each: the PR fix re-runs them locally and on develop.
SCRIPT_CHECKS = {
    "legal-documents": "quality/legal-documents-check.sh",
    "persisted-cache-fixture": "quality/persisted-cache-fixture-check.sh",
}

_CODE_DIRS = ("src/", "test/", "tests/")
_CODE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json")
# Inside the code directories, yet every test of the app depends on them.
_SUITE_WIDE_PATHS = ("src/test/", "test/jest.setup.ts", "test/mocks/")
_SUITE_WIDE_NAMES = ("package.json", "pnpm-lock.yaml", "jest-e2e.json")
_TEST_FILE = re.compile(r"\.(test|spec|e2e-spec)\.tsx?$")


class GateTimeout(Exception):
    """The gate's wall-clock budget is spent."""


# ── what a change touches ────────────────────────────────────────────────────


def app_of(path: str) -> str | None:
    parts = path.split("/")
    return parts[1] if len(parts) > 2 and parts[0] == "apps" and parts[1] in APPS else None


def files_of(app: str, files: Iterable[str]) -> list[str]:
    return sorted({path for path in files if app_of(path) == app})


def apps_of(files: Iterable[str]) -> list[str]:
    touched = {app_of(path) for path in files}
    return [app for app in APPS if app in touched]


def app_inner(app: str, path: str) -> str:
    """A repo-relative path of `app`, relative to the app's package directory."""
    return path.removeprefix(f"apps/{app}/").removeprefix(F.APP_SUBDIRS.get(app, ""))


def is_suite_wide(app: str, files: Iterable[str]) -> bool:
    """Whether the change can reach every test of the app (config, setup, lockfile), not a module graph."""
    for path in files_of(app, files):
        inner = app_inner(app, path)
        if inner.startswith(_SUITE_WIDE_PATHS):
            return True
        if "/" not in inner and (
            inner in _SUITE_WIDE_NAMES or inner.startswith(("tsconfig", ".env")) or ".config." in inner
        ):
            return True
    return False


def related_files(app: str, files: Iterable[str]) -> list[str]:
    """The files of the change whose module graph decides which tests run."""
    return [
        path
        for path in files_of(app, files)
        if app_inner(app, path).startswith(_CODE_DIRS) and path.endswith(_CODE_SUFFIXES)
    ]


def coverage_sources(app: str, files: Iterable[str]) -> list[str]:
    """Changed sources whose coverage counts (diff-coverage-check.sh narrows them further)."""
    prefix = f"apps/{app}/{F.APP_SUBDIRS.get(app, '')}src/"
    return [
        path
        for path in files_of(app, files)
        if path.startswith(prefix) and path.endswith((".ts", ".tsx")) and not _TEST_FILE.search(path)
    ]


def changed_files(workspace: Path, since: str) -> list[str]:
    """Files that differ from `since` in the working tree (committed or not), plus untracked; no deletions."""
    tracked = run(["git", "-C", str(workspace), "diff", "--name-only", "--diff-filter=d", since]).stdout
    untracked = run(["git", "-C", str(workspace), "ls-files", "--others", "--exclude-standard"]).stdout
    return sorted({line for line in (tracked + "\n" + untracked).splitlines() if line.strip()})


# ── coverage bookkeeping ─────────────────────────────────────────────────────


def read_lcov(path: Path, app: str) -> dict[str, dict[int, int]]:
    """Line hits per repo-relative file (SF/DA records only, as diff-coverage-check.sh reads them)."""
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


# ── running checks ───────────────────────────────────────────────────────────


@dataclass
class Checker:
    """Runs checks in one workspace under one deadline and keeps the coverage it measured."""

    workspace: Path
    out_dir: Path
    # Diff coverage measures the change against this commit (the ticket's merge base).
    compare_ref: str
    # time.monotonic() at which the gate's budget is spent.
    deadline: float
    coverage: dict[str, dict[str, dict[int, int]]] = field(default_factory=dict)
    # Wall time of every script since the last take_steps(): the gate's time table per step.
    steps: list[dict[str, Any]] = field(default_factory=list)
    _calls: int = 0

    def take_steps(self) -> list[dict[str, Any]]:
        steps, self.steps = self.steps, []
        return steps

    def remaining(self) -> int:
        left = int(self.deadline - time.monotonic())
        if left <= 0:
            raise GateTimeout()
        return left

    def _next(self, label: str) -> Path:
        self._calls += 1
        directory = self.out_dir / f"{self._calls:03d}-{label}"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _script(self, directory: Path, args: Sequence[str], env: dict[str, str] | None = None) -> tuple[int, Path]:
        out_path = directory / "output.log"
        timeout = self.remaining()
        started = time.monotonic()
        try:
            code = run_streamed(
                ["bash", str(SCRIPTS_DIR / args[0]), *args[1:]],
                cwd=self.workspace,
                out_path=out_path,
                env=env,
                timeout=timeout,
            )
        finally:
            self.steps.append({"step": directory.name.split("-", 1)[-1], "sec": round(time.monotonic() - started)})
        if code == 124 and time.monotonic() >= self.deadline:
            raise GateTimeout()
        return code, out_path

    def autofix(self, files: Sequence[str]) -> None:
        for app in apps_of(files):
            self._script(self._next(f"autofix-{app}"), ["quality/check.sh", "autofix", app, *files_of(app, files)])

    def static(self, app: str) -> list[Finding]:
        directory = self._next(f"static-{app}")
        code, out_path = self._script(directory, ["quality/check.sh", "static", app, str(directory)])
        manifest = F.read_json(directory / f"static-{app}.json")
        if manifest is None:
            return [] if code == 0 else [Finding(app, "static", "", "", F.clean(tail(out_path, 20_000), tail=True))]
        return F.from_static_manifest(manifest)

    def tests(self, app: str, mode: str, files: Sequence[str] = (), *, coverage: Sequence[str] = ()) -> list[Finding]:
        """One test run; with `coverage`, the measured hits of exactly those files replace what was known."""
        directory = self._next(f"tests-{app}")
        env = {"TEST_COVERAGE": "1", "TEST_COVERAGE_INCLUDE": " ".join(coverage)} if coverage else {"TEST_COVERAGE": "0"}
        code, out_path = self._script(directory, ["quality/check.sh", "tests", app, str(directory), mode, *files], env)
        if coverage:
            measured = read_lcov(directory / f"coverage-{app}" / "lcov.info", app)
            known = self.coverage.setdefault(app, {})
            for file in coverage:
                if file in measured:
                    known[file] = measured[file]
                else:
                    known.pop(file, None)
        report = F.read_json(directory / f"tests-{app}.json")
        if report is None:
            if code == 0:
                return []  # nothing related to run
            return [Finding(app, "test", "", "(run)", F.clean(tail(out_path, 20_000), tail=True))]
        found = F.from_playwright_report(report, app) if app == "e2e" else F.from_test_report(app, report)
        if code != 0 and not found:
            # Red without a failing test: an unhandled error, a crashed worker.
            found = [Finding(app, "test", "", "(run)", F.clean(tail(out_path, 20_000), tail=True))]
        return found

    def diff_coverage(self, app: str) -> list[Finding]:
        directory = self._next(f"diff-coverage-{app}")
        lcov, result = directory / "lcov.info", directory / "diff-coverage.json"
        write_lcov(self.coverage.get(app, {}), lcov)
        env = {"DIFF_COVERAGE_LCOV": str(lcov), "DIFF_COVERAGE_JSON": str(result), "DIFF_COVERAGE_COMPARE_REF": self.compare_ref}
        code, out_path = self._script(directory, ["quality/diff-coverage-check.sh", app], env)
        report = F.read_json(result)
        if report is None:
            return [] if code == 0 else [Finding(app, "diff-coverage", "", "", F.clean(tail(out_path, 20_000), tail=True))]
        return F.from_diff_coverage(report)

    def specs_coverage(self) -> list[Finding]:
        directory = self._next("specs-coverage")
        code, out_path = self._script(directory, ["quality/specs_coverage_check.sh", "--json"])
        # stdout (the JSON line) and stderr (log lines) share the output file.
        for line in reversed(tail(out_path, 2_000_000).splitlines()):
            if line.startswith("{"):
                try:
                    return F.from_specs_coverage(json.loads(line))
                except json.JSONDecodeError:
                    break
        return [Finding("", "specs-coverage", "", "", F.clean(tail(out_path, 20_000), tail=True) or f"exit {code}")]

    def script_check(self, check: str) -> list[Finding]:
        directory = self._next(check)
        code, out_path = self._script(directory, [SCRIPT_CHECKS[check]])
        return [] if code == 0 else [Finding("", check, "", "", F.clean(tail(out_path, 20_000), tail=True))]
