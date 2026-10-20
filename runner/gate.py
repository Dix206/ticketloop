"""The hard gate's checks: verify everything, re-check only what was red and what the fixer touched.

The loop itself (fixer rounds, budgets, the no-progress rule) is a flow on the supervisor
(ticketloop/jobflows.py: `gate`, `pr-fix-recheck`). What runs here are its single passes:

1. autofix: prettier --write and eslint --fix on the changed files, committed; formatting
   never costs a fixer round;
2. verify: the static checks of every touched app; the tests related to the change (module
   graph), once, with coverage where the project measures it; diff coverage and specs coverage
   where the project's gate checks name them. The tests of an app whose typecheck is red do
   not run: ts-jest would only report the same errors;
3. failing test files run once more without a change: what passes now is flaky;
4. re-check after a fixer round: the static checks of the apps involved, the failed test files
   plus the tests related to what the fixer changed, the coverage of the files that fell short.
   No complete run at the end: CI on the PR is the complete check.

Only flaky findings left at the end: green, with a note (`verdict`). What the checks are comes
from the project's configuration and the integration branch, not from the branch under work
(see checks.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from runner import checks
from runner import findings as F
from runner import project as P
from runner.agents import scratch_dir
from runner.checks import Checker
from runner.findings import Finding
from runner.shell import log, run

# Up to this size the report goes into the prompt; beyond it into a file the fixer reads.
REPORT_INLINE_MAX = 40_000


@dataclass(frozen=True)
class Scope:
    """What the gate checks beyond the static checks and related tests of the change."""

    coverage: bool = True
    specs: bool = False
    e2e_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"coverage": self.coverage, "specs": self.specs, "e2e_files": list(self.e2e_files)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Scope:
        return cls(coverage=bool(raw.get("coverage")), specs=bool(raw.get("specs")), e2e_files=tuple(raw.get("e2e_files") or ()))


@dataclass
class Plan:
    """One pass of checks."""

    static: set[str] = field(default_factory=set)
    # app → (mode, files, files whose coverage this run measures)
    tests: dict[str, tuple[str, list[str], list[str]]] = field(default_factory=dict)
    e2e: list[str] = field(default_factory=list)
    coverage: set[str] = field(default_factory=set)
    specs: bool = False
    scripts: set[str] = field(default_factory=set)


def preflight(workspace: Path) -> str | None:
    """Infra the gate needs. A failure here is `infra` (restart the run), never a code problem."""
    project = P.active()
    commands = [
        ["docker", "info"],
        ["pnpm", "--version"],
        ["git", "-C", str(workspace), "status", "--porcelain"],
    ]
    if project.services_compose:
        # The tests expect the services of this file on fixed ports. Each run has its own
        # dockerd and network namespace, so the fixed names and ports never collide.
        commands.append(["docker", "compose", "-f", str(workspace / project.services_compose), "up", "-d", "--wait", *project.services_up])
    for cmd in commands:
        result = run(cmd, check=False, timeout=600)
        if result.returncode != 0:
            return f"{' '.join(cmd)}: {(result.stderr or result.stdout).strip()[-500:]}"
    return None


def commit(workspace: Path, message: str) -> bool:
    run(["git", "-C", str(workspace), "add", "-A"])
    if not run(["git", "-C", str(workspace), "status", "--porcelain"]).stdout.strip():
        return False
    run(["git", "-C", str(workspace), "commit", "--quiet", "-m", message])
    return True


def head(workspace: Path) -> str:
    return run(["git", "-C", str(workspace), "rev-parse", "HEAD"]).stdout.strip()


def merge_base(workspace: Path, ref: str) -> str:
    return run(["git", "-C", str(workspace), "merge-base", "HEAD", ref]).stdout.strip()


def changed_between(workspace: Path, before: str) -> list[str]:
    return checks.changed_files(workspace, before)


def report_block(findings: list[Finding], *, workspace: Path, job_dir: Path, name: str, title: str) -> str:
    """The findings report for a prompt: inline when small, else a file the agent reads."""
    report = F.render_report(findings, title=title)
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / name).write_text(report, encoding="utf-8")
    if len(report) <= REPORT_INLINE_MAX:
        return report
    path = scratch_dir(workspace) / name
    path.write_text(report, encoding="utf-8")
    return f"The full report with every message is in `{path}`. Read it completely before you change anything."


class Checks:
    """One pass of checks over the change: the full verify, or the targeted re-check after a fixer round.

    `coverage_open`: apps whose diff coverage has not been measured green on the current state;
    the supervisor keeps it between passes.
    """

    def __init__(self, *, checker: Checker, workspace: Path, scope: Scope, coverage_open: set[str] | None = None) -> None:
        self.checker = checker
        self.workspace = workspace
        self.scope = scope
        self.coverage_open: set[str] = set(coverage_open or ())

    # ── checks ───────────────────────────────────────────────────────────────

    def change(self) -> list[str]:
        """The ticket's change as it stands now."""
        return checks.changed_files(self.workspace, self.checker.compare_ref)

    def verify(self) -> list[Finding]:
        """The full pass over the change."""
        files = self.change()
        plan = Plan(static=set(checks.apps_of(files)), specs=self.scope.specs, e2e=list(self.scope.e2e_files))
        project = P.active()
        for app in project.test_apps:
            related = checks.related_files(app, files)
            suite_wide = checks.is_suite_wide(app, files)
            if not (related or suite_wide):
                continue
            cover = checks.coverage_sources(app, files) if self.scope.coverage and app in project.coverage_apps else []
            plan.tests[app] = ("all", [], cover) if suite_wide else ("related", related, cover)
            if cover:
                plan.coverage.add(app)
        self.coverage_open = set(plan.coverage)
        return self.execute(plan, previous=[])

    def recheck_plan(self, previous: list[Finding], fixer_changed: list[str]) -> Plan:
        files = self.change()
        project = P.active()
        plan = Plan(
            static={f.app for f in previous if (F.is_static(f.check) or f.check == "static") and f.app}
            | set(checks.apps_of(fixer_changed)),
            specs=(self.scope.specs and bool(fixer_changed)) or any(f.check == "specs-coverage" for f in previous),
            scripts={f.check for f in previous if project.script(f.check) is not None},
        )
        for app in project.test_apps:
            failed = {f.file for f in previous if f.app == app and f.check == "test" and f.file}
            crashed = any(f.app == app and f.check == "test" and not f.file for f in previous)
            cover: list[str] = []
            if self.scope.coverage and app in project.coverage_apps:
                sources = set(checks.coverage_sources(app, files))
                short = {f.file for f in previous if f.app == app and f.check == "diff-coverage" and f.file}
                whole = any(f.app == app and f.check == "diff-coverage" and not f.file for f in previous)
                wanted = sources if whole else short | set(checks.coverage_sources(app, fixer_changed))
                cover = sorted(wanted & sources)
            if crashed or checks.is_suite_wide(app, fixer_changed):
                plan.tests[app] = ("all", [], cover)
            else:
                targets = sorted(failed | set(checks.related_files(app, fixer_changed)) | set(cover))
                if targets:
                    plan.tests[app] = ("related", targets, cover)
            if cover:
                self.coverage_open.add(app)
            if app in self.coverage_open or any(f.app == app and f.check == "diff-coverage" for f in previous):
                plan.coverage.add(app)
        if self.scope.e2e_files:
            journeys = [f for f in previous if f.app == project.journeys_app and f.check == "test"]
            if any(not f.file for f in journeys):
                plan.e2e = list(self.scope.e2e_files)
            else:
                plan.e2e = sorted({f.file for f in journeys})
        return plan

    def recheck(self, previous: list[Finding], fixer_changed: list[str]) -> list[Finding]:
        return self.execute(self.recheck_plan(previous, fixer_changed), previous=previous)

    def execute(self, plan: Plan, *, previous: list[Finding]) -> list[Finding]:
        project = P.active()
        found: list[Finding] = []
        for app in project.app_names:
            if app in plan.static:
                found += self.checker.static(app)
        types_red = {f.app for f in found if f.check == "typecheck"}
        for app in project.test_apps:
            if app not in plan.tests:
                continue
            if app in types_red:
                # The tests would only report the type errors again; what was red stays red.
                found += [f for f in previous if f.app == app and f.check == "test"]
                continue
            mode, files, cover = plan.tests[app]
            found += self._classify(app, self.checker.tests(app, mode, files, coverage=cover))
        if plan.e2e:
            journeys = project.journeys_app
            found += self._classify(journeys, self.checker.tests(journeys, "files", plan.e2e))
        for app in project.coverage_apps:
            if app not in plan.coverage:
                continue
            if app in types_red or any(f.app == app and f.check == "test" for f in found):
                # A red run measures too little: keep what was known until the tests are green.
                found += [f for f in previous if f.app == app and f.check == "diff-coverage"]
                continue
            coverage = self.checker.diff_coverage(app)
            if not coverage:
                self.coverage_open.discard(app)
            found += coverage
        if plan.specs:
            found += self.checker.specs_coverage()
        for check in sorted(plan.scripts):
            found += self.checker.script_check(check)
        return found

    def _classify(self, app: str, found: list[Finding]) -> list[Finding]:
        """Re-run the failed files once, unchanged: a test that passes now is flaky."""
        files = sorted({f.file for f in found if f.check == "test" and f.file})
        if not files:
            return found
        log(f"gate: re-running {len(files)} failed {app} test file(s) unchanged to tell flakes apart")
        again = self.checker.tests(app, "files", files)
        still = {f.key for f in again}
        first = {f.key for f in found}
        result = [replace(f, flaky=f.key not in still) if f.file in files else f for f in found]
        # Failed only in the re-run: just as flaky.
        result += [replace(f, flaky=True) for f in again if f.key not in first and f.file]
        return result


def scope_for(base: str, e2e_files: tuple[str, ...] = ()) -> Scope:
    """What the task gate checks besides static checks and related tests, from the project's gate checks.

    The epic's specs land on epic/<slug> up front, so its scenarios are only all covered once its
    last ticket is in: task branches skip specs coverage; the epic end and every standalone
    ticket run it.
    """
    checks_ = P.active().gate_checks
    return Scope(
        coverage="diff-coverage" in checks_,
        specs="specs-coverage" in checks_ and not base.startswith("epic/"),
        e2e_files=e2e_files,
    )


def verdict(found: list[Finding], *, stalled: bool, rounds: int) -> dict[str, Any]:
    """How a gate ends once no further round runs: green (only flaky left) or red with what is left."""
    if all(f.flaky for f in found):
        flaky = [f.key for f in found]
        if flaky:
            log(f"gate: green with {len(flaky)} flaky finding(s) left")
        return {"ok": True, "kind": "", "detail": "", "flaky": flaky}
    hard = [f for f in found if not f.flaky]
    reason = "two rounds in a row left the same findings" if stalled else f"{rounds} fix round(s) spent"
    detail = f"{len(hard)} finding(s) still red ({reason}):\n{F.summary(hard)}\n\n" + F.render_report(
        hard, title="Remaining findings", limit=15_000
    )
    return {"ok": False, "kind": hard[0].kind, "detail": detail, "flaky": [f.key for f in found if f.flaky]}


def timeout_verdict(last: list[Finding]) -> dict[str, Any]:
    """The wall-clock budget ran out; `last`: the findings of the last complete pass."""
    hard = [f for f in last if not f.flaky]
    detail = "Wall-clock budget of the gate spent." + (f" Last findings:\n{F.summary(hard)}" if hard else "")
    return {"ok": False, "kind": "timeout", "detail": detail, "flaky": []}
