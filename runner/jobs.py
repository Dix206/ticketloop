"""What one job does inside its run container, start to finish.

The supervisor hands over `/job/context.json` (everything the job needs from GitHub; the
container has no GitHub access) and reads `/job/result.json` afterwards. Commits stay in
`/vol/work`; the supervisor takes them out as a git bundle and pushes them itself.

Container layout:
  /mirror     read-only: the supervisor's trusted clone (origin/* = GitHub as of its last fetch)
  /vol        the container's own volume, removed with it: the pnpm store (entrypoint.sh copies it
              in from the image) and the workspaces. Store and workspace must share one real
              filesystem: on the image's overlay every hardlink copies, and install takes 20 min.
  /vol/work   this job's workspace, cloned from /mirror
  /job        read-write, on the host: context.json, result.json, agent and gate output, evidence/
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from runner import ci, gate
from runner import findings as F
from runner.agents import Agents, hit_rate_limit, last_json_block
from runner.checks import SCRIPT_CHECKS, TEST_APPS, Checker, GateTimeout
from runner.findings import Finding
from runner.shell import CommandError, log, run
from runner.templates import prompt

MIRROR = Path("/mirror")
WORK = Path("/vol/work")
JOB_DIR = Path("/job")
# A second checkout of develop, for telling pre-existing CI failures apart (pr-fix).
DEVELOP_TREE = Path("/vol/develop")
APPS = ("backend", "web-app", "payload-cms", "e2e", "keycloak")
# Run containers are slower than CI: test timeouts scale, global coverage thresholds (only
# meaningful for a complete run) are off; the gate measures diff coverage itself.
TEST_ENV = {"COVERAGE_THRESHOLDS": "off"}

TYPE_INSTRUCTIONS = {
    "impl": (
        "Implement exactly these scenarios, test each one at the level `AGENTS.md` and the app guide prescribe, "
        "and put a `// Covers: REQ-…` line on the test that proves it. Scenarios listed as proven by the epic's "
        "journey are implemented here too, but need no test of their own."
    ),
    "journey": (
        "Use the `journey` skill: write the epic's journeys exactly as the journey list says and implement the "
        "page objects and seed helpers they call, until they pass. No production code."
    ),
    "fix": "Reproduce the defect with a failing test first, then fix it. Cover the affected scenarios.",
}

# What the reviewer judges per ticket type (ADR-0045). Every scenario has exactly one proof:
# a unit or integration test in its impl ticket, or the epic's journey (an impl ticket's
# `e2e-reqs`). The journey ticket is the epic's last and the only one that runs Playwright.
REVIEW_CRITERIA = {
    "impl": (
        "This ticket implements the REQ-IDs. For each scenario: is it implemented, and is there a unit or "
        "integration test that asserts the scenario's GIVEN/WHEN/THEN (not the implementation shape), with a "
        "`// Covers:` annotation on it? Scenarios named as proven by the epic's journey are judged only on being "
        "implemented: the journey ticket proves them after the last implementation ticket, so a missing test for "
        "them is not a finding. Playwright journeys do not run in this ticket and are no proof here."
    ),
    "journey": (
        "This ticket writes the epic's Playwright journeys and implements the page objects and seed helpers they "
        "call; every implementation ticket is merged and the journeys ran green in the gate. The REQ-IDs are the "
        "scenarios the journeys prove end to end. Every other scenario of the epic is proven by a unit or "
        "integration test in its own ticket and is never a finding here, however detailed its THEN lines are. "
        "Judge against the epic's journey list (below the issue text) and `specs/**`, not against the app. "
        "Findings: (1) a journey of the list missing, or its steps not following the list; (2) a step or "
        "assertion that neither the list nor a REQ-ID asks for, in particular layout, styling, sizes or positions; "
        "(3) a THEN line of a REQ-ID not asserted, or asserted against something else. A THEN line about "
        "appearance (order, placement such as 'below' or 'directly above', style, button or link) counts as "
        "asserted once the journey finds the named element by its visible text and sees it; never demand its "
        "role, position or style, a component test owns those; (4) a page-object or seed "
        "method that does not do what its name says: it skips the UI, asserts nothing, returns a constant, or "
        "checks more or less than its name promises; (5) a `TODO [journey]` stub left, or production code changed "
        "in `apps/backend`, `apps/web-app` or `apps/payload-cms`. Do not demand unit tests for page objects."
    ),
    "fix": (
        "This ticket fixes a defect. Is there a test that reproduces the defect and now passes, and are the named "
        "scenarios still asserted (`// Covers:`)?"
    ),
}


@dataclass
class Result:
    """What the supervisor reads back. `kind` names the failure; `ok` with commits means: push."""

    ok: bool
    kind: str = ""
    detail: str = ""
    commits: int = 0
    gate_ok: bool = True
    verdict: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Job:
    kind: str
    run_id: str
    repo: str
    develop: str
    settings: dict[str, Any]
    inputs: dict[str, Any]
    work: Path = WORK
    job_dir: Path = JOB_DIR

    @property
    def agents(self) -> Agents:
        return Agents(
            job_dir=self.job_dir,
            claude_model=self.settings["claude_model"],
            timeout_sec=int(self.settings["agent_timeout_sec"]),
        )

    @property
    def gate_settings(self) -> gate.GateSettings:
        return gate.GateSettings(
            fixer_model=self.settings["fixer_model"],
            rounds=int(self.settings.get("gate_rounds", 4)),
            timeout_sec=int(self.settings.get("gate_timeout_sec", 2 * 3600)),
        )


def load(path: Path) -> Job:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Job(
        kind=data["kind"],
        run_id=data["run_id"],
        repo=data["repo"],
        develop=data["develop"],
        settings=data["settings"],
        inputs=data["inputs"],
    )


def write_result(result: Result, path: Path = JOB_DIR / "result.json") -> None:
    path.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")


# ── workspace ────────────────────────────────────────────────────────────────


def git(*args: str, check: bool = True) -> str:
    return run(["git", "-C", str(WORK), *args], check=check).stdout.strip()


# Seconds spent in prepare() during this job, by phase; execute() reports them in the result.
PREPARE_SEC: dict[str, float] = {}


def _took(phase: str, started: float) -> None:
    PREPARE_SEC[phase] = PREPARE_SEC.get(phase, 0.0) + time.monotonic() - started


def prepare(job: Job, *, branch: str | None, start: str, install: bool = True) -> None:
    """Fresh /vol/work at `start` (e.g. origin/epic/x). With `branch`, (re)create that local branch there."""
    started = time.monotonic()
    run(["rm", "-rf", "--", str(WORK)])
    run(["git", "clone", "--quiet", "--no-checkout", str(MIRROR), str(WORK)])
    git("config", "remote.origin.fetch", "+refs/remotes/origin/*:refs/remotes/origin/*")
    git("fetch", "--quiet", "--prune", "origin")
    if branch is None:
        git("checkout", "--quiet", "--detach", start)
    else:
        git("checkout", "--quiet", "-B", branch, start)
    _copy_env_files(WORK)
    _took("clone", started)
    if install:
        started = time.monotonic()
        install_dependencies(WORK)
        _took("install", started)


def _copy_env_files(root: Path) -> None:
    """The trusted clone's untracked env files (e.g. `.env.e2e`), as on a developer machine."""
    for app in APPS:
        for source in (MIRROR / "apps" / app).glob(".env*"):
            if source.is_file() and source.name != ".env.example":
                run(["cp", "--", str(source), str(root / "apps" / app / source.name)])


def install_dependencies(root: Path, apps: Iterable[str] = APPS) -> None:
    for app in apps:
        app_dir = root / "apps" / app / F.APP_SUBDIRS.get(app, "")
        if (app_dir / "pnpm-lock.yaml").is_file():
            log(f"pnpm install in apps/{app}/{F.APP_SUBDIRS.get(app, '')}".rstrip("/"))
            # --prefer-offline: the image carries a pnpm store fetched from develop's lockfiles.
            run(["pnpm", "install", "--frozen-lockfile", "--prefer-offline"], cwd=app_dir)


def commit_all(message: str) -> bool:
    git("add", "-A")
    if not git("status", "--porcelain"):
        return False
    git("commit", "-m", message)
    return True


def commits_ahead(base_ref: str) -> int:
    return int(git("rev-list", "--count", f"{base_ref}..HEAD"))


def merge(ref: str) -> bool:
    """`git merge ref`; False (merge left in progress) on a conflict."""
    return run(["git", "-C", str(WORK), "merge", "--no-edit", ref], check=False).returncode == 0


def abort_merge() -> None:
    run(["git", "-C", str(WORK), "merge", "--abort"], check=False)


def _section(body: str, heading: str) -> str:
    match = re.search(rf"^##\s+{heading}\s*$(.*?)(?=^##\s|\Z)", body or "", re.MULTILINE | re.DOTALL)
    return match.group(1).strip() if match else ""


# ── jobs ─────────────────────────────────────────────────────────────────────


def implement(job: Job) -> Result:
    i = job.inputs
    base, branch = i["base"], i["branch"]
    prepare(job, branch=branch, start=f"origin/{base}")
    started = time.monotonic()
    agent = job.agents.opencode(
        agent=job.settings["implementer_agent"], prompt=_implement_prompt(job), workspace=job.work
    )
    agent_sec = round(time.monotonic() - started)
    commit_all(f"feat: {i['title']} (#{i['issue']})")
    if commits_ahead(f"origin/{base}") == 0:
        if hit_rate_limit(agent):
            return Result(ok=False, kind="rate-limit", detail=agent.output[-2000:])
        kind = "infra" if agent.exit_code != 0 else "empty"
        return Result(ok=False, kind=kind, detail=agent.output[-4000:])
    journey = i["type"] == "journey"
    result = gate.run_gate(
        job.gate_settings,
        job.work,
        base=base,
        job_dir=job.job_dir,
        agents=job.agents,
        context=f"Ticket #{i['issue']} ({i['type']}): {i['title']}. Branch `{branch}`, base `{base}`, "
        f"REQ-IDs: {', '.join(i['reqs']) or '(none)'}.",
        e2e_files=_epic_journeys(job.develop) if journey else (),
    )
    return _from_gate(result, base, agent_sec)


def _implement_prompt(job: Job) -> str:
    i = job.inputs
    epic_line = "- No epic: this ticket goes straight to develop."
    if i.get("epic_branch"):
        epic_line = (
            f"- Epic branch: `{i['epic_branch']}`"
            + (f" (epic #{i['epic_number']})" if i.get("epic_number") else "")
            + f"\n\nThe epic's journey list (`## Journeys`):\n\n{_section(i.get('epic_body', ''), 'Journeys') or '(none)'}\n"
        )
    e2e_note = (
        "this ticket is the exception: run the epic's journeys with RUN_E2E_TESTS=1"
        if i["type"] == "journey"
        else "RUN_E2E_TESTS=0; journeys run only at the end of the epic"
    )
    return prompt(
        "implement",
        repo=job.repo,
        issue=i["issue"],
        type=i["type"],
        reqs=_reqs_line(i["reqs"], i.get("e2e_reqs") or []),
        branch=i["branch"],
        base=i["base"],
        epic_line=epic_line,
        title=i["title"],
        body=i.get("body") or "",
        type_instruction=TYPE_INSTRUCTIONS[i["type"]],
        e2e_note=e2e_note,
    )


def _reqs_line(reqs: list[str], e2e_reqs: list[str]) -> str:
    line = ", ".join(reqs)
    if e2e_reqs:
        line += f"{'. ' if line else ''}Proven by the epic's journey (implement, no test of their own): {', '.join(e2e_reqs)}"
    return line or "(none listed)"


def _epic_journeys(develop: str) -> tuple[str, ...]:
    """Journey files the epic touched (this run's commits included), repo-relative."""
    changed = git("diff", "--name-only", f"origin/{develop}...HEAD")
    return tuple(
        name
        for name in changed.splitlines()
        if name.startswith("apps/e2e/tests/journeys/") and name.endswith(".spec.ts")
    )


def _from_gate(result: gate.GateResult, base: str, agent_sec: int) -> Result:
    extra = {"gate": result.report(), "agent_sec": agent_sec}
    if not result.ok:
        return Result(ok=False, kind=result.kind, detail=result.detail, commits=commits_ahead(f"origin/{base}"), extra=extra)
    return Result(ok=True, commits=commits_ahead(f"origin/{base}"), extra=extra)


def review(job: Job) -> Result:
    i = job.inputs
    prepare(job, branch=None, start=i["sha"], install=False)
    for _ in range(2):
        output = job.agents.opencode(
            agent=job.settings["reviewer_agent"],
            prompt=prompt(
                "review",
                repo=job.repo,
                pr=i["pr"],
                head=i["head"],
                sha=i["sha"],
                base=i["base"],
                issue=i["issue"],
                type=i.get("type") or "impl",
                criteria=REVIEW_CRITERIA.get(i.get("type") or "impl", REVIEW_CRITERIA["impl"]),
                reqs=i["reqs"],
                issue_text=i["issue_text"],
                pr_text=i["pr_text"],
            ),
            workspace=job.work,
            read_only=True,
        ).output
        verdict = last_json_block(output)
        if verdict and verdict.get("verdict") in ("pass", "fail"):
            return Result(ok=True, verdict=verdict)
    return Result(ok=False, kind="no-verdict", detail="Reviewer lieferte zweimal kein auswertbares Urteil")


def review_fix(job: Job) -> Result:
    i = job.inputs
    head, base = i["head"], i["base"]
    prepare(job, branch=head, start=f"origin/{head}")
    started = time.monotonic()
    job.agents.opencode(
        agent=job.settings["implementer_agent"],
        prompt=prompt(
            "review-fix",
            repo=job.repo,
            pr=i["pr"],
            issue=i["issue"],
            branch=head,
            base=base,
            reqs=i["reqs"],
            findings=i["findings"],
        ),
        workspace=job.work,
    )
    agent_sec = round(time.monotonic() - started)
    commit_all(f"fix: address review findings (#{i['issue']})")
    result = gate.run_gate(
        job.gate_settings,
        job.work,
        base=base,
        job_dir=job.job_dir,
        agents=job.agents,
        context=f"Review fix on PR #{i['pr']} (ticket #{i['issue']}): branch `{head}`, base `{base}`, REQ-IDs: {i['reqs']}.",
    )
    return _from_gate(result, base, agent_sec)


def resolve(job: Job) -> Result:
    i = job.inputs
    head, base = i["head"], i["base"]
    prepare(job, branch=head, start=f"origin/{head}")
    agent_sec = 0
    if not merge(f"origin/{base}"):
        conflicts = git("diff", "--name-only", "--diff-filter=U")
        started = time.monotonic()
        job.agents.opencode(
            agent=job.settings["resolver_agent"],
            prompt=prompt(
                "resolve",
                branch=head,
                pr=i["pr"],
                issue=i["issue"],
                base=base,
                conflicts="\n".join(f"- `{name}`" for name in conflicts.splitlines()),
            ),
            workspace=job.work,
        )
        agent_sec = round(time.monotonic() - started)
        problem = _merge_problem(base)
        if problem:
            return Result(ok=False, kind="unresolved", detail=problem)
    result = gate.run_gate(
        job.gate_settings,
        job.work,
        base=base,
        job_dir=job.job_dir,
        agents=job.agents,
        context=f"PR #{i['pr']} after merging `{base}` into `{head}` (conflicts resolved).",
    )
    return _from_gate(result, base, agent_sec)


def _merge_problem(base: str) -> str | None:
    if run(["git", "-C", str(WORK), "rev-parse", "-q", "--verify", "MERGE_HEAD"], check=False).returncode == 0:
        return "Merge nicht abgeschlossen"
    markers = run(["git", "-C", str(WORK), "grep", "-l", "-E", "^(<<<<<<<|>>>>>>>) "], check=False).stdout.strip()
    if markers:
        return f"Konfliktmarker übrig in {markers}"
    lost = git("log", "--oneline", f"origin/{base}", "^HEAD")
    if lost:
        return f"Commits von `{base}` fehlen nach dem Merge:\n{lost}"
    return None


def sync(job: Job) -> Result:
    """Merge develop into the epic branch. `conflict` if it does not merge cleanly."""
    branch = job.inputs["branch"]
    prepare(job, branch=branch, start=f"origin/{branch}", install=False)
    if not merge(f"origin/{job.develop}"):
        abort_merge()
        return Result(ok=False, kind="conflict")
    return Result(ok=True, commits=commits_ahead(f"origin/{branch}"))


def branch_review(job: Job) -> Result:
    """Merge develop in, then the refactoring pass over the branch's diff (epic end, standalone ticket)."""
    i = job.inputs
    branch = i["branch"]
    prepare(job, branch=branch, start=f"origin/{branch}")
    if not merge(f"origin/{job.develop}"):
        abort_merge()
        return Result(ok=False, kind="conflict")
    agent = job.agents.claude(
        prompt=prompt("branch-review", branch=branch, base=job.develop, subject=i["subject"], slug=i["slug"]),
        workspace=job.work,
    )
    if agent.exit_code != 0:
        # An agent that never ran (e.g. 401 invalid token) must not pass as "branch-review done".
        if hit_rate_limit(agent):
            return Result(ok=False, kind="rate-limit", detail=agent.output[-2000:])
        return Result(ok=False, kind="infra", detail=agent.output[-4000:])
    commit_all(f"refactor({i['slug']}): branch-review")
    return Result(ok=True, commits=commits_ahead(f"origin/{branch}"))


def pr_fix(job: Job) -> Result:
    """Red CI on a PR into develop: fix exactly what failed, re-check that locally, then hand back.

    The CI is the judge here, so the state is pushed whatever the local re-check says. Two
    rounds that start from the same findings, or a finding develop has too, end the loop.
    """
    i = job.inputs
    branch, base = i["branch"], i.get("base") or job.develop
    red = ci.findings(job.job_dir / "ci")
    extra: dict[str, Any] = {"digest": F.digest(red), "findings": len(red)}
    history = [str(value) for value in i.get("history") or []]
    if len(history) >= 2 and history[-1] == history[-2] == extra["digest"]:
        # Decided before the checkout: no clone, no install for a round that will not run.
        return Result(ok=False, kind="no-progress", detail=f"Two fix rounds in a row left these red:\n{F.summary(red)}", extra=extra)

    prepare(job, branch=branch, start=f"origin/{branch}")
    problem = gate.preflight(job.work)
    if problem:
        return Result(ok=False, kind="infra", detail=problem, extra=extra)
    settings = job.gate_settings
    deadline = time.monotonic() + settings.timeout_sec
    try:
        on_develop = _preexisting(job, red, deadline)
    except GateTimeout:
        return Result(ok=False, kind="timeout", detail="Budget spent while checking develop for the same failures.", extra=extra)
    if on_develop:
        return Result(ok=False, kind="preexisting", detail=F.summary(on_develop), extra=extra)

    before = gate.head(job.work)
    started = time.monotonic()
    previous = ""
    if history and history[-1] == extra["digest"] and i.get("previous_diff"):
        previous = (
            "\nThe previous round tried this and left the same findings red. Take a different route:\n\n"
            f"```diff\n{str(i['previous_diff'])[-20_000:]}\n```\n"
        )
    agent = job.agents.opencode(
        agent=job.settings["implementer_agent"],
        prompt=prompt(
            "pr-fix",
            repo=job.repo,
            pr=i["pr"],
            branch=branch,
            base=base,
            round=i["round"],
            red=", ".join(i["red"]),
            count=len(red),
            summary=F.summary(red),
            report=gate.report_block(
                red,
                workspace=job.work,
                job_dir=job.job_dir,
                name=f"pr-fix-round-{i['round']}.md",
                title=f"Red CI checks on PR #{i['pr']}",
            ),
            previous=previous,
        ),
        workspace=job.work,
    )
    commit_all(f"fix({branch.split('/', 1)[-1]}): red checks round {i['round']}")
    if commits_ahead(f"origin/{branch}") == 0:
        if hit_rate_limit(agent):
            return Result(ok=False, kind="rate-limit", detail=agent.output[-2000:], extra=extra)
        return Result(ok=False, kind="empty", extra=extra)

    fixed = time.monotonic()
    checker = Checker(job.work, job.job_dir / "gate", compare_ref=gate.merge_base(job.work, f"origin/{base}"), deadline=deadline)
    loop = gate.FixLoop(
        checker=checker,
        agents=job.agents,
        workspace=job.work,
        job_dir=job.job_dir,
        scope=gate.Scope(coverage=False),
        agent="fixer",
        model=settings.fixer_model,
        rounds=int(job.settings.get("pr_fix_local_rounds", 2)),
        context=f"Local re-check after fixing red CI on PR #{i['pr']} (`{branch}` → `{base}`).",
    )
    try:
        changed = gate.changed_between(job.work, before)
        checker.autofix(changed)
        gate.commit(job.work, "style(quality): autofix after PR fix")
        local = loop.recheck(ci.to_local(red), changed)
        loop.record({"round": 0, "fix_sec": fixed - started, "check_sec": time.monotonic() - fixed}, local)
        result = loop.run(local)
    except GateTimeout:
        result = loop.timeout_result()
    except gate.RateLimited:
        result = gate.GateResult(ok=False, kind="rate-limit", rounds=loop.timings)
    extra["gate"] = result.report()
    # Pushed whatever the local re-check says: CI on the PR judges.
    return Result(ok=True, commits=commits_ahead(f"origin/{branch}"), gate_ok=result.ok, detail=result.kind, extra=extra)


def _preexisting(job: Job, red: list[Finding], deadline: float) -> list[Finding]:
    """Run exactly the failed tests and script checks on develop; what is red there too is not the PR's."""
    apps = sorted({f.app for f in red if f.check == "test" and f.app in TEST_APPS and f.file})
    scripts = any(f.check in (*SCRIPT_CHECKS, "specs-coverage") for f in red)
    if not apps and not scripts:
        return []
    log(f"pr-fix: checking develop for the same failures ({', '.join(apps) or 'scripts'})")
    run(["rm", "-rf", "--", str(DEVELOP_TREE)])
    git("worktree", "add", "--force", "--detach", str(DEVELOP_TREE), f"origin/{job.develop}")
    _copy_env_files(DEVELOP_TREE)
    install_dependencies(DEVELOP_TREE, apps)
    develop = Checker(DEVELOP_TREE, job.job_dir / "develop", compare_ref=f"origin/{job.develop}", deadline=deadline)
    return ci.preexisting(red, develop)


def live_verify(job: Job) -> Result:
    i = job.inputs
    evidence_dir = job.job_dir / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    prepare(job, branch=None, start=i["sha"])
    result = job.agents.claude(
        prompt=prompt(
            "live-verify",
            repo=job.repo,
            subject=i["subject"],
            branch=i["branch"],
            sha=i["sha"],
            pr=i["pr"],
            base=job.develop,
            reqs=i["reqs"],
            journeys=i["journeys"],
            evidence_dir=evidence_dir,
        ),
        workspace=job.work,
        evidence_dir=evidence_dir,
    )
    return Result(ok=True, verdict=last_json_block(result.output) or {})


def pr_describe(job: Job) -> Result:
    """The PR text, written by Claude to a file the supervisor reads; the checkout stays untouched."""
    i = job.inputs
    body_file = job.job_dir / "pr-body.md"
    body_file.unlink(missing_ok=True)
    prepare(job, branch=None, start=i["sha"], install=False)
    result = job.agents.claude(
        prompt=prompt(
            "pr-describe",
            repo=job.repo,
            subject=i["subject"],
            branch=i["branch"],
            sha=i["sha"],
            pr=i["pr"],
            base=job.develop,
            reqs=i["reqs"],
            checks=i["checks"],
            body_file=body_file,
        ),
        workspace=job.work,
    )
    if not body_file.is_file() or not body_file.read_text(encoding="utf-8").strip():
        if hit_rate_limit(result):
            return Result(ok=False, kind="rate-limit", detail=result.output[-2000:])
        return Result(ok=False, kind="empty", detail="no PR description written")
    return Result(ok=True, verdict=last_json_block(result.output) or {})


HANDLERS = {
    "implement": implement,
    "review": review,
    "review-fix": review_fix,
    "resolve": resolve,
    "sync": sync,
    "branch-review": branch_review,
    "pr-fix": pr_fix,
    "live-verify": live_verify,
    "pr-describe": pr_describe,
}


def execute(job: Job) -> Result:
    git_name, git_email = job.settings.get("git_name"), job.settings.get("git_email")
    if git_name and git_email:
        run(["git", "config", "--global", "user.name", git_name])
        run(["git", "config", "--global", "user.email", git_email])
    # Inherited by the gate's checks and by every agent's own test runs.
    os.environ.update({**TEST_ENV, "TEST_TIMEOUT_FACTOR": str(job.settings.get("test_timeout_factor", 3))})
    try:
        result = HANDLERS[job.kind](job)
    except CommandError as error:
        # Clone, install, compose: anything that is not the agent's code failing is infra.
        result = Result(ok=False, kind="infra", detail=str(error))
    if PREPARE_SEC:
        result.extra["prepare_sec"] = {phase: round(sec) for phase, sec in PREPARE_SEC.items()}
    return result
