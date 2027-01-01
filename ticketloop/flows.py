"""What one job does on the supervisor's side. Each function runs inside its own systemd unit.

The split: the supervisor decides *when* and talks to GitHub; what a job does in its
container is a declared flow (jobflows.py), run step by step from here, each step that needs
the workspace a runner primitive in the container (runner/: prompts, roles, checks). A job here
reads GitHub, hands the container a context.json, runs its flow, takes the commits out as a
bundle, pushes them and writes the outcome back to GitHub (labels, statuses, the marker
comment). A job that dies half-way leaves state the next tick can recover from.

The jobs the tick starts (workflows/tick.md, workflows/pull-request.md): `implement-subissue`,
`implement-issue`, `epic-finish`, `resolve`, `pipeline-error-fix`, `fix-comments`, `review`,
`pr-describe`, `live-review`. Every job that fails for a reason a human has to look at sets
`needs-human` and says why; what the tick does with that is in the workflows.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ticketloop import (
    contract,
    diagnosis,
    engine,
    evidence,
    jobflows,
    jobs,
    observe,
    pool,
    provenance,
    sandbox,
    segment,
    sentry,
    snapshot,
    workspace,
)
from ticketloop.config import Config
from ticketloop.github import GitHub
from ticketloop.model import (
    LIVE_CONTEXT,
    NEEDS_HUMAN,
    READY,
    REVIEW_CONTEXT,
    RUNNING,
    UNVERIFIED,
    epic_key,
    issue_key,
    pr_key,
)
from ticketloop.shell import CommandError, log, run, tail
from ticketloop.workspace import WorkflowScopeRejected

REVIEW_HEADER_FAIL = "**agent-review: red**"
REVIEW_HEADER_PASS = "**agent-review: green**"
# How the supervisor's answer on a review thread starts; the next review tells by it what became of the thread.
THREAD_FIXED = "✅ Fixed"
THREAD_DECLINED = "⚠️ Not changed"
# A job killed from outside (OOM, RuntimeMaxSec) leaves no result; without a cap the next tick
# would start the same expensive run again, forever.
MAX_JOB_ATTEMPTS = 2


@dataclass
class Context:
    config: Config
    github: GitHub
    run_id: str
    # Every container run of this job (its step and outcome), and what the job came to.
    runs: list[dict[str, Any]] = field(default_factory=list)
    result: str = ""
    # Every agent call of this job as it reported itself (segment.Segment.agents): for its provenance.
    agents: list[dict[str, Any]] = field(default_factory=list)
    # time.monotonic() at which systemd stops the job's unit (RuntimeMaxSec); None: no limit.
    deadline: float | None = None
    # The job's kind and the core commit it runs: for the commits' trailers.
    kind: str = ""
    core: str = ""
    # The labels of the ticket the job works for: `models.by_label` may give its roles other agents.
    labels: frozenset[str] = frozenset()

    def has_time_for_step(self) -> bool:
        """A chained step starts only if the unit's limit leaves it its full timeout."""
        return self.deadline is None or self.deadline - time.monotonic() >= self.config.agent_timeout_sec * 3

    def log_path(self, key: str) -> Path:
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        return self.config.logs_dir / f"{key}.{self.run_id}.log"

    def job_dir(self, key: str) -> Path:
        return self.config.runs_dir / f"{key}.{self.run_id}"


@dataclass(frozen=True)
class Outcome:
    """A container run's outcome (jobflows.run), normalised. Container output: never trusted beyond its types."""

    ok: bool
    kind: str
    detail: str
    commits: int
    gate_ok: bool
    verdict: dict[str, Any] | None
    sha: str | None
    job_dir: Path
    # gate: time table and flaky tests; pr-fix: digest of the CI findings it started from.
    extra: dict[str, Any] = field(default_factory=dict)


def _fence(text: str, limit: int = 6000) -> str:
    return "```text\n" + text[-limit:].replace("```", "'''") + "\n```"


def _settings(config: Config, labels: frozenset[str] = frozenset()) -> dict[str, Any]:
    return {
        "gate_rounds": config.gate_rounds,
        "gate_timeout_sec": config.gate_timeout_sec,
        "test_timeout_factor": config.test_timeout_factor,
        "pr_fix_local_rounds": config.pr_fix_local_rounds,
        "agent_timeout_sec": config.agent_timeout_sec,
        "git_name": config.git_name,
        "git_email": config.git_email,
        "gate_env": dict(config.spec.gate.env),
        "models": config.spec.models.as_settings(labels),
    }


def normalise(raw: dict[str, Any] | None, *, exit_code: int, log_path: Path, job_dir: Path) -> Outcome:
    if raw is None:
        return Outcome(
            ok=False,
            kind="infra",
            detail=f"runner exited {exit_code} without a result\n{tail(log_path, 4000)}",
            commits=0,
            gate_ok=False,
            verdict=None,
            sha=None,
            job_dir=job_dir,
        )
    verdict = raw.get("verdict")
    commits = raw.get("commits")
    extra = raw.get("extra")
    return Outcome(
        ok=raw.get("ok") is True,
        kind=str(raw.get("kind") or ""),
        detail=str(raw.get("detail") or ""),
        commits=commits if isinstance(commits, int) and commits > 0 else 0,
        gate_ok=raw.get("gate_ok") is not False,
        verdict=verdict if isinstance(verdict, dict) else None,
        sha=None,
        job_dir=job_dir,
        extra=extra if isinstance(extra, dict) else {},
    )


def run_in_container(
    ctx: Context,
    *,
    kind: str,
    key: str,
    job_id: str,
    inputs: dict[str, Any],
    log_path: Path,
    take_commits: bool = True,
    ci_dir: Path | None = None,
) -> Outcome:
    """The job's step in a fresh run container of its own."""
    with sandbox.container(ctx.config, job_id) as box:
        return run_step(ctx, box, kind=kind, key=key, inputs=inputs, log_path=log_path, take_commits=take_commits, ci_dir=ci_dir)


def run_step(
    ctx: Context,
    box: sandbox.Box,
    *,
    kind: str,
    key: str,
    inputs: dict[str, Any],
    log_path: Path,
    step: str = "",
    take_commits: bool = True,
    ci_dir: Path | None = None,
) -> Outcome:
    """One container run of `kind` in `box`: its flow (jobflows.py), step by step; with take_commits, import its HEAD.

    `step` names a step besides the job's own (`sync` before `implement`): its own job
    directory, next to the job's.

    A box may run several steps of one job, one after the other (a chain, see
    docs/architecture.md, "Jobs"): each step clones /vol/work afresh and
    gets its own /job. `ci_dir` (pr-fix) goes into the container as /job/ci: the red checks'
    logs and test reports.
    """
    config = ctx.config
    job_dir = ctx.job_dir(f"{key}-{step}" if step else key)
    job_dir.mkdir(parents=True, exist_ok=True)
    context_path = job_dir / "context.json"
    context_path.write_text(
        json.dumps(
            {
                "kind": kind,
                "run_id": ctx.run_id,
                "repo": config.repo,
                "develop": config.develop,
                "settings": _settings(config, ctx.labels),
                # What the run checks and how: the project's configuration from the integration branch.
                "project": config.spec.runner_view(),
                "inputs": inputs,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    started = time.monotonic()
    # Leftovers of the step before: /job is per step, /vol/work is cloned afresh by `prepare`.
    # A stale output under /job/steps would pass for this step's, should a primitive end without one.
    sandbox.exec_(box, ["find", sandbox.CONTAINER_JOB_DIR, "-mindepth", "1", "-delete"])
    sandbox.exec_(box, ["mkdir", "-p", f"{sandbox.CONTAINER_JOB_DIR}/steps"])
    sandbox.put_file(box, context_path, f"{sandbox.CONTAINER_JOB_DIR}/context.json")
    if ci_dir is not None and ci_dir.is_dir():
        sandbox.put_dir(box, ci_dir, f"{sandbox.CONTAINER_JOB_DIR}/ci")
    container_run = segment.Segment(
        box=box,
        job_dir=job_dir,
        log_path=log_path,
        deadline=time.monotonic() + config.agent_timeout_sec * 3,
        project=config.project,
        transcripts=config.spec.monitoring_transcripts,
    )
    observe.emit("segment.started", config.project, kind=kind, key=key, run_id=ctx.run_id)
    raw = jobflows.run(kind, container_run, config, inputs)
    sandbox.collect(box, job_dir)
    outcome = normalise(raw, exit_code=0, log_path=log_path, job_dir=job_dir)
    if take_commits and outcome.commits > 0:
        sha = workspace.import_head(config, box, trailers=provenance_trailers(ctx, kind, container_run.agents))
        outcome = Outcome(**{**outcome.__dict__, "sha": sha})
    ctx.runs.append({"step": step or kind, "ok": outcome.ok, "kind": outcome.kind})
    ctx.agents.extend(container_run.agents)
    observe.emit(
        "segment.ended",
        config.project,
        kind=kind,
        key=key,
        run_id=ctx.run_id,
        ok=outcome.ok,
        outcome="ok" if outcome.ok else outcome.kind,
        seconds=time.monotonic() - started,
    )
    return outcome


def provenance_trailers(ctx: Context, kind: str, agents: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """What every commit of a container run says about where it came from (workspace.add_trailers)."""
    trailers = [(workspace.TRAILER_RUN, ctx.run_id), ("Ticketloop-Job", ctx.kind or kind)]
    seen = []
    for usage in agents:
        role, model = str(usage.get("role") or "?"), str(usage.get("model") or "?")
        if (role, model) not in seen:
            seen.append((role, model))
    trailers += [("Ticketloop-Agent", f"{role} {model}") for role, model in seen]
    if ctx.core:
        trailers.append(("Ticketloop-Core", ctx.core[:12]))
    return trailers


def _run(ctx: Context, box: sandbox.Box | None, *, job_id: str, step: str, **kw: Any) -> Outcome:
    """A step in `box` when chained to the job's own (as `step`), else in a container of its own."""
    if box is None:
        return run_in_container(ctx, job_id=job_id, **kw)
    return run_step(ctx, box, step=step, **kw)


def _continue(ctx: Context, after: str, read: Callable[[], Any], then: Callable[[], None]) -> None:
    """Run the step chained to `after` in the job's container, if the tick would start exactly it next.

    `read` reads the PR afresh (snapshot.pull_request), `then` runs the step.
    A chain is only a shortcut: whatever stops it here, the next tick starts
    the step on its own, in a fresh container.

    Unlike a job on its own, a CommandError (container, infrastructure) in the chained step does
    not end in needs-human: the step gets one more try as a job of its own, and only a failure
    there parks the target. The step must not count that try against its limit (review_fix
    gives its round back; live verification counts attempts per head, capped at two).
    """
    if not ctx.has_time_for_step():
        log(f"no time left for the step after {after}; the next tick starts it")
        return
    try:
        action = engine.next_step(after, read(), ctx.config, now=time.time())
    except Exception as error:  # noqa: BLE001 - the next tick reads the target again
        log(f"step after {after} not chained: {error!r}")
        return
    if action is None:
        return
    first = ctx.result
    try:
        then()
    except CommandError as error:
        # Container or infrastructure: never retried in this container.
        log(f"chained {action.kind} failed: {error}")
        ctx.result = f"⚠️ {action.kind} aborted, runs again"
    if first:
        ctx.result = f"{first} → {ctx.result}"


def _parse(config: Config, raw: dict[str, Any]) -> contract.TicketContract:
    return snapshot.parse(config, raw)


def _labels_of(raw: dict[str, Any] | None) -> frozenset[str]:
    return frozenset(label["name"] for label in (raw or {}).get("labels", []) if isinstance(label, dict) and "name" in label)


def _take_ticket_labels(ctx: Context, issue: int | None) -> None:
    """Let the job's roles run on the agents `models.by_label` gives the labels of its ticket."""
    if issue is not None and ctx.config.spec.models.by_label:
        ctx.labels = _labels_of(ctx.github.issue(issue))


def _ticket_of(
    config: Config, github: GitHub, number: int
) -> tuple[dict[str, Any], contract.TicketContract, str | None, dict[str, Any] | None]:
    raw = github.issue(number)
    parent = github.parent(number)
    parsed = snapshot.parse(config, raw, parent=parent)
    epic = github.issue(parent["number"]) if parent else None
    epic_branch = contract.parse_epic_branch(epic.get("body") or "") if epic else None
    return raw, parsed, epic_branch, epic


# ── helpers ──────────────────────────────────────────────────────────────────


def _push(ctx: Context, sha: str, branch: str, *, reason: str, force: bool = False) -> None:
    """Push a job's commits to the branch they belong to. An epic branch is protected: workspace.push_protected."""
    if branch.startswith("epic/"):
        workspace.push_protected(ctx.config, sha, branch, ctx.github, reason)
    else:
        workspace.push(ctx.config, sha, branch, force=force)


def _needs_human(ctx: Context, targets: list[int | None], text: str) -> None:
    """`needs-human` on every target (an issue, a PR, an epic), and one comment that says why, on the first."""
    numbers = [number for number in dict.fromkeys(targets) if number is not None]
    for number in numbers:
        ctx.github.add_labels(number, NEEDS_HUMAN)
    ctx.github.comment(numbers[0], f"🙋 `{NEEDS_HUMAN}`: {text}")


def report_workflow_scope(ctx: Context, targets: list[int | None], error: WorkflowScopeRejected, *, resume: str | None = None) -> None:
    """A push GitHub refused because it changes workflow files: `needs-human` with what happened and what to do.

    Neither a crash nor an infrastructure failure, so nothing is retried: the loop's token has no `workflow` scope
    on purpose, and the run's own result (its gate) stands.
    """
    files = ", ".join(f"`{name}`" for name in error.files) or "workflow files"
    where = f" The commit `{error.sha[:8]}` is in the trusted clone on the agent server (`{ctx.config.repo_dir}`)." if error.sha else ""
    branch = f" to `{error.branch}`" if error.branch else ""
    _needs_human(
        ctx,
        targets,
        f"GitHub refused the push{branch}: it changes {files}, and the loop's token has no `workflow` scope. "
        "That is deliberate: CI is what judges the agent's work, so the agent must not be able to change it. "
        f"The run itself is fine, its gate result stands.{where} "
        f"A human brings the workflow change in (push the commit with their own credentials, or make the change on the branch by hand), "
        f"then {resume or f'removes `{NEEDS_HUMAN}`'}.",
    )


def workflow_change(*outcomes: Outcome) -> dict[str, Any] | None:
    """What the runs held back from the workflow files and what their agents wrote they need (jobflows._hold_workflows)."""
    changes = [change for outcome in outcomes if isinstance(change := outcome.extra.get("workflow_change"), dict)]
    if not changes:
        return None
    return {
        "files": list(dict.fromkeys(str(name) for change in changes for name in change.get("files") or [])),
        "patch": "\n".join(str(change.get("patch") or "") for change in changes).strip(),
        "note": "\n\n".join(str(change.get("note") or "") for change in changes).strip(),
    }


def hand_over_workflows(ctx: Context, targets: list[int | None], change: dict[str, Any] | None, *, pushed: bool = True) -> None:
    """`needs-human` with the workflow change a run needs but the loop may not push; the first target gets the comment.

    The agents are told to leave `.github/workflows/` alone and to write down what they need there; a change they
    made anyway was taken out of their commits. Either way a human brings it in."""
    if change is None:
        return
    files = ", ".join(f"`{name}`" for name in change["files"])
    rest = "The rest of the work is pushed without it." if pushed else "Nothing else changed, so nothing was pushed."
    held = (
        f"\n\n**Held back** ({files}): the agent changed them although it must not.\n\n```diff\n{change['patch'][-12_000:]}\n```"
        if change["files"]
        else ""
    )
    note = change["note"] or "(The agent wrote nothing about it.)"
    _needs_human(
        ctx,
        targets,
        "The work needs a change to the GitHub Actions workflows, which the loop may not push: its token has no "
        f"`workflow` scope, on purpose, because CI judges the agents' work. {rest} A human makes the workflow change "
        f"on the branch, then removes `{NEEDS_HUMAN}`.\n\n**What and why** (the agent):\n\n{note}{held}",
    )


def _pr_owner(github: GitHub, head: str, number: int) -> int | None:
    """The issue a PR belongs to: its ticket, or (for the epic's own PR) the epic named in the PR's marker."""
    issue = contract.issue_number_of_branch(head)
    if issue is not None:
        return issue
    return github.read_marker(number)[1].get("epic") if head.startswith("epic/") else None


def _author(pr: dict[str, Any]) -> str:
    return str((pr.get("user") or {}).get("login") or "")


def _adopted(config: Config, pr: dict[str, Any]) -> bool:
    """A PR from a bot in `adopt.authors`: the loop works on it without a ticket of its own."""
    return _author(pr) in config.adopt_authors


def _mark_adopted_pushed(config: Config, github: GitHub, number: int, pr: dict[str, Any]) -> None:
    """The loop pushed to an adopted PR: from now on it treats conflicts and a stale base as for its own PRs."""
    if _adopted(config, pr):
        github.update_marker(number, adopted_pushed=True)


# ── implement ────────────────────────────────────────────────────────────────


def implement_subissue(ctx: Context, number: int) -> None:
    """A task of an epic: branch off the epic, PR into it. Reviewed and refactored later, with the whole epic."""
    _implement(ctx, number, subissue=True)


def implement_issue(ctx: Context, number: int) -> None:
    """A standalone task: branch off develop, refactored (branch-review and gate) before its PR into develop is opened."""
    _implement(ctx, number, subissue=False)


def _implement(ctx: Context, number: int, *, subissue: bool) -> None:
    config, github = ctx.config, ctx.github
    raw, parsed, parent_branch, epic = _ticket_of(config, github, number)
    ctx.labels = _labels_of(raw)
    epic_branch = parent_branch if subissue else None
    if subissue and epic_branch is None:
        raise CommandError(["implement-subissue", str(number)], 1, f"#{number} has no epic with a branch")
    if not subissue:
        epic = None
    # A ticket that names a base (`- base: main`) is an urgent fix: its branch and PR go there.
    base = epic_branch or parsed.base or config.develop
    branch = contract.task_branch(number, raw["title"], parsed.type, epic_branch, parsed.branch)
    kind = "implement-subissue" if subissue else "implement-issue"
    key = issue_key(number)
    job_id = f"{kind}.{key}"
    log_path = ctx.log_path(key)
    _, issue_state = github.read_marker(number)
    # A released suspected fix (diagnosis.py): the run continues on its branch, with the diagnosis and the answers to it.
    held = issue_state.get("diagnosis") if parsed.type == "fix" else None
    resume = isinstance(held, dict) and held.get("branch") == branch

    github.remove_label(number, READY)
    github.add_labels(number, RUNNING)
    github.comment(
        number,
        f"🤖 Run `{ctx.run_id}` started: unit `{jobs.unit_prefix(config.project)}{job_id}`, container `{sandbox.container_name(config, job_id)}`, "
        f"branch `{branch}` (base `{base}`), log `{log_path}`.",
    )

    outcome: Outcome | None = None
    try:
        workspace.fetch(config)
        if epic_branch:
            workspace.ensure_branch(config, github, epic_branch, from_ref=config.develop)

        inputs = {
            "issue": number,
            "title": raw["title"],
            "body": raw.get("body") or "",
            "type": parsed.type,
            "reqs": list(parsed.reqs),
            "e2e_reqs": list(parsed.e2e_reqs),
            "criteria": list(parsed.criteria),
            "branch": branch,
            "base": base,
            "epic_branch": epic_branch,
            "epic_number": epic["number"] if epic else None,
            "epic_body": (epic.get("body") or "") if epic else "",
        }
        if parsed.branch and not epic_branch:
            # A Feature whose spec change was pushed ahead: the run builds on that branch.
            if not workspace.remote_branch_exists(config, branch):
                raise CommandError(["implement", str(number)], 1, f"the prepared branch `{branch}` of #{number} does not exist")
            inputs["start"] = f"origin/{branch}"
        if resume and workspace.remote_branch_exists(config, branch):
            me = github.me()
            inputs["start"] = f"origin/{branch}"
            inputs["resume"] = diagnosis.resume_text(github.issue_comments(number), lambda login: login != me and github.trusts(login))
        found: list[diagnosis.Diagnosis] = []

        def attempt_in_container() -> Outcome:
            # A chain: sync (a git merge, no agent), implement and, for a standalone task, the refactoring
            # share one container. Every attempt syncs: a retry after the container failed to start would
            # otherwise branch off an epic without develop. A second sync after a pushed one merges nothing.
            with sandbox.container(config, job_id) as box:
                if epic_branch:
                    _sync_with_develop(ctx, box, epic_branch)
                first = run_step(ctx, box, kind="implement", key=key, inputs=inputs, log_path=log_path)
                if parsed.type == "fix":
                    found[:] = [d for d in (diagnosis.read(first.job_dir),) if d is not None]
                # A suspected fix opens no PR yet: it is refactored once a human released it.
                held_back = bool(found) and found[0].suspected and not resume
                if subissue or not first.ok or first.sha is None or held_back:
                    return first
                # No epic reviews it later: refactor before the PR exists. The step starts from the pushed
                # branch, which the trusted clone shares with the container as /mirror.
                workspace.push(config, first.sha, branch, force=True)
                workspace.fetch(config)
                finish_key = f"finish-{key}"
                finish = run_step(
                    ctx,
                    box,
                    kind="branch-review",
                    key=finish_key,
                    step="finish",
                    inputs={
                        "branch": branch,
                        "subject": f"ticket #{number}",
                        "slug": branch.split("/", 1)[-1],
                        "type": parsed.type,
                        "base": base,
                    },
                    log_path=ctx.log_path(finish_key),
                )
                # The finish's outcome is the job's; what the implementation held back of the workflows stays in it.
                change = workflow_change(first, finish)
                return replace(finish, extra={**finish.extra, "workflow_change": change}) if change else finish

        for attempt in range(config.infra_retries + 1):
            # Infrastructure: restart the run in a fresh container, do not re-prompt.
            try:
                outcome = attempt_in_container()
            except WorkflowScopeRejected:
                raise
            except CommandError as error:
                outcome = normalise(
                    {"ok": False, "kind": "infra", "detail": str(error)}, exit_code=1, log_path=log_path, job_dir=ctx.job_dir(key)
                )
            if outcome.kind != "infra":
                break
            log(f"infra failure on attempt {attempt + 1}: {outcome.detail[:300]}")

        assert outcome is not None
        if outcome.kind == "rate-limit":
            _pause_for_rate_limit(ctx, number, kind=kind, outcome=outcome, log_path=log_path)
            return
        if outcome.kind == "conflict":
            github.remove_label(number, RUNNING)
            _needs_human(ctx, [number], f"`{base}` does not merge into `{branch}` without conflicts. Log: `{log_path}`")
            ctx.result = f"🛑 conflict with `{base}`"
            return
        if not outcome.ok:
            _park(ctx, number, outcome=outcome, log_path=log_path, branch=branch)
            hand_over_workflows(ctx, [number], workflow_change(outcome))
            return
        if outcome.sha is None:
            # Only workflow files changed (jobflows._hold_workflows took them out): nothing to push, no PR.
            github.remove_label(number, RUNNING)
            hand_over_workflows(ctx, [number], workflow_change(outcome), pushed=False)
            ctx.result = "🙋 only a workflow change, left to a human"
            return

        workspace.push(config, outcome.sha, branch, force=True)
        found_diagnosis = found[0] if found else None
        if found_diagnosis is not None and found_diagnosis.suspected and not resume:
            _hold_suspected_fix(ctx, number, found_diagnosis, branch=branch, base=base, sha=outcome.sha)
            hand_over_workflows(ctx, [number], workflow_change(outcome))
            return
        pr = github.find_pull_request(head=branch, base=base) or github.create_pull_request(
            head=branch,
            base=base,
            title=f"{raw['title']} (#{number})",
            body=_pr_body(number, parsed, ctx.run_id, evidence=found_diagnosis.evidence if found_diagnosis else ""),
        )
        if found_diagnosis is not None:
            github.comment(number, diagnosis.proven_comment(found_diagnosis, run_id=ctx.run_id, pr=pr))
        if resume:
            github.update_marker(number, diagnosis=None)
            if found_diagnosis is None or found_diagnosis.suspected:
                github.add_labels(pr, UNVERIFIED)
        github.write_marker(pr, {"run_id": ctx.run_id, "restarts": issue_state.get("restarts", 0)})
        if epic_branch and config.spec.sub_pr_merge == "auto-merge":
            # Strategy `merge.sub_pr: supervisor` merges in the tick instead (workflows/pull-request.md: mergeSub).
            github.merge(pr, method="squash", auto=True)
        github.remove_label(number, RUNNING)
        ctx.result = f"✅ gate green, PR #{pr} into `{base}`"
        _note_flaky(github, pr, outcome)
        hand_over_workflows(ctx, [number, pr], workflow_change(outcome))
    except WorkflowScopeRejected as error:
        github.remove_label(number, RUNNING)
        report_workflow_scope(ctx, [number], error, resume=f"removes `{NEEDS_HUMAN}` and sets `{READY}`")
        ctx.result = "🙋 push refused: the change touches workflow files"
    except Exception as error:
        _park(
            ctx,
            number,
            outcome=normalise(
                {"ok": False, "kind": "crash", "detail": repr(error)}, exit_code=1, log_path=log_path, job_dir=ctx.job_dir(key)
            ),
            log_path=log_path,
            branch=branch,
        )
        raise


def _hold_suspected_fix(ctx: Context, number: int, found: diagnosis.Diagnosis, *, branch: str, base: str, sha: str) -> None:
    """A fix whose defect was not reproduced: its branch is pushed, the diagnosis and the diff go to a human."""
    config, github = ctx.config, ctx.github
    try:
        diff = workspace.git("diff", f"origin/{base}...{sha}", config=config)
    except CommandError as error:
        diff = f"(no diff: {error})"
    github.comment(number, diagnosis.held_comment(found, branch=branch, diff=diff, run_id=ctx.run_id, ready=READY, needs_human=NEEDS_HUMAN))
    github.update_marker(number, diagnosis={"branch": branch, "sha": sha})
    github.remove_label(number, RUNNING)
    github.add_labels(number, NEEDS_HUMAN)
    ctx.result = f"🩺 diagnosis without proof, suspected fix on `{branch}`"


def _note_flaky(github: GitHub, pr: int, outcome: Outcome) -> None:
    """Gate green with something left for CI: say so on the PR, where CI judges it.

    Flaky tests; checks a spent budget cut off; apps whose change can reach every test but whose gate ran only the related ones.
    """
    raw_gate = outcome.extra.get("gate")
    gate = raw_gate if isinstance(raw_gate, dict) else {}
    unverified = [str(label) for label in gate.get("unverified") or []]
    if unverified:
        github.comment(
            pr,
            "⏱️ Hard gate green, but its time budget ran out before these checks: "
            f"{', '.join(f'`{label}`' for label in unverified)}. CI on this PR runs them.",
        )
    deferred = [str(app) for app in gate.get("deferred") or []]
    if deferred:
        github.comment(
            pr,
            f"ℹ️ The change can reach every test of {', '.join(f'`{app}`' for app in deferred)}; the hard gate ran the related tests "
            "and CI on this PR runs the complete suite.",
        )
    flaky = [str(key) for key in gate.get("flaky") or []]
    if flaky:
        listing = "\n".join(f"- `{key}`" for key in flaky[:30])
        github.comment(
            pr,
            "⚠️ Hard gate green, but these tests are flaky: red in the run, green when re-run unchanged, "
            f"and the fixer could not make them stable.\n\n{listing}",
        )


def _pr_body(number: int, parsed: contract.TicketContract, run_id: str, *, evidence: str = "") -> str:
    if parsed.criteria:
        listing = "Acceptance criteria:\n" + "\n".join(f"- {criterion}" for criterion in parsed.criteria)
    else:
        reqs = "\n".join(f"- `{req}`" for req in parsed.reqs) or "- (none)"
        e2e = "".join(f"\n- `{req}` (proven by the epic's journey)" for req in parsed.e2e_reqs)
        listing = f"REQ-IDs:\n{reqs}{e2e}"
    proof = f"\n\nEvidence: `{evidence}`, {diagnosis.MEANING[evidence]}." if evidence in diagnosis.MEANING else ""
    return f"Closes #{number}\n\nType: `{parsed.type}`{proof}\n\n{listing}\n\nRun: `{run_id}` (ticketloop)"


def _sync_with_develop(ctx: Context, box: sandbox.Box, epic_branch: str) -> None:
    """Merge develop into the epic before a ticket branches off. Conflicts are left to the epic end."""
    try:
        if not _merge_develop_into(ctx, box, epic_branch):
            log(f"{ctx.config.develop} → {epic_branch}: conflict, sync skipped")
    except CommandError as error:
        log(f"sync {epic_branch} skipped: {error}")


def _merge_develop_into(ctx: Context, box: sandbox.Box, epic_branch: str) -> bool:
    """Merge develop into the protected epic branch and push it. False on a conflict, nothing pushed.

    The push updates the trusted clone, which `box` sees as /mirror: a step after it in the same
    box starts from the merged branch."""
    config = ctx.config
    key = f"sync-{epic_branch.replace('/', '-')}"
    workspace.fetch(config)
    outcome = run_step(ctx, box, kind="sync", key=key, inputs={"branch": epic_branch}, log_path=ctx.log_path(key), step="sync")
    if outcome.kind == "conflict":
        return False
    if not outcome.ok:
        raise CommandError(["runner", "sync"], 1, outcome.detail)
    if outcome.sha is not None:
        workspace.push_protected(config, outcome.sha, epic_branch, ctx.github, f"{config.develop} merged")
        workspace.fetch(config)
    return True


def _pause_models(ctx: Context, kind: str) -> int:
    """Pause the models a job of `kind` calls; returns when the pause ends."""
    seconds = ctx.config.rate_limit_pause_sec
    if ctx.config.core_state_dir is not None:
        # The quota is the model's, not the ticket's: no project starts a job that needs it meanwhile.
        pool.pause(ctx.config.core_state_dir, pool.models_of(kind, ctx.config), seconds=seconds)
    return int(time.time()) + seconds


def _pause_for_rate_limit(ctx: Context, number: int, *, kind: str, outcome: Outcome, log_path: Path) -> None:
    """Model quota exhausted: not the ticket's fault. Back to the queue, pulled again after a pause."""
    github = ctx.github
    retry_after = _pause_models(ctx, kind)
    github.update_marker(number, retry_after=retry_after)
    github.remove_label(number, RUNNING)
    github.add_labels(number, READY)
    ctx.result = "⏸️ model quota exhausted"
    github.comment(
        number,
        f"⏸️ Run `{ctx.run_id}`: model quota exhausted, not the ticket's fault. Next attempt no earlier than "
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(retry_after))}. Log: `{log_path}`\n\n{_fence(outcome.detail, 1500)}",
    )


def _park(ctx: Context, number: int, *, outcome: Outcome, log_path: Path, branch: str) -> None:
    """Postmortem. The failed run's state is pushed when the runner left commits worth looking at."""
    github = ctx.github
    pushed = ""
    if outcome.sha is not None:
        try:
            workspace.push(ctx.config, outcome.sha, branch, force=True)
            pushed = f" The state is on `{branch}` for a look."
        except CommandError:
            pass
    github.remove_label(number, RUNNING)
    github.add_labels(number, NEEDS_HUMAN)
    ctx.result = f"🛑 needs a human (`{outcome.kind}`)"
    github.comment(
        number,
        f"🛑 **Postmortem** run `{ctx.run_id}`: self-repair exhausted (`{outcome.kind}`).{pushed} "
        "Every step with its time and the agents' transcripts: the run's trace (Grafana › ticketloop · History › Recent jobs).\n\n"
        f"Log on the agent server: `{log_path}` (output: `{outcome.job_dir}`)\n\n{_fence(outcome.detail)}\n\n"
        f"It continues once a human removes `{NEEDS_HUMAN}` and sets `{READY}`.",
    )


# ── review ───────────────────────────────────────────────────────────────────


def _review_subject(
    config: Config, github: GitHub, issue: int | None, *, adopted: bool = False, author: str = "", pr_text: str = ""
) -> tuple[str, str, str]:
    """Ticket type, what it claims (REQ-IDs; nothing extra for acceptance criteria, they are in
    the issue text) and the issue text for the reviewer; unknown types are judged as `impl`.

    An impl ticket's journey-proven scenarios are named apart: the reviewer checks they are
    implemented but demands no test. A journey ticket is judged against the epic's journey
    list, so the reviewer gets it with the issue text. An adopted PR has no ticket: the reviewer
    gets the PR text and the project's adopted-review skill.
    """
    if adopted:
        return (
            "impl",
            "It is an adopted bot pull request (a dependency update); there is no ticket. Judge it by the adopted-review skill.",
            f"Dependency PR by `{author or 'a bot'}`:\n\n{pr_text}",
        )
    if issue is None:
        return "impl", "(see the issue)", "(no issue found for the branch)"
    raw_issue = github.issue(issue)
    issue_text = f"{raw_issue.get('title', '')}\n\n{raw_issue.get('body') or ''}"
    try:
        parsed = _parse(config, raw_issue)
    except contract.ContractError:
        return "impl", "(see the issue)", issue_text
    reqs = ", ".join(parsed.reqs)
    if parsed.e2e_reqs:
        reqs += f"{'. ' if reqs else ''}Proven by the epic's journey, implement only: {', '.join(parsed.e2e_reqs)}"
    if parsed.type == "journey":
        parent = github.parent(issue)
        journeys = contract.section(github.issue(parent["number"]).get("body") or "", "Journeys") if parent else ""
        issue_text += f"\n\n## The epic's journey list\n\n{journeys or '(none found)'}"
    if parsed.type == "fix":
        # The reviewer cannot run the test: the implementer's diagnosis carries its failing output from before the fix.
        found = diagnosis.latest(github.issue_comments(issue))
        issue_text += f"\n\n## The implementer's diagnosis\n\n{found or '(none written)'}"
    criteria = "\n".join(f"{number}. {criterion}" for number, criterion in enumerate(parsed.criteria, 1))
    return parsed.type, reqs or criteria or "(see the issue)", issue_text


def review(ctx: Context, number: int) -> None:
    """The review, and when it leaves comments to fix, the fix, in one container: the reviewer runs first."""
    with sandbox.container(ctx.config, f"review.{pr_key(number)}") as box:
        _review(ctx, number, box)
        _continue(
            ctx,
            "review",
            lambda: snapshot.pull_request(ctx.github, ctx.config, number),
            lambda: fix_comments(ctx, number, box=box),
        )


def _anchored(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The findings that name the deliverable of the ticket they fall under; the rest is outside the review."""
    return [f for f in findings if str(f.get("criterion") or "").strip()]


def _finding_body(finding: dict[str, Any]) -> str:
    """The review comment: the deliverable the finding falls under, then what is wrong."""
    criterion = " ".join(str(finding.get("criterion") or "").split())
    return f"**{criterion}**\n\n{finding['body']}" if criterion else str(finding["body"])


def _review(ctx: Context, number: int, box: sandbox.Box) -> None:
    config, github = ctx.config, ctx.github
    pr = github.pull_request(number)
    sha, head, base = pr["head"]["sha"], pr["head"]["ref"], pr["base"]["ref"]
    issue = _pr_owner(github, head, number)
    _take_ticket_labels(ctx, issue)
    key = f"review-{pr_key(number)}"
    log_path = ctx.log_path(key)
    github.set_status(sha, context=REVIEW_CONTEXT, state="pending", description="Reviewer running")

    # The container has no GitHub access: everything the reviewer reads from GitHub is in its prompt.
    author = _author(pr)
    adopted = _adopted(config, pr)
    ticket_type, claims, issue_text = _review_subject(
        config, github, issue, adopted=adopted, author=author, pr_text=f"{pr.get('title', '')}\n\n{pr.get('body') or ''}"
    )

    workspace.fetch(config)
    outcome = run_step(
        ctx,
        box,
        kind="review",
        key=key,
        inputs={
            "pr": number,
            "head": head,
            "sha": sha,
            "base": base,
            "issue": issue,
            "type": ticket_type,
            "claims": claims,
            "issue_text": issue_text,
            "pr_text": f"{pr.get('title', '')}\n\n{pr.get('body') or ''}",
            "adopted": adopted,
            "author": author,
            "settled": _settled_threads(github, number),
        },
        log_path=log_path,
        take_commits=False,
    )
    verdict = outcome.verdict
    if verdict is None or verdict.get("verdict") not in ("pass", "fail"):
        github.set_status(sha, context=REVIEW_CONTEXT, state="error", description="Reviewer gave no verdict")
        _needs_human(ctx, [number, issue], f"The reviewer gave no usable verdict twice. Log: `{log_path}`")
        ctx.result = "⚠️ no verdict"
        return

    findings = [f for f in verdict.get("findings") or [] if isinstance(f, dict) and f.get("path") and f.get("body")]
    if not adopted:
        anchored = _anchored(findings)
        if findings and not anchored:
            log(f"review #{number}: {len(findings)} findings name no deliverable, dropped")
            verdict = {**verdict, "verdict": "pass"}
        findings = anchored
    if verdict["verdict"] == "pass":
        passed = "Every REQ scenario proven" if config.spec.contract == contract.REQ_IDS else "Every acceptance criterion met"
        github.set_status(sha, context=REVIEW_CONTEXT, state="success", description=passed)
        github.post_review(number, sha=sha, body=f"{REVIEW_HEADER_PASS}\n\n{verdict.get('summary', '')}", comments=[])
        ctx.result = f"✅ green (PR #{number})"
        return

    # The findings become review threads on the diff: the next step of the PR workflow fixes what is open.
    comments = [{"path": str(f["path"]), "line": _line(f.get("line")), "side": "RIGHT", "body": _finding_body(f)} for f in findings]
    github.post_review(number, sha=sha, body=f"{REVIEW_HEADER_FAIL}\n\n{verdict.get('summary', '')}", comments=comments)
    github.set_status(sha, context=REVIEW_CONTEXT, state="failure", description=f"{len(findings)} findings")
    ctx.result = f"❌ red, {len(findings)} findings (PR #{number})"


def _settled_threads(github: GitHub, number: int) -> str:
    """The PR's resolved threads for the next review, each with what became of it; empty without any.

    Without them the reviewer, who sees only the code, reports again what was declined with a reason."""
    lines: list[str] = []
    for thread in github.settled_threads(number):
        last = thread["comments"][-1]
        by_supervisor = last["author"] == github.me()
        # By the text too: the token may belong to a human who comments under the same login.
        if by_supervisor and last["body"].startswith(THREAD_FIXED):
            became = "fixed"
        elif by_supervisor and last["body"].startswith(THREAD_DECLINED):
            became = "declined"
        elif github.trusts(thread["resolved_by"]):
            became = "closed by a human"
        else:
            continue
        where = f"`{thread['path']}:{thread['line']}`" if thread["line"] else f"`{thread['path'] or 'the PR'}`"
        first, *replies = thread["comments"]
        lines.append(f"- **{became}**, at {where}, by {first['author']}: {_indented(first['body'])}")
        lines += [f"  - reply by {reply['author']}: {_indented(reply['body'])}" for reply in replies]
    return "\n".join(lines)


def _indented(text: str, limit: int = 2_000) -> str:
    """A comment inside a list item: cut to `limit`, its further lines indented so that none reads as an item of its own."""
    text = text.strip()
    return (text if len(text) <= limit else text[:limit] + " …").replace("\n", "\n    ")


def _line(value: Any) -> int:
    try:
        return max(1, int(value or 1))
    except (TypeError, ValueError):
        return 1


def _latest_findings(github: GitHub, number: int) -> str:
    reviews = github.api(f"repos/{{repo}}/pulls/{number}/reviews?per_page=100", paginate=True) or []
    # Only the supervisor's own review: anyone can post a text that starts with the header.
    failed = [
        r for r in reviews if (r.get("body") or "").startswith(REVIEW_HEADER_FAIL) and (r.get("user") or {}).get("login") == github.me()
    ]
    if not failed:
        return "(no findings recorded)"
    latest = failed[-1]
    comments = github.api(f"repos/{{repo}}/pulls/{number}/reviews/{latest['id']}/comments?per_page=100") or []
    lines = [latest.get("body", "")]
    lines += [f"- `{c.get('path')}:{c.get('line') or c.get('original_line')}`: {c.get('body')}" for c in comments]
    return "\n".join(lines)


def _claims_of(config: Config, github: GitHub, issue: int | None) -> str:
    """The REQ-IDs a ticket claims (req-ids); acceptance criteria travel with the findings' issue."""
    if issue is None:
        return ""
    try:
        return ", ".join(_parse(config, github.issue(issue)).scenarios)
    except contract.ContractError:
        return ""  # an epic is no ticket: it claims nothing of its own


def _type_of(config: Config, github: GitHub, issue: int | None) -> str:
    """The ticket's type for the gate; empty when it cannot be read."""
    if issue is None:
        return ""
    try:
        return _parse(config, github.issue(issue)).type
    except contract.ContractError:
        return ""


# ── fix-comments ─────────────────────────────────────────────────────────────


def _comment_findings(github: GitHub, number: int, threads: list[dict[str, Any]], *, review_red: bool) -> str:
    """What the fixer has to work off: every open thread (with its id, so it can answer each), and a red review's text."""
    lines: list[str] = []
    for thread in threads:
        where = f"`{thread['path']}:{thread['line']}`" if thread["path"] else "the PR"
        first, *replies = thread["comments"] or [{"author": "?", "body": ""}]
        lines.append(f"- thread `{thread['id']}` at {where}, by {first['author'] or '?'}: {first['body'].strip()}")
        lines += [f"  - reply by {reply['author'] or '?'}: {reply['body'].strip()}" for reply in replies]
    if review_red:
        lines.append(f"\nThe reviewer's last verdict, in full:\n{_latest_findings(github, number)}")
    return "\n".join(lines) or "(no findings recorded)"


def fix_comments(ctx: Context, number: int, *, box: sandbox.Box | None = None) -> None:
    """Work off every open review thread, whoever wrote it, and say per thread what became of it.

    `box`: the container of the review before it (a chain), else one of its own."""
    config, github = ctx.config, ctx.github
    state = github.read_marker(number)[1]
    rounds = state.get("comment_rounds", 0)
    # Counted before the run: a job killed from outside still used its round.
    github.update_marker(number, comment_rounds=rounds + 1)
    pr = github.pull_request(number)
    head, base, sha = pr["head"]["ref"], pr["base"]["ref"], pr["head"]["sha"]
    issue = _pr_owner(github, head, number)
    _take_ticket_labels(ctx, issue)
    key = pr_key(number)
    log_path = ctx.log_path(f"fix-comments-{key}")
    threads = github.trusted_threads(number)
    review_red = github.status_of(sha, REVIEW_CONTEXT) == "failure"

    workspace.fetch(config)
    try:
        outcome = _run(
            ctx,
            box,
            job_id=f"fix-comments.{key}",
            step="review-fix",
            kind="review-fix",
            key=f"fix-comments-{key}",
            inputs={
                "pr": number,
                "issue": issue,
                "head": head,
                "base": base,
                "type": _type_of(config, github, issue),
                "claims": _claims_of(config, github, issue),
                "findings": _comment_findings(github, number, threads, review_red=review_red),
            },
            log_path=log_path,
        )
    except CommandError:
        # Container or infrastructure, nothing was fixed: the round is not used up. Otherwise two
        # such failures in a chain would end in needs-human "comments not worked off".
        github.update_marker(number, comment_rounds=rounds)
        raise
    if not outcome.ok:
        _needs_human(
            ctx,
            [number, issue],
            f"Fixing the review comments: hard gate red (`{outcome.kind}`). Log: `{log_path}`\n\n{_fence(outcome.detail)}",
        )
        ctx.result = f"🛑 gate red (`{outcome.kind}`)"
        return
    if outcome.sha is not None:
        _push(ctx, outcome.sha, head, reason="comment fix")
        _mark_adopted_pushed(config, github, number, pr)
    _answer_threads(github, threads, outcome.extra.get("answers"), outcome.sha)
    if outcome.sha is None and review_red and github.open_thread_count(number) == 0:
        # Every finding was declined: no new head, so the red verdict would stay and only use up the rounds.
        github.set_status(sha, context=REVIEW_CONTEXT, state="pending", description="Findings declined, review runs again")
    ctx.result = "✅ comments addressed, review runs again"
    hand_over_workflows(ctx, [issue, number], workflow_change(outcome), pushed=outcome.sha is not None)


def _answer_threads(github: GitHub, threads: list[dict[str, Any]], answers: Any, sha: str | None) -> None:
    """Reply on every thread the fixer answered and resolve it; the answer is the decision, not the change.

    A comment can be left alone on purpose (wrong, out of scope, not this ticket): the fixer says so in
    its note. That thread is settled as well, or it would keep the review loop open until the rounds are
    spent. Never fails the job: the push is done."""
    by_id = {str(item.get("id")): item for item in answers if isinstance(item, dict)} if isinstance(answers, list) else {}
    for thread in threads:
        answer = by_id.get(thread["id"])
        if answer is None:
            continue
        note = str(answer.get("note") or "").strip()[:500]
        try:
            if answer.get("fixed") is True:
                where = f" in `{sha[:8]}`" if sha else ""
                github.reply_to_thread(thread["id"], f"{THREAD_FIXED}{where}. {note}".strip())
            else:
                github.reply_to_thread(thread["id"], f"{THREAD_DECLINED}: {note or 'no reason given'}")
            github.resolve_thread(thread["id"])
        except CommandError as error:
            log(f"thread {thread['id']} not answered: {error.output[-300:]}")


# ── resolve ──────────────────────────────────────────────────────────────────


def resolve(ctx: Context, number: int) -> None:
    config, github = ctx.config, ctx.github
    state = github.read_marker(number)[1]
    attempt = state.get("resolver_attempts", 0) + 1
    github.update_marker(number, resolver_attempts=attempt)
    pr = github.pull_request(number)
    head, base = pr["head"]["ref"], pr["base"]["ref"]
    key = pr_key(number)
    log_path = ctx.log_path(f"resolve-{key}")

    workspace.fetch(config)
    issue = _pr_owner(github, head, number)
    _take_ticket_labels(ctx, issue)
    outcome = run_in_container(
        ctx,
        kind="resolve",
        key=f"resolve-{key}",
        job_id=f"resolve.{key}",
        inputs={"pr": number, "issue": issue, "head": head, "base": base, "type": _type_of(config, github, issue)},
        log_path=log_path,
    )
    if outcome.kind == "unresolved":
        github.comment(number, f"⚠️ Resolver attempt {attempt}: {outcome.detail}. Log: `{log_path}`")
        ctx.result = f"⚠️ attempt {attempt} not resolved"
        return
    if not outcome.ok:
        github.comment(number, f"⚠️ Resolver attempt {attempt}: gate red (`{outcome.kind}`).\n\n{_fence(outcome.detail)}")
        ctx.result = f"⚠️ attempt {attempt}: gate red (`{outcome.kind}`)"
        return
    if outcome.sha is not None:
        _push(ctx, outcome.sha, head, reason="conflict resolved")
        _mark_adopted_pushed(config, github, number, pr)
    ctx.result = f"🔀 conflict with `{base}` resolved (attempt {attempt})"
    hand_over_workflows(ctx, [_pr_owner(github, head, number), number], workflow_change(outcome), pushed=outcome.sha is not None)


# ── epic end ─────────────────────────────────────────────────────────────────


def _epic(github: GitHub, number: int) -> tuple[dict[str, Any], str]:
    raw = github.issue(number)
    return raw, contract.parse_epic_branch(raw.get("body") or "")


def epic_finish(ctx: Context, number: int) -> None:
    """All sub-issues are done: refactor the epic as a whole (branch-review, then the gate) and open its PR into develop."""
    config, github = ctx.config, ctx.github
    raw, branch = _epic(github, number)
    ctx.labels = _labels_of(raw)
    state = github.read_marker(number)[1]
    attempts = state.get("finish_attempts", 0)
    if attempts >= MAX_JOB_ATTEMPTS:
        _needs_human(ctx, [number], f"Finishing the epic ended {attempts} times without a PR. A human has to look at it.")
        ctx.result = f"🙋 {attempts} attempts without a PR"
        return
    github.update_marker(number, finish_attempts=attempts + 1)
    slug = branch.removeprefix("epic/")
    key = epic_key(number)
    log_path = ctx.log_path(f"epic-finish-{key}")

    workspace.fetch(config)
    outcome = run_in_container(
        ctx,
        kind="branch-review",
        key=f"epic-finish-{key}",
        job_id=f"epic-finish.{key}",
        inputs={"branch": branch, "subject": f"epic #{number}", "slug": slug},
        log_path=log_path,
    )
    if outcome.kind == "conflict":
        _needs_human(ctx, [number], f"`{config.develop}` does not merge into `{branch}` without conflicts.")
        ctx.result = f"🛑 conflict with `{config.develop}`"
        return
    if not outcome.ok and outcome.kind in ("red", "timeout"):
        _needs_human(
            ctx,
            [number],
            f"The hard gate is {outcome.kind} after the refactoring of `{branch}`. Log: `{log_path}`\n\n{_fence(outcome.detail)}",
        )
        ctx.result = f"🛑 gate {outcome.kind}"
        return
    if not outcome.ok:
        raise CommandError(["runner", "epic-finish"], 1, f"{outcome.kind}: {outcome.detail}")
    if outcome.sha is not None:
        workspace.push_protected(config, outcome.sha, branch, github, "branch-review")

    subs = github.sub_issues(number)
    heading = "Journeys" if config.spec.contract == contract.REQ_IDS else "Live verification"
    body = (
        f"Epic #{number}\n\n"
        + "\n".join(f"- #{sub['number']} {sub.get('title', '')}" for sub in subs)
        + f"\n\n## {heading}\n\n{contract.epic_plan(raw.get('body') or '', config.spec.contract) or '(none)'}\n\n"
        "No auto-merge: a human merges once the pipeline, the review and the live review are green."
    )
    pr = github.find_pull_request(head=branch, base=config.develop) or github.create_pull_request(
        head=branch, base=config.develop, title=raw["title"], body=body
    )
    # The epic's marker remembers its PR (a merged one closes the epic); the PR's names the epic, whose text its jobs read.
    github.update_marker(number, pr=pr)
    github.update_marker(pr, epic=number)
    ctx.result = f"📦 PR #{pr} into `{config.develop}` open"
    _note_flaky(github, pr, outcome)
    hand_over_workflows(ctx, [number, pr], workflow_change(outcome), pushed=outcome.sha is not None)


def _collect_ci(github: GitHub, pr: int, red: list[str], ci_dir: Path) -> None:
    """For the pr-fix job: per red check its failed-step log, per run its test-report artifacts.

    Laid out as runner/ci.py reads it. The container has no GitHub access.
    """
    ci_dir.mkdir(parents=True, exist_ok=True)
    links = github.check_links(pr)
    checks: list[dict[str, Any]] = []
    runs: set[str] = set()
    for name in red:
        entry: dict[str, Any] = {"name": name}
        match = re.search(r"/actions/runs/(\d+)/job/(\d+)", links.get(name, ""))
        if match:
            run_id, job_id = match.groups()
            (ci_dir / "logs").mkdir(exist_ok=True)
            (ci_dir / "logs" / f"{job_id}.log").write_text(github.failed_log(run_id, job_id)[-2_000_000:], encoding="utf-8")
            entry.update(run_id=int(run_id), job_id=int(job_id), log=f"logs/{job_id}.log")
            runs.add(run_id)
        checks.append(entry)
    for run_id in sorted(runs):
        github.download_test_reports(run_id, ci_dir / "artifacts" / run_id)
    (ci_dir / "checks.json").write_text(json.dumps(checks, indent=2), encoding="utf-8")


def _live_report(github: GitHub, number: int) -> str:
    """The verdict the live review left on the PR: what its failed check says, lines laid out as a failed-step log."""
    comments = github.api(f"repos/{{repo}}/issues/{number}/comments?per_page=100", paginate=True) or []
    # Only the supervisor's own comment: anyone can post a text that starts with the header.
    mine = [
        item
        for item in comments
        if (item.get("body") or "").startswith("🔎 **Live verification") and (item.get("user") or {}).get("login") == github.me()
    ]
    text = (mine[-1].get("body") if mine else "") or "The live review failed; its verdict is not on the PR."
    return "\n".join(f"{LIVE_CONTEXT}\tlive review\t{line}" for line in text.splitlines() if line.strip())


def pipeline_error_fix(ctx: Context, number: int, red: list[str]) -> None:
    """One fix round on every red check of a PR, whichever pipeline job failed (the live review is one of them).

    The attempts are counted per check: the tick sends a PR whose check was fixed `check_fix_attempts`
    times and is still red to a human. The round history (`fix_rounds`) is for the fixer: it is told when
    its last round left the same findings.
    """
    config, github = ctx.config, ctx.github
    pr = github.pull_request(number)
    head, base = pr["head"]["ref"], pr["base"]["ref"]
    issue = _pr_owner(github, head, number)
    _take_ticket_labels(ctx, issue)
    never = github.checks_that_never_ran(number, red)
    if never:
        # Before the round is counted or a container started: there is nothing to fix.
        _needs_human(
            ctx,
            [number, issue],
            f"CI could not run: {', '.join(f'`{name}`' for name in never)} ended without running a single step. "
            "That is not a code problem (typically an exhausted GitHub Actions budget or spending limit, a failed payment, or no runner "
            "available); there is no log, so a fixer could only guess. No fix round was used. "
            f"Fix the Actions problem and re-run the workflow, then remove `{NEEDS_HUMAN}`.",
        )
        ctx.result = f"🙋 CI did not run its jobs ({', '.join(never)})"
        return
    state = github.read_marker(number)[1]
    attempts = {**state.get("fix_attempts", {})}
    previous_attempts = dict(state.get("fix_attempts", {}))
    previous_rounds = list(state.get("fix_rounds", []))
    for name in red:
        attempts[name] = attempts.get(name, 0) + 1
    rounds = [*state.get("fix_rounds", []), {"red": red}]
    github.update_marker(number, fix_attempts=attempts, fix_rounds=rounds)
    history = [entry["digest"] for entry in rounds[:-1] if isinstance(entry, dict) and entry.get("digest")]
    previous_diff = ""
    if state.get("last_fix_range"):
        previous_diff = run(["git", "-C", str(config.repo_dir), "diff", state["last_fix_range"]], check=False).stdout[-20_000:]

    key = f"pipeline-error-fix-{pr_key(number)}"
    log_path = ctx.log_path(key)
    ci_dir = ctx.job_dir(key) / "ci"
    _collect_ci(github, number, red, ci_dir)
    if LIVE_CONTEXT in red:
        # No CI log: the verifier's own report is the finding. Laid out as ci.py reads a failed-step log.
        (ci_dir / "logs").mkdir(parents=True, exist_ok=True)
        (ci_dir / "logs" / f"{LIVE_CONTEXT}.log").write_text(_live_report(github, number), encoding="utf-8")
        checks = json.loads((ci_dir / "checks.json").read_text(encoding="utf-8"))
        for entry in checks:
            if entry.get("name") == LIVE_CONTEXT:
                entry["log"] = f"logs/{LIVE_CONTEXT}.log"
        (ci_dir / "checks.json").write_text(json.dumps(checks, indent=2), encoding="utf-8")
    workspace.fetch(config)
    before = workspace.rev(config, f"origin/{head}")
    outcome = run_in_container(
        ctx,
        kind="pr-fix",
        key=key,
        job_id=f"pipeline-error-fix.{pr_key(number)}",
        inputs={
            "pr": number,
            "branch": head,
            "base": base,
            "round": len(rounds),
            "red": red,
            "history": history,
            "previous_diff": previous_diff,
        },
        log_path=log_path,
        ci_dir=ci_dir,
    )
    if outcome.extra.get("digest"):
        rounds[-1] = {**rounds[-1], "digest": str(outcome.extra["digest"])}
        github.update_marker(number, fix_rounds=rounds)

    if outcome.kind in ("no-progress", "preexisting"):
        reason = (
            "Two fix rounds in a row left the same findings."
            if outcome.kind == "no-progress"
            else f"Pre-existing: these findings are red on `{config.develop}` too and do not belong in this PR."
        )
        _needs_human(ctx, [number, issue], f"{reason} Log: `{log_path}`\n\n{_fence(outcome.detail)}")
        ctx.result = f"🙋 round {len(rounds)}: {'no progress' if outcome.kind == 'no-progress' else 'pre-existing'}"
        return
    if outcome.kind == "empty" or (outcome.ok and outcome.sha is None):
        change = workflow_change(outcome)
        if change is not None and outcome.sha is None:
            # The fix needed only a workflow file, which the loop may not push: no round was used.
            github.update_marker(number, fix_attempts=previous_attempts, fix_rounds=previous_rounds)
            ctx.result = f"🙋 round {len(rounds)} needs a workflow change the loop may not push"
        else:
            ctx.result = f"⚠️ round {len(rounds)} ({', '.join(red)}) changed nothing"
        hand_over_workflows(ctx, [issue, number], change, pushed=False)
        return
    if not outcome.ok:
        raise CommandError(["runner", "pr-fix"], 1, f"{outcome.kind}: {outcome.detail}")
    assert outcome.sha is not None
    try:
        _push(ctx, outcome.sha, head, reason=f"fix round {len(rounds)}")
    except WorkflowScopeRejected as error:
        # GitHub refused the push because the fix touches workflow files. Not retryable, not an infra failure:
        # hand it to a human with the reason and give the attempt back, so the limit is not spent on it.
        github.update_marker(number, fix_attempts=previous_attempts, fix_rounds=previous_rounds)
        report_workflow_scope(ctx, [number], error)
        ctx.result = "🙋 push refused: the fix needs a workflow file"
        return
    _mark_adopted_pushed(config, github, number, pr)
    github.update_marker(number, last_fix_range=f"{before}..{outcome.sha}")
    local = "green" if outcome.gate_ok else f"red (`{outcome.detail}`)"
    ctx.result = (
        f"🔧 round {len(rounds)} pushed: {outcome.extra.get('findings', '?')} findings from {', '.join(red)}, local re-check {local}"
    )
    hand_over_workflows(ctx, [issue, number], workflow_change(outcome))


# ── descriptions and the live review ─────────────────────────────────────────


def _deliverables_of_subs(config: Config, github: GitHub, epic: int) -> list[str]:
    """What the epic's tickets had to deliver: their scenarios, or their criteria prefixed with the ticket."""
    items: list[str] = []
    for sub in github.sub_issues(epic):
        try:
            parsed = _parse(config, sub)
        except contract.ContractError:
            continue
        items += list(parsed.scenarios) or [f"#{sub['number']}: {criterion}" for criterion in parsed.criteria]
    return items


def _deliverable_lines(config: Config, items: list[str]) -> str:
    if config.spec.contract == contract.REQ_IDS:
        return "\n".join(f"- `{item}`" for item in dict.fromkeys(items)) or "- (no REQ-IDs)"
    return "\n".join(f"- {item}" for item in dict.fromkeys(items)) or "- (none)"


def _checks_lines(checks: dict[str, str]) -> str:
    return "\n".join(f"- {name}: {conclusion}" for name, conclusion in sorted(checks.items())) or "- (none)"


def _describe(
    ctx: Context,
    box: sandbox.Box,
    *,
    marker_number: int,
    pr_number: int,
    subject: str,
    key: str,
    deliverables: list[str],
    owner: int,
    epic: bool = False,
    found: str = "",
) -> None:
    """Have the `pr` skill write the PR text once CI is green; the issue link line stays on top.

    `found`: a fix's diagnosis, which the describer cannot read on GitHub itself."""
    config, github = ctx.config, ctx.github
    pr = github.pull_request(pr_number)
    sha = pr["head"]["sha"]
    log_path = ctx.log_path(f"describe-{key}")
    workspace.fetch(config)
    outcome = run_step(
        ctx,
        box,
        kind="pr-describe",
        key=f"describe-{key}-{sha[:8]}",
        inputs={
            "subject": subject,
            "branch": pr["head"]["ref"],
            "sha": sha,
            "pr": pr_number,
            "deliverables": _deliverable_lines(config, deliverables),
            "checks": _checks_lines(github.pr_checks(pr_number)),
            "diagnosis": found,
        },
        log_path=log_path,
        take_commits=False,
    )
    if not outcome.ok:
        raise CommandError(["runner", "pr-describe"], 1, f"{outcome.kind}: {outcome.detail}")
    text = (outcome.job_dir / "pr-body.md").read_text(encoding="utf-8").strip()
    adopted = _adopted(config, pr)
    if adopted:
        # The bot owns the PR body: the description lands as a comment instead.
        github.comment(pr_number, f"📝 **PR description (ticketloop)**\n\n{text}")
    else:
        lines = (pr.get("body") or "").splitlines()
        head = lines[0] if lines and re.match(r"(Closes|Epic) #\d+", lines[0]) else ""
        # A fix's evidence (_pr_body) stays next to the issue link: it is the supervisor's, not the describer's.
        proof = next((line for line in lines if line.startswith("Evidence: `")), "")
        head = f"{head}\n\n{proof}" if head and proof else head
        # The provenance block survives the new description (provenance.py).
        block = provenance.block_for(github, owner, grafana_url=config.grafana_url, epic=epic)
        github.set_pull_request_body(pr_number, provenance.with_block(f"{head}\n\n{text}\n".lstrip(), block))
    github.update_marker(marker_number, described=True)
    recommendation = str((outcome.verdict or {}).get("recommendation", ""))
    ctx.result = f"📝 written, recommendation `{recommendation or 'unknown'}`"


def _ticket_deliverables(config: Config, github: GitHub, issue: int | None) -> tuple[list[str], str]:
    """What the ticket behind a standalone PR had to deliver, and its body."""
    if issue is None:
        return [], ""
    raw = github.issue(issue)
    body = raw.get("body") or ""
    try:
        return list(_parse(config, raw).deliverables), body
    except contract.ContractError:
        return [], body


@dataclass(frozen=True)
class _Subject:
    """What a PR is about, for the description and the live review: its ticket, (an epic's own PR) the epic, or an adopted bot PR."""

    text: str
    deliverables: list[str]
    # Whose provenance block the PR text carries (the ticket, or the epic).
    owner: int
    epic: bool
    # What must hold, in the text of the issue.
    plan: str
    # An adopted PR has no ticket: its description is a comment and its live review follows the smoke flow.
    adopted: bool = False
    # The ticket's type, when there is one ticket: a `fix` is described and verified with its diagnosis.
    ticket_type: str = ""
    diagnosis: str = ""


def _subject_of(ctx: Context, number: int) -> _Subject:
    config, github = ctx.config, ctx.github
    pr = github.pull_request(number)
    head = pr["head"]["ref"]
    if _adopted(config, pr):
        body = f"{pr.get('title', '')}\n\n{pr.get('body') or ''}".strip()
        return _Subject(
            text=f"adopted dependency PR #{number}",
            deliverables=["The project's smoke flow holds on the running app."],
            owner=number,
            epic=False,
            plan=body or "(the PR has no text)",
            adopted=True,
        )
    epic_number = github.read_marker(number)[1].get("epic") if head.startswith("epic/") else None
    if epic_number is not None:
        raw = github.issue(epic_number)
        return _Subject(
            text=f"epic #{epic_number}",
            deliverables=_deliverables_of_subs(config, github, epic_number),
            owner=epic_number,
            epic=True,
            plan=contract.epic_plan(raw.get("body") or "", config.spec.contract),
        )
    issue = contract.issue_number_of_branch(head)
    deliverables, body = _ticket_deliverables(config, github, issue)
    # A standalone ticket has no plan of its own; its whole text says what must hold.
    plan = contract.epic_plan(body, config.spec.contract) or body
    ticket_type = _type_of(config, github, issue) if issue is not None else ""
    found = diagnosis.latest(github.issue_comments(issue)) if ticket_type == "fix" and issue is not None else ""
    if ticket_type == "fix":
        plan += f"\n\n## The implementer's diagnosis\n\n{found or '(none written)'}"
    return _Subject(
        text=f"ticket #{issue}" if issue is not None else f"PR #{number}",
        deliverables=deliverables,
        owner=issue if issue is not None else number,
        epic=False,
        plan=plan,
        ticket_type=ticket_type,
        diagnosis=found,
    )


# ── pr-describe ──────────────────────────────────────────────────────────────


def pr_describe(ctx: Context, number: int) -> None:
    """The description, then the live review in the same container (describe judges nothing of it)."""
    with sandbox.container(ctx.config, f"pr-describe.{pr_key(number)}") as box:
        _pr_describe(ctx, box, number)
        _continue(
            ctx,
            "pr-describe",
            lambda: snapshot.pull_request(ctx.github, ctx.config, number),
            lambda: live_review(ctx, number, box=box),
        )


def _pr_describe(ctx: Context, box: sandbox.Box, number: int) -> None:
    subject = _subject_of(ctx, number)
    _describe(
        ctx,
        box,
        marker_number=number,
        pr_number=number,
        subject=subject.text,
        key=pr_key(number),
        deliverables=subject.deliverables,
        owner=subject.owner,
        epic=subject.epic,
        found=subject.diagnosis,
    )


# ── live-review ──────────────────────────────────────────────────────────────


def _live_row(step: dict, urls: dict[str, str] | None = None) -> str:
    """One table row of the live verdict; `ok: null` is a step the epic marks as not verifiable live."""
    ok = step.get("ok")
    symbol = "⏭️" if "ok" in step and ok is None else "✅" if ok is True else "❌"
    proves = f"`{step['req']}`" if step.get("req") else str(step.get("criterion", ""))
    return (
        f"| {symbol} | {proves} | {step.get('step', '')} | {step.get('expected', '')} | {step.get('observed', '')} "
        f"| {evidence.links(step.get('evidence'), urls or {})} |"
    )


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _status_reason(verdict: dict[str, Any]) -> str:
    """The verdict's reason for the commit status, in one line (GitHub caps it at 140 characters)."""
    if not verdict:
        return ""
    summary = _one_line(verdict.get("summary") or "")
    if summary:
        return summary
    for step in verdict.get("steps") or []:
        if not isinstance(step, dict) or step.get("ok") is not False:
            continue
        reason = _one_line(step.get("observed") or step.get("unreachable_reason") or "")
        if reason:
            label = _one_line(step.get("req") or step.get("criterion") or "")
            return f"{label}: {reason}" if label else reason
        name = _one_line(step.get("step") or "")
        if name:
            return name
    return ""


def _proposal_note(evidence_dir: Path) -> str:
    """A comment line pointing at the verifier's proposals for the project's verify skill, if it wrote any."""
    proposals = evidence_dir / "skill-proposals.md"
    if not proposals.exists():
        return ""
    note = f"\n🗺️ Proposals for the verify skill: `{proposals}`"
    try:
        content = proposals.read_text(encoding="utf-8")
    except OSError:
        return note
    if not content:
        return note
    if len(content) > 60_000:
        content = content[:60_000] + "\n… (cut)\n"
    return f"{note}\n\n<details><summary>Content</summary>\n\n{content}\n\n</details>"


def _live(
    ctx: Context,
    *,
    marker_number: int,
    pr_number: int,
    subject: str,
    key: str,
    deliverables: list[str],
    plan: str,
    box: sandbox.Box | None,
    adopted: bool = False,
    ticket_type: str = "",
) -> None:
    """The independent live verification of one head; the verdict is a PR comment and a status.

    A verification that fails is a red check (`live-verification`); the PR workflow sends it to a human, never
    to the pipeline fixer. A quota hit is not a verdict: the verifier model pauses and the next tick tries again.

    `box`: the container of the description before it (a chain), else one of its own."""
    config, github = ctx.config, ctx.github
    pr = github.pull_request(pr_number)
    branch, sha = pr["head"]["ref"], pr["head"]["sha"]
    state = github.read_marker(marker_number)[1]
    previous_live = dict(state.get("live", {}))
    previous_attempts = dict(state.get("live_attempts", {}))
    live = {**previous_live, sha: "running"}
    attempts = previous_attempts.get(sha, 0)
    github.update_marker(marker_number, live=live, live_attempts={**previous_attempts, sha: attempts + 1})

    log_path = ctx.log_path(f"live-verify-{key}")
    workspace.fetch(config)
    outcome = _run(
        ctx,
        box,
        job_id=f"live-review.{key}",
        step="live-verify",
        kind="live-verify",
        key=f"live-verify-{key}-{sha[:8]}",
        inputs={
            "subject": subject,
            "branch": branch,
            "sha": sha,
            "pr": pr_number,
            "deliverables": "\n".join(f"- {item}" for item in deliverables) if adopted else _deliverable_lines(config, deliverables),
            "plan": plan or "(none)",
            "adopted": adopted,
            "type": ticket_type,
        },
        log_path=log_path,
        take_commits=False,
    )
    if outcome.kind == "rate-limit":
        retry_after = _pause_models(ctx, "live-review")
        github.update_marker(marker_number, retry_after=retry_after, live=previous_live, live_attempts=previous_attempts)
        ctx.result = "⏸️ model quota exhausted"
        github.comment(
            pr_number,
            f"⏸️ Live verification `{ctx.run_id}`: model quota exhausted, not the PR's fault. Next attempt no earlier "
            f"than {time.strftime('%Y-%m-%d %H:%M', time.localtime(retry_after))}. Log: `{log_path}`\n\n"
            f"{_fence(outcome.detail, 1500)}",
        )
        return
    verdict = outcome.verdict or {}
    evidence_dir = outcome.job_dir / "evidence"
    shots = evidence.images(evidence_dir, verdict)
    coverage = evidence.coverage(verdict, {path.name for path in shots}) if verdict else None
    outcome_label = str(verdict.get("verdict", "")).upper()
    if verdict:
        outcome_label = evidence.judged(outcome_label, coverage)
    passed = outcome_label in ("PASS", "PASS+NOTES")
    reason = _status_reason(verdict)
    summary = str(verdict.get("summary") or "").strip()
    if not verdict and outcome.detail.strip():
        summary = f"The verifier gave no verdict. Tail of its output:\n\n{_fence(outcome.detail.strip(), 1800)}"
    urls = evidence.upload(github, config.evidence_repo, shots, f"pr-{pr_number}/{sha[:8]}-{ctx.run_id}") if config.evidence_repo else {}
    missing = len(shots) - len(urls) if config.evidence_repo else 0

    rows = [_live_row(step, urls) for step in verdict.get("steps") or [] if isinstance(step, dict)]
    proves = "REQ" if config.spec.contract == contract.REQ_IDS else "Criterion"
    table = f"| | {proves} | Step | Expected | Observed | Evidence |\n|---|---|---|---|---|---|\n" + "\n".join(rows) if rows else ""
    ui = f"{evidence.coverage_table(coverage, urls)}\n\n" if verdict else ""
    gallery = f"{evidence.gallery(urls)}\n\n" if urls else ""
    failed_uploads = f"⚠️ {missing} screenshot(s) not uploaded to `{config.evidence_repo}` (see the log).\n\n" if missing else ""
    comment = github.comment(
        pr_number,
        f"🔎 **Live verification `{outcome_label or 'NO VERDICT'}`** for `{sha[:8]}`\n\n{summary}\n\n{table}\n\n"
        f"{ui}{gallery}{failed_uploads}"
        f"Evidence on the agent server: `{evidence_dir}` · log: `{log_path}`"
        f"{_proposal_note(evidence_dir)}",
    )
    if verdict and not adopted:
        comment_url = comment.get("html_url", "") if isinstance(comment, dict) else ""
        section = evidence.body_section(coverage, urls, sha=sha, comment_url=comment_url, verdict=verdict)
        github.set_pull_request_body(pr_number, evidence.with_section(github.pull_request(pr_number).get("body") or "", section))
    github.set_status(
        sha,
        context=LIVE_CONTEXT,
        state="success" if passed else "failure",
        description=reason or (_one_line(outcome.detail)[:140] if outcome.detail else outcome_label) or "no usable verdict",
    )
    github.update_marker(marker_number, live={**live, sha: "pass" if passed else "fail"})
    ctx.result = f"{'✅' if passed else '❌'} `{outcome_label or 'NO VERDICT'}` for `{sha[:8]}`"


def live_review(ctx: Context, number: int, *, box: sandbox.Box | None = None) -> None:
    """The independent live verification of a main PR's head, whether a standalone task's or the epic's."""
    subject = _subject_of(ctx, number)
    _live(
        ctx,
        marker_number=number,
        pr_number=number,
        subject=subject.text,
        key=pr_key(number),
        deliverables=subject.deliverables,
        plan=subject.plan,
        box=box,
        adopted=subject.adopted,
        ticket_type=subject.ticket_type,
    )


# ── sentry-triage ────────────────────────────────────────────────────────────


def sentry_triage(ctx: Context, number: int) -> None:
    """Sort a `sentry:triage` ticket into a defect, which becomes a fix ticket for the loop, or noise, archived in Sentry.

    The triager sees the Sentry issue's latest event scrubbed (sentry.scrub); the ticket gets technical data and
    what the triager wrote, redacted once more (ADR-0014)."""
    config, github = ctx.config, ctx.github
    ticket = github.issue(number)
    issue_id = sentry.linked_id(ticket.get("body"))
    if issue_id is None:
        raise CommandError(["sentry-triage"], 1, f"#{number} names no Sentry issue (no `<!-- sentry:<id> -->` line)")
    client = sentry.Sentry(config.spec.sentry.url, config.spec.sentry.org, config.sentry_token)
    issue = client.issue(issue_id)
    event = client.latest_event(issue_id)
    technical = sentry.technical(issue, event)
    me = github.me()
    comments = [
        f"{comment['user']['login']}: {comment.get('body', '').strip()}"
        for comment in github.issue_comments(number)
        if comment.get("user", {}).get("login") != me and github.trusts(comment.get("user", {}).get("login", ""))
    ]
    log_path = ctx.log_path(f"triage-{issue_key(number)}")
    outcome = run_in_container(
        ctx,
        kind="sentry-triage",
        key=f"triage-{issue_key(number)}",
        job_id=f"sentry-triage.{issue_key(number)}",
        inputs={
            "title": sentry.redact(str(issue.get("title") or "")),
            "technical": technical,
            "event": sentry.event_text(event),
            "comments": "\n\n".join(comments),
        },
        log_path=log_path,
        take_commits=False,
    )
    if outcome.kind == "rate-limit":
        github.update_marker(number, retry_after=_pause_models(ctx, "sentry-triage"))
        ctx.result = "⏸️ model quota exhausted"
        return
    verdict = outcome.verdict or {}
    if not outcome.ok or verdict.get("verdict") not in ("defect", "noise"):
        raise CommandError(["runner", "sentry-triage"], 1, f"{outcome.kind}: {outcome.detail}")
    reason = sentry.redact(str(verdict.get("reason") or "").strip())
    for stale in (sentry.NOISE, sentry.SYNCED):
        github.remove_label(number, stale)
    if verdict["verdict"] == "noise":
        client.archive(issue_id)
        github.comment(number, f"🔕 **Sentry triage: noise** (run `{ctx.run_id}`). Archived in Sentry until it escalates.\n\n{reason}")
        github.add_labels(number, sentry.NOISE, sentry.SYNCED)
        github.remove_label(number, sentry.TRIAGE)
        github.close_not_planned(number)
        ctx.result = "🔕 noise, archived in Sentry"
        return
    github.edit_issue(number, title=_defect_title(verdict, ticket), body=defect_body(ticket.get("body") or "", verdict, technical))
    github.set_issue_type(number, contract.BUG)
    github.comment(number, f"🐞 **Sentry triage: defect** (run `{ctx.run_id}`). The loop fixes it.\n\n{reason}")
    github.remove_label(number, sentry.TRIAGE)
    github.add_labels(number, *config.spec.sentry.labels, READY)
    ctx.result = "🐞 defect, ready for the loop"


def _defect_title(verdict: dict[str, Any], ticket: dict[str, Any]) -> str:
    title = sentry.redact(" ".join(str(verdict.get("title") or "").split()))[:120]
    return title or str(ticket.get("title") or "")


def defect_body(body: str, verdict: dict[str, Any], technical: str) -> str:
    """The fix ticket a defect becomes (a Bug, contract.py): the triager's text, the Sentry data, the link kept."""
    found = re.search(r"<!-- sentry:[^>]*-->", body)
    link = found.group(0) if found else ""
    history = [line for line in body.splitlines() if line.startswith("This Sentry issue ")]

    def text(key: str) -> str:
        return sentry.redact(str(verdict.get(key) or "").strip())

    parts = [
        link,
        "## Observed",
        text("observed") or "See the Sentry data below.",
        "## Expected",
        text("expected") or "The error no longer occurs.",
    ]
    if text("steps"):
        parts += ["## Steps to reproduce", text("steps")]
    parts += ["## Sentry", "\n\n".join([*history, technical])]
    return "\n\n".join(part for part in parts if part) + "\n"
