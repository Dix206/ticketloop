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

import fnmatch
import json
import os
import re
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from runner import ci, contracts, gate, roles
from runner import findings as F
from runner import project as P
from runner.agents import Agents, hit_rate_limit, last_json_block
from runner.checks import TRUSTED_DIR, Checker, GateTimeout
from runner.findings import Finding
from runner.shell import CommandError, log, run
from runner.templates import prompt

MIRROR = Path("/mirror")
WORK = Path("/vol/work")
JOB_DIR = Path("/job")
# A second checkout of develop, for telling pre-existing CI failures apart (pr-fix).
DEVELOP_TREE = Path("/vol/develop")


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
    project: P.Project = field(default_factory=P.Project)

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
            fixer_agent=str(self.settings.get("fixer_agent") or "ticketloop-fixer"),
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
        project=P.from_context(data.get("project"), data.get("prompt_slots")),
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
    for app in P.active().apps:
        for source in (MIRROR / app.dir).glob(".env*"):
            if source.is_file() and source.name != ".env.example":
                run(["cp", "--", str(source), str(root / app.dir / source.name)])


def install_dependencies(root: Path, apps: Iterable[str] | None = None) -> None:
    wanted = set(apps) if apps is not None else None
    for app in P.active().apps:
        if not app.install or (wanted is not None and app.name not in wanted):
            continue
        app_dir = root / app.dir
        if (app_dir / "pnpm-lock.yaml").is_file():
            log(f"pnpm install in {app.dir}")
            # --prefer-offline: the image carries a pnpm store fetched from the lockfiles.
            run(["pnpm", "install", "--frozen-lockfile", "--prefer-offline"], cwd=app_dir)


def prepare_container(job: Job) -> None:
    """Once per job: the core's roles with the project's models, the project's trusted paths."""
    roles.install(job.settings.get("models") or {}, job.project.protected)
    export_trusted(job.develop)


def export_trusted(develop: str, target: Path = TRUSTED_DIR) -> None:
    """The project's trusted paths (its check scripts) from the integration branch of /mirror.

    The checks a run is judged by come from here, never from the branch under work.
    """
    run(["rm", "-rf", "--", str(target)])
    target.mkdir(parents=True, exist_ok=True)
    tar = target / ".export.tar"
    for path in P.active().trusted_paths:
        if (
            run(
                ["git", "-C", str(MIRROR), "archive", "--format=tar", "-o", str(tar), f"origin/{develop}", "--", path], check=False
            ).returncode
            != 0
        ):
            log(f"trusted path {path} not on origin/{develop}; skipped")
            continue
        run(["tar", "-xf", str(tar), "-C", str(target)])
        tar.unlink()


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
    match = re.search(rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)", body or "", re.MULTILINE | re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else ""


def _epic_prd(body: str) -> str:
    """The epic body without the `## Agent` section the supervisor reads."""
    text = re.sub(r"^##\s+Agent\s*$.*?(?=^##\s|\Z)", "", body or "", flags=re.MULTILINE | re.DOTALL).strip()
    return text[-30_000:] or "(none)"


# ── jobs ─────────────────────────────────────────────────────────────────────


def implement(job: Job) -> Result:
    i = job.inputs
    base, branch = i["base"], i["branch"]
    prepare(job, branch=branch, start=f"origin/{base}")
    started = time.monotonic()
    agent = job.agents.opencode(agent=job.settings["implementer_agent"], prompt=_implement_prompt(job), workspace=job.work)
    agent_sec = round(time.monotonic() - started)
    commit_all(f"feat: {i['title']} (#{i['issue']})")
    if commits_ahead(f"origin/{base}") == 0:
        if hit_rate_limit(agent):
            return Result(ok=False, kind="rate-limit", detail=agent.output[-2000:])
        kind = "infra" if agent.exit_code != 0 else "empty"
        return Result(ok=False, kind=kind, detail=agent.output[-4000:])
    journey = i["type"] == "journey"
    claims = f", REQ-IDs: {', '.join(i.get('reqs') or []) or '(none)'}" if job.project.contract == "req-ids" else ""
    result = gate.run_gate(
        job.gate_settings,
        job.work,
        base=base,
        job_dir=job.job_dir,
        agents=job.agents,
        context=f"Ticket #{i['issue']} ({i['type']}): {i['title']}. Branch `{branch}`, base `{base}`{claims}.",
        e2e_files=_epic_journeys(job.develop) if journey else (),
    )
    return _from_gate(result, base, agent_sec)


def _implement_prompt(job: Job) -> str:
    i = job.inputs
    contract = job.project.contract
    texts = contracts.texts(contract)
    if contract == "req-ids":
        claims_line = f"- REQ-IDs: {_reqs_line(i.get('reqs') or [], i.get('e2e_reqs') or [])}\n"
        context_note = " and, for epic tickets, the epic's journey list"
        epic_context = f"The epic's journey list (`## Journeys`):\n\n{_section(i.get('epic_body', ''), 'Journeys') or '(none)'}\n"
    else:
        claims_line = ""
        context_note = " and, for epic tickets, the epic's PRD"
        epic_context = f"The epic's PRD, for context (implement only this ticket):\n\n{_epic_prd(i.get('epic_body', ''))}\n"
    epic_line = "- No epic: this ticket goes straight to the integration branch."
    if i.get("epic_branch"):
        epic_line = (
            f"- Epic branch: `{i['epic_branch']}`"
            + (f" (epic #{i['epic_number']})" if i.get("epic_number") else "")
            + f"\n\n{epic_context}"
        )
    e2e_note = ""
    if "journey" in job.project.ticket_types:
        e2e_note = (
            " End-to-end journeys: this ticket is the exception, run the epic's journeys."
            if i["type"] == "journey"
            else " End-to-end journeys: do not run them; they run only at the end of the epic."
        )
    domain_docs = str(job.project.slots.get("domain_docs") or "").strip()
    return prompt(
        "implement",
        repo=job.repo,
        issue=i["issue"],
        type=i["type"],
        claims_line=claims_line,
        branch=i["branch"],
        base=i["base"],
        epic_line=epic_line,
        title=i["title"],
        body=i.get("body") or "",
        read_step=texts.read_step + (f" {domain_docs}" if domain_docs else ""),
        type_instruction=contracts.type_instruction(contract, i["type"]),
        context_note=context_note,
        e2e_note=e2e_note,
    )


def _reqs_line(reqs: list[str], e2e_reqs: list[str]) -> str:
    line = ", ".join(reqs)
    if e2e_reqs:
        line += f"{'. ' if line else ''}Proven by the epic's journey (implement, no test of their own): {', '.join(e2e_reqs)}"
    return line or "(none listed)"


def _epic_journeys(develop: str) -> tuple[str, ...]:
    """Journey files the epic touched (this run's commits included), repo-relative."""
    pattern = P.active().journeys_glob
    if not pattern:
        return ()
    changed = git("diff", "--name-only", f"origin/{develop}...HEAD")
    return tuple(name for name in changed.splitlines() if fnmatch.fnmatchcase(name, pattern))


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
                criteria=contracts.review_criteria(job.project.contract, i.get("type") or "impl"),
                claims_line=_review_claims(job),
                read_step=contracts.texts(job.project.contract).review_read_step,
                judged_by=contracts.texts(job.project.contract).judged_by,
                finding_example=contracts.texts(job.project.contract).finding_example,
                issue_text=i["issue_text"],
                pr_text=i["pr_text"],
            ),
            workspace=job.work,
            read_only=True,
        ).output
        verdict = last_json_block(output)
        if verdict and verdict.get("verdict") in ("pass", "fail"):
            return Result(ok=True, verdict=verdict)
    return Result(ok=False, kind="no-verdict", detail="The reviewer gave no usable verdict twice")


def _review_claims(job: Job) -> str:
    if job.project.contract == "req-ids":
        return f"REQ-IDs the ticket claims: {job.inputs.get('claims') or '(see the issue)'}"
    return "Its acceptance criteria are in the issue body below."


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
            claims_line=f" REQ-IDs: {i.get('claims') or '(see the issue)'}" if job.project.contract == "req-ids" else "",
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
        context=f"Review fix on PR #{i['pr']} (ticket #{i['issue']}): branch `{head}`, base `{base}`."
        + (f" REQ-IDs: {i.get('claims')}." if i.get("claims") else ""),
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
        return "Merge not concluded"
    markers = run(["git", "-C", str(WORK), "grep", "-l", "-E", "^(<<<<<<<|>>>>>>>) "], check=False).stdout.strip()
    if markers:
        return f"Conflict markers left in {markers}"
    lost = git("log", "--oneline", f"origin/{base}", "^HEAD")
    if lost:
        return f"Commits of `{base}` missing after the merge:\n{lost}"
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
            contract_rule=contracts.texts(job.project.contract).contract_rule,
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
        agent=job.settings.get("fixer_agent", "ticketloop-fixer"),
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
    project = job.project
    apps = sorted({f.app for f in red if f.check == "test" and f.app in project.test_apps and f.file})
    scripts = any(project.script(f.check) is not None or f.check == "specs-coverage" for f in red)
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
    texts = contracts.texts(job.project.contract)
    result = job.agents.claude(
        prompt=prompt(
            "live-verify",
            repo=job.repo,
            subject=i["subject"],
            branch=i["branch"],
            sha=i["sha"],
            pr=i["pr"],
            base=job.develop,
            skill=job.project.live_skill or "verify",
            unit=texts.unit,
            deliverables_intro=texts.deliverables_intro,
            deliverables=i["deliverables"],
            plan_intro=texts.plan_intro.format(subject=i["subject"]),
            plan=i["plan"],
            step_key=texts.step_key,
            step_example=texts.step_example,
            ui_coverage=_ui_coverage(job),
            evidence_dir=evidence_dir,
        ),
        workspace=job.work,
        evidence_dir=evidence_dir,
    )
    return Result(ok=True, verdict=last_json_block(result.output) or {})


def _ui_coverage(job: Job) -> str:
    paths = job.project.live_ui_paths
    if not paths:
        return 'UI coverage: this project names no UI paths; report `"ui_coverage": []`.'
    listed = " ".join(paths)
    return (
        "UI coverage — after the flows and scenarios, show the changed UI so a human sees it without opening the branch:\n\n"
        f"- List the changed files: `git diff --name-only origin/{job.develop}...HEAD -- {listed}`, without tests "
        "(`*.test.*`, `*.spec.*`, `src/test/`). Every one of them gets an entry in `ui_coverage`, also files without any visible effect.\n"
        "- Per file, either a screenshot that shows its change, or the reason there is none (`no visible change` for types, API "
        "clients and logic without markup; `not reachable: <state>` for a state the seed cannot produce).\n"
        "- A screenshot of a step that already shows the change counts. Otherwise take one and name it `ui-<screen>.png`; a "
        "full-page screenshot when the change sits below the fold.\n"
        "- A changed page or route needs its own screenshot. A shared component (a button, a dialog, a layout part) needs one "
        "screenshot that shows it, not one per place it is used.\n"
        "- Desktop only, the viewport you were started with. No before/after: the head is enough.\n"
        "- A file without screenshot and without reason caps the verdict at `PASS+NOTES`; UI coverage never makes it `FAIL`."
    )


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
            deliverables_note=contracts.texts(job.project.contract).deliverables_note,
            deliverables=i["deliverables"],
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
    P.set_active(job.project)
    git_name, git_email = job.settings.get("git_name"), job.settings.get("git_email")
    if git_name and git_email:
        run(["git", "config", "--global", "user.name", git_name])
        run(["git", "config", "--global", "user.email", git_email])
    # Inherited by the gate's checks and by every agent's own test runs.
    os.environ.update({**job.project.gate_env, "TEST_TIMEOUT_FACTOR": str(job.settings.get("test_timeout_factor", 3))})
    try:
        prepare_container(job)
        result = HANDLERS[job.kind](job)
    except CommandError as error:
        # Clone, install, compose: anything that is not the agent's code failing is infra.
        result = Result(ok=False, kind="infra", detail=str(error))
    if PREPARE_SEC:
        result.extra["prepare_sec"] = {phase: round(sec) for phase, sec in PREPARE_SEC.items()}
    return result
