"""The hard gate's checks: verify everything, re-check only what was red and what the fixer touched.

The loop itself (fixer rounds, budgets, the no-progress rule) is a flow on the supervisor
(ticketloop/jobflows.py: `gate`, `pr-fix-recheck`). What runs here are its single passes:

1. autofix: prettier --write and eslint --fix on the changed files, committed; formatting
   never costs a fixer round;
2. verify: the static checks of every touched app (eslint only on the app's changed files, unless the change
   touches eslint's configuration; the others look at the whole app); the tests related to the change (module
   graph), once, with coverage where the project measures it; diff coverage and specs coverage
   where the project's gate checks name them. The tests of an app whose typecheck is red do
   not run: ts-jest would only report the same errors;
3. failing test files run once more without a change: what passes now is flaky;
4. re-check after a fixer round: the static checks of the apps involved, the failed test files
   plus the tests related to what the fixer touched, the coverage of the files that fell short.
   No complete run at the end: CI on the PR is the complete check.

The apps of one phase run side by side: their checks are independent (own output directory, own
report) and share the container's CPUs as the budget.

Only flaky findings left at the end: green, with a note (`verdict`). What the checks are comes
from the project's configuration and the integration branch, not from the branch under work
(see checks.py).
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

from runner import checks, services
from runner import findings as F
from runner import project as P
from runner.agents import scratch_dir
from runner.checks import Checker, GateTimeout
from runner.findings import Finding
from runner.shell import CommandError, log, run

# Up to this size the report goes into the prompt; beyond it into a file the fixer reads.
REPORT_INLINE_MAX = 40_000


# Ticket types that are maintenance work rather than spec work: specs coverage does not apply.
SPEC_FREE_TYPES = ("security", "refactor")


def _side_by_side(jobs: list[Callable[[], None]]) -> None:
    """Run independent checks at the same time.

    Every check is a subprocess, so the threads mostly wait; the apps of one pass are independent
    (own output directory, own report) and share the container's CPUs as their budget. A failure
    is raised only after every job ended, so a spent budget still leaves what the other apps found."""
    if len(jobs) <= 1:
        for job in jobs:
            job()
        return
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(job) for job in jobs]
        failure: Exception | None = None
        for future in futures:
            try:
                future.result()
            except Exception as error:  # noqa: BLE001 - the first failure wins; the others already ran
                failure = failure or error
        if failure is not None:
            raise failure


@dataclass(frozen=True)
class Scope:
    """What the gate checks beyond the static checks and related tests of the change."""

    coverage: bool = True
    specs: bool = False
    e2e_files: tuple[str, ...] = ()
    # Set: the tests follow only what changed since this commit (the refactoring of a branch whose
    # tickets passed their own gates); the static checks still look at the whole change.
    tests_since: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"coverage": self.coverage, "specs": self.specs, "e2e_files": list(self.e2e_files), "tests_since": self.tests_since}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Scope:
        return cls(
            coverage=bool(raw.get("coverage")),
            specs=bool(raw.get("specs")),
            e2e_files=tuple(raw.get("e2e_files") or ()),
            tests_since=str(raw.get("tests_since") or ""),
        )


@dataclass
class Plan:
    """One pass of checks."""

    static: set[str] = field(default_factory=set)
    # app → (mode, files, files whose coverage this run measures)
    tests: dict[str, tuple[str, list[str], list[str]]] = field(default_factory=dict)
    # app → what chose its test run, for the log and the trace.
    reasons: dict[str, str] = field(default_factory=dict)
    e2e: list[str] = field(default_factory=list)
    coverage: set[str] = field(default_factory=set)
    specs: bool = False
    scripts: set[str] = field(default_factory=set)


def preflight(workspace: Path, *, clear: bool = True) -> str | None:
    """Infra the gate needs. A failure here is `infra` (restart the run), never a code problem.

    `clear`: first remove what an agent started in the way of the services (services.clear_strangers);
    the postflight, which only asks whether the stack died, leaves the container as it is."""
    commands = [
        ["docker", "info"],
        ["pnpm", "--version"],
        ["git", "-C", str(workspace), "status", "--porcelain"],
    ]
    for cmd in commands:
        result = run(cmd, check=False, timeout=600)
        if result.returncode != 0:
            return f"{' '.join(cmd)}: {(result.stderr or result.stdout).strip()[-500:]}"
    # The tests expect the services on fixed names and ports. Each run has its own dockerd and
    # network namespace, so only what ran in this container can be in their way.
    up = services.up_command(workspace)
    if up is None:
        return None
    if clear:
        try:
            services.clear_strangers(workspace)
        except CommandError as error:
            return f"clearing the way for the test services: {str(error)[-500:]}"
    result = run(up, check=False, timeout=600)
    if result.returncode != 0:
        return f"{' '.join(up)}: {(result.stderr or result.stdout).strip()[-500:]}"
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
        # Apps whose tests were not run in full although the change can reach all of them: CI on the PR runs the rest.
        self.deferred: set[str] = set()
        # Checks a spent budget left unrun (the gate ends green with them noted: CI decides).
        self.unverified: list[str] = []

    # ── checks ───────────────────────────────────────────────────────────────

    def change(self) -> list[str]:
        """The ticket's change as it stands now."""
        return checks.changed_files(self.workspace, self.checker.compare_ref)

    def test_change(self) -> list[str]:
        """The change the tests follow: all of it, or only what changed since `scope.tests_since`."""
        if self.scope.tests_since:
            return checks.changed_files(self.workspace, self.scope.tests_since)
        return self.change()

    def _tests_for_wide_change(self, app: str, related: list[str]) -> tuple[str, list[str]]:
        """The run for a change that can reach every test of `app`, as the app is configured.

        `all`: the complete suite. Otherwise the tests reachable from the rest of the change plus the app's
        smoke files; the complete suite is the CI's on the PR (ADR-0006).
        """
        spec = P.active().app(app)
        if spec is not None and spec.suite_wide_tests == "all":
            return "all", []
        self.deferred.add(app)
        log(f"gate: {app}: the change can reach every test; running the related ones, CI on the PR runs the rest")
        return "related", sorted({*related, *(spec.suite_wide_smoke if spec is not None else ())})

    def verify(self) -> list[Finding]:
        """The full pass over the change."""
        files = self.change()
        test_files = self.test_change()
        plan = Plan(static=set(checks.apps_of(files)), specs=self.scope.specs, e2e=list(self.scope.e2e_files))
        project = P.active()
        for app in project.test_apps:
            related = checks.related_files(app, test_files)
            suite_wide = checks.is_suite_wide(app, test_files)
            if not (related or suite_wide):
                continue
            cover = checks.coverage_sources(app, test_files) if self.scope.coverage and app in project.coverage_apps else []
            mode, targets = self._tests_for_wide_change(app, related) if suite_wide else ("related", related)
            if mode == "related" and not targets:
                continue
            plan.tests[app] = (mode, targets, cover)
            plan.reasons[app] = (
                _wide_reason(mode, checks.suite_wide_files(app, test_files))
                if suite_wide
                else f"{len(related)} changed code file(s) and the tests that reach them"
            )
            if cover:
                plan.coverage.add(app)
        self.coverage_open = set(plan.coverage)
        return self.execute(plan, previous=[])

    def recheck_plan(self, previous: list[Finding], fixer_changed: list[str]) -> Plan:
        files = self.change()
        test_files = self.test_change()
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
                mode, wide = self._tests_for_wide_change(app, checks.related_files(app, test_files))
                targets = sorted(failed | set(wide) | set(cover))
                plan.reasons[app] = "the last run crashed" if crashed else _wide_reason(mode, checks.suite_wide_files(app, fixer_changed))
            else:
                mode, targets = "related", sorted(failed | set(checks.related_files(app, fixer_changed)) | set(cover))
                plan.reasons[app] = "re-check: the failed test files and the tests that reach what the fixer touched"
            if mode == "all":
                plan.tests[app] = ("all", [], cover)
            elif targets:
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
        change = self.change() if plan.static else []

        def static(app: str) -> None:
            found.extend(self.checker.static(app, change))

        _side_by_side([partial(static, app) for app in project.app_names if app in plan.static])
        types_red = {f.app for f in found if f.check == "typecheck"}
        planned = [f"{app} tests" for app in project.test_apps if app in plan.tests and app not in types_red]
        planned += ["journeys"] if plan.e2e else []
        planned += [f"{app} diff coverage" for app in project.coverage_apps if app in plan.coverage and app not in types_red]
        planned += ["specs coverage"] if plan.specs else []
        planned += sorted(plan.scripts)
        done: set[str] = set()
        try:
            self._run_the_rest(plan, previous, types_red, found, done)
        except GateTimeout:
            if any(not f.flaky for f in found):
                raise
            # Static checks green, the budget spent in the tests: what ran is green, CI on the PR runs the rest.
            self.unverified = [label for label in planned if label not in done]
            log(f"gate: budget spent; left to CI on the PR: {', '.join(self.unverified)}")
        return found

    def _run_the_rest(self, plan: Plan, previous: list[Finding], types_red: set[str], found: list[Finding], done: set[str]) -> None:
        """Everything after the static checks. Adds to `found` and `done` as it goes, so a spent budget loses nothing."""
        project = P.active()

        def tests(app: str) -> None:
            if app in types_red:
                # The tests would only report the type errors again; what was red stays red.
                found.extend([f for f in previous if f.app == app and f.check == "test"])
                return
            mode, files, cover = plan.tests[app]
            found.extend(self._classify(app, self.checker.tests(app, mode, files, coverage=cover, why=plan.reasons.get(app, ""))))
            done.add(f"{app} tests")

        _side_by_side([partial(tests, app) for app in project.test_apps if app in plan.tests])
        if plan.e2e:
            journeys = project.journeys_app
            found += self._classify(journeys, self.checker.tests(journeys, "files", plan.e2e, why="journey specs of the change"))
            done.add("journeys")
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
            done.add(f"{app} diff coverage")
        if plan.specs:
            found += self.checker.specs_coverage()
            done.add("specs coverage")
        for check in sorted(plan.scripts):
            found += self.checker.script_check(check)
            done.add(check)

    def _classify(self, app: str, found: list[Finding]) -> list[Finding]:
        """Re-run the failed files once, unchanged: a test that passes now is flaky."""
        files = sorted({f.file for f in found if f.check == "test" and f.file})
        if not files:
            return found
        log(f"gate: re-running {len(files)} failed {app} test file(s) unchanged to tell flakes apart")
        again = self.checker.tests(app, "files", files, why="the failed files again, unchanged, to tell flakes apart")
        still = {f.key for f in again}
        first = {f.key for f in found}
        result = [replace(f, flaky=f.key not in still) if f.file in files else f for f in found]
        # Failed only in the re-run: just as flaky.
        result += [replace(f, flaky=True) for f in again if f.key not in first and f.file]
        return result


def _wide_reason(mode: str, triggers: list[str]) -> str:
    """Why a change ran more than the related tests (or would have): the files that can reach every test."""
    named = ", ".join(triggers[:3]) + (f" and {len(triggers) - 3} more" if len(triggers) > 3 else "")
    if mode == "all":
        return f"the whole suite: {named} can reach every test"
    return f"related tests only: {named} can reach every test, the rest is CI's on the PR"


def scope_for(base: str, e2e_files: tuple[str, ...] = (), ticket_type: str = "") -> Scope:
    """What the task gate checks besides static checks and related tests, from the project's gate checks.

    The epic's specs land on epic/<slug> up front, so its scenarios are only all covered once its
    last ticket is in: task branches skip specs coverage; the epic end and every standalone
    ticket run it, except maintenance tickets (a security finding implements no scenario).
    """
    checks_ = P.active().gate_checks
    return Scope(
        coverage="diff-coverage" in checks_,
        specs="specs-coverage" in checks_ and not base.startswith("epic/") and ticket_type not in SPEC_FREE_TYPES,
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
