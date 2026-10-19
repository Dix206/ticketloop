"""The hard gate: verify everything, hand only what is red to the fixer, re-check only that.

One loop for every job that changes code (implement, review-fix, resolve, and the local
rounds of pr-fix):

1. autofix: prettier --write and eslint --fix on the changed files, committed; formatting
   never costs a fixer round;
2. verify: the static checks of every touched app; the tests related to the change (module
   graph), once, with coverage where the project measures it; diff coverage and specs coverage
   where the project's gate checks name them. The tests of an app whose typecheck is red do
   not run: ts-jest would only report the same errors;
3. failing test files run once more without a change: what passes now is flaky;
4. one fixer call with every finding (the report goes into a file when it is large);
5. re-check: the static checks of the apps involved, the failed test files plus the tests
   related to what the fixer changed, the coverage of the files that fell short. No
   complete run at the end: CI on the PR is the complete check;
6. repeat until green, the round budget is spent, two rounds in a row left the same
   findings, or the wall-clock budget is gone.

Only flaky findings left at the end: green, with a note. What the checks are comes from the
project's configuration and the integration branch, not from the branch under work (see
checks.py).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from runner import checks, contracts
from runner import findings as F
from runner import project as P
from runner.agents import Agents, hit_rate_limit, scratch_dir
from runner.checks import Checker, GateTimeout
from runner.findings import Finding
from runner.shell import log, run
from runner.templates import prompt

# Up to this size the report goes into the prompt; beyond it into a file the fixer reads.
REPORT_INLINE_MAX = 40_000


@dataclass(frozen=True)
class GateSettings:
    fixer_model: str
    rounds: int = 4
    timeout_sec: int = 2 * 3600
    fixer_agent: str = "ticketloop-fixer"


@dataclass(frozen=True)
class Scope:
    """What the gate checks beyond the static checks and related tests of the change."""

    coverage: bool = True
    specs: bool = False
    e2e_files: tuple[str, ...] = ()


@dataclass
class GateResult:
    ok: bool
    kind: str = ""
    detail: str = ""
    rounds: list[dict[str, Any]] = field(default_factory=list)
    flaky: list[str] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        """What the supervisor shows: the time table and the flaky tests."""
        return {"rounds": self.rounds, "flaky": self.flaky}


class RateLimited(Exception):
    """The fixer's model refused for quota reasons: not the ticket's fault."""

    def __init__(self, output: str) -> None:
        super().__init__("rate limit")
        self.output = output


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


class FixLoop:
    """Findings in, fixer rounds and targeted re-checks until green or out of budget."""

    def __init__(
        self,
        *,
        checker: Checker,
        agents: Agents,
        workspace: Path,
        job_dir: Path,
        scope: Scope,
        agent: str,
        model: str | None,
        rounds: int,
        context: str,
    ) -> None:
        self.checker = checker
        self.agents = agents
        self.workspace = workspace
        self.job_dir = job_dir
        self.scope = scope
        self.agent = agent
        self.model = model
        self.rounds = rounds
        self.context = context
        self.timings: list[dict[str, Any]] = []
        # Apps whose diff coverage has not been measured green on the current state.
        self.coverage_open: set[str] = set()
        self.last: list[Finding] = []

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
        self.last = found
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

    # ── the loop ─────────────────────────────────────────────────────────────

    def record(self, entry: dict[str, Any], found: list[Finding]) -> None:
        entry = {**entry, "red": len(found), "flaky": sum(1 for f in found if f.flaky), "steps": self.checker.take_steps()}
        self.timings.append({key: round(value) if isinstance(value, float) else value for key, value in entry.items()})

    def run(self, found: list[Finding]) -> GateResult:
        history = [F.digest(found)]
        fix_round = 0
        previous_diff = ""
        stalled = False
        while found:
            stalled = len(history) >= 3 and history[-1] == history[-2] == history[-3]
            if fix_round >= self.rounds or stalled:
                break
            fix_round += 1
            before = head(self.workspace)
            started = time.monotonic()
            self._fix(found, fix_round, previous_diff)
            commit(self.workspace, f"fix(quality): gate round {fix_round}")
            fixed = time.monotonic()
            changed = changed_between(self.workspace, before)
            if changed:
                self.checker.autofix(changed)
                commit(self.workspace, f"style(quality): autofix after gate round {fix_round}")
                found = self.recheck(found, changed)
            else:
                log("gate: the fixer changed nothing; the findings stand")
            self.record({"round": fix_round, "fix_sec": fixed - started, "check_sec": time.monotonic() - fixed}, found)
            history.append(F.digest(found))
            previous_diff = ""
            if history[-1] == history[-2]:
                previous_diff = run(["git", "-C", str(self.workspace), "diff", before, "HEAD"], check=False).stdout
        return self.result(found, stalled=stalled)

    def _fix(self, found: list[Finding], fix_round: int, previous_diff: str) -> None:
        block = report_block(
            found,
            workspace=self.workspace,
            job_dir=self.job_dir,
            name=f"gate-round-{fix_round}.md",
            title=f"Gate findings before fix round {fix_round}",
        )
        previous = ""
        if previous_diff:
            previous = (
                "\nThe previous round changed the code like this and left the same findings red. "
                f"Take a different route:\n\n```diff\n{previous_diff[-20_000:]}\n```\n"
            )
        text = prompt(
            "fix",
            contract_rule=contracts.texts(P.active().contract).contract_rule,
            context=self.context,
            round=fix_round,
            rounds=self.rounds,
            count=len(found),
            summary=F.summary(found),
            report=block,
            previous=previous,
        )
        log(f"gate: fix round {fix_round}/{self.rounds}, {len(found)} finding(s)")
        result = self.agents.opencode(agent=self.agent, model=self.model, prompt=text, workspace=self.workspace)
        if hit_rate_limit(result):
            raise RateLimited(result.output[-2000:])

    def result(self, found: list[Finding], *, stalled: bool = False) -> GateResult:
        if all(f.flaky for f in found):
            flaky = [f.key for f in found]
            if flaky:
                log(f"gate: green with {len(flaky)} flaky finding(s) left")
            return GateResult(ok=True, rounds=self.timings, flaky=flaky)
        hard = [f for f in found if not f.flaky]
        reason = "two rounds in a row left the same findings" if stalled else f"{self.rounds} fix round(s) spent"
        detail = f"{len(hard)} finding(s) still red ({reason}):\n{F.summary(hard)}\n\n" + F.render_report(
            hard, title="Remaining findings", limit=15_000
        )
        return GateResult(
            ok=False,
            kind=hard[0].kind,
            detail=detail,
            rounds=self.timings,
            flaky=[f.key for f in found if f.flaky],
        )

    def timeout_result(self) -> GateResult:
        hard = [f for f in self.last if not f.flaky]
        detail = "Wall-clock budget of the gate spent." + (f" Last findings:\n{F.summary(hard)}" if hard else "")
        return GateResult(ok=False, kind="timeout", detail=detail, rounds=self.timings)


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


def run_gate(
    settings: GateSettings,
    workspace: Path,
    *,
    base: str,
    job_dir: Path,
    agents: Agents,
    context: str,
    e2e_files: tuple[str, ...] = (),
) -> GateResult:
    problem = preflight(workspace)
    if problem:
        return GateResult(ok=False, kind="infra", detail=problem)

    start_sha = merge_base(workspace, f"origin/{base}")
    # A journey run boots the whole stack; the journey ticket gets twice the budget.
    budget = settings.timeout_sec * (2 if e2e_files else 1)
    checker = Checker(workspace, job_dir / "gate", compare_ref=start_sha, deadline=time.monotonic() + budget)
    loop = FixLoop(
        checker=checker,
        agents=agents,
        workspace=workspace,
        job_dir=job_dir,
        scope=scope_for(base, e2e_files),
        agent=settings.fixer_agent,
        model=settings.fixer_model,
        rounds=settings.rounds,
        context=context,
    )
    try:
        started = time.monotonic()
        checker.autofix(loop.change())
        commit(workspace, "style(quality): gate autofix")
        found = loop.verify()
        loop.record({"round": 0, "check_sec": time.monotonic() - started}, found)
        result = loop.run(found)
    except GateTimeout:
        result = loop.timeout_result()
    except RateLimited as limited:
        return GateResult(ok=False, kind="rate-limit", detail=limited.output, rounds=loop.timings)
    if not result.ok and result.kind != "timeout":
        # Red because the stack died under the tests is infrastructure, not code.
        problem = preflight(workspace)
        if problem:
            return GateResult(ok=False, kind="infra", detail=problem, rounds=result.rounds)
    return result
