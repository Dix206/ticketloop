"""One tick over every project: snapshot → decide → share the slots → execute. Takes seconds."""

from __future__ import annotations

import dataclasses
import fcntl
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ticketloop import (
    deploy,
    housekeeping,
    jobs,
    metrics,
    observe,
    picture,
    pool,
    prices,
    projects,
    sandbox,
    sentry_sync,
    snapshot,
    workspace,
)
from ticketloop.config import Config, CoreConfig
from ticketloop.engine import candidates
from ticketloop.github import GitHub
from ticketloop.model import (
    JOB_KINDS,
    LIVE_CONTEXT,
    NEEDS_HUMAN,
    READY,
    READY_FOR_MERGE,
    RUNNING,
    Action,
    Snapshot,
    backmerge_branch,
)
from ticketloop.shell import CommandError, log


@contextmanager
def tick_lock(state_dir: Path, *, wait: bool = False) -> Iterator[bool]:
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "tick.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def tick(core: CoreConfig, *, dry_run: bool = False, finished: str | None = None) -> dict[str, list[Action]]:
    """`finished`: `<project>:<job id>` of the job whose last lines started this tick
    (jobs.follow_up). Such a tick first waits until that job's unit is gone, so it counts as
    finished and its id can be launched again; then it waits for a running tick instead of
    skipping: that one may have seen the job still live."""
    if finished is not None:
        project, _, job_id = finished.partition(":")
        if not jobs.wait_until_gone(project, job_id):
            log(f"{finished} still live; this tick counts it as running")
    with tick_lock(core.state_dir, wait=finished is not None) as acquired:
        if not acquired:
            log("another tick is running; skipping")
            return {}
        configs, problems = projects.load_all(core)
        for problem in problems:
            log(f"project {problem.name} paused: {problem.reason}")
        return run_tick(core, configs, dry_run=dry_run, paused_projects=tuple(problem.name for problem in problems))


@dataclass
class _Plan:
    config: Config
    github: GitHub
    snap: Snapshot
    actions: list[Action]
    want: pool.Want


def run_tick(
    core: CoreConfig, configs: Sequence[Config], *, dry_run: bool = False, paused_projects: Sequence[str] = ()
) -> dict[str, list[Action]]:
    now = time.time()
    live = {config.project: jobs.live_jobs(config.project) for config in configs}
    held: frozenset[str] = frozenset()
    if not dry_run:
        for config in configs:
            # Before deciding: a crashed job's container must not hold a slot volume.
            sandbox.remove_orphans(config, live[config.project])
        try:
            held = deploy.step(core, configs, live)
        except (CommandError, OSError) as error:
            # Deploying is never a reason to stop the loop.
            log(f"deploy step skipped: {error}")

    paused = pool.paused_models(core.state_dir, now)
    plans: list[_Plan] = []
    for config in configs:
        github = GitHub(config.repo, config.token)
        try:
            snap = snapshot.build(github, config, live[config.project])
            if config.flows_pr:
                # `workflowChanges`: whether the drawn workflow differs from the one on the integration branch.
                snap = dataclasses.replace(snap, flows_outdated=_flows_outdated(config, github))
        except CommandError as error:
            log(f"{config.project}: snapshot failed, skipped this tick: {error}")
            continue
        actions, in_flight, new = candidates(snap, config)
        startable_in_flight = pool.startable(in_flight, config, paused)
        startable_new = pool.startable(new, config, paused)
        for action in [*in_flight, *new]:
            if action not in startable_in_flight and action not in startable_new:
                log(f"{config.project}: {action.kind} #{action.target} waits: a model it needs is paused")
        if config.project in held:
            for action in [*startable_in_flight, *startable_new]:
                log(f"{config.project}: held for deploy: {action.kind} #{action.target}")
            startable_in_flight, startable_new = [], []
        plans.append(_Plan(config, github, snap, actions, pool.Want(config.project, tuple(startable_in_flight), tuple(startable_new))))

    free = core.slots - sum(len(jobs_) for jobs_ in live.values())
    state = pool.read_state(core.state_dir)
    picked, next_state = pool.allocate([plan.want for plan in plans], free=free, state=state, now=now)

    done: dict[str, list[Action]] = {}
    for plan in plans:
        todo = plan.actions + picked.get(plan.config.project, [])
        for action in todo:
            log(f"{'[dry-run] ' if dry_run else ''}{plan.config.project}: {action.kind} #{action.target} {action.detail}".rstrip())
            observe.emit("tick.decided", plan.config.project, kind=action.kind, target=action.target, detail=action.detail, dry_run=dry_run)
            if not dry_run:
                execute(action, plan.github, plan.config, plan.snap)
        done[plan.config.project] = todo

    if not dry_run:
        try:
            pool.write_state(core.state_dir, next_state)
        except OSError as error:
            log(f"slot pool state not written: {error}")
        for plan in plans:
            try:
                if plan.want.in_flight or plan.want.new:
                    sandbox.prewarm(plan.config)
                else:
                    sandbox.discard_warm(plan.config)
            except CommandError as error:
                log(f"{plan.config.project}: prewarm skipped: {error}")
        _write_metrics(core, configs, plans, paused_projects)
        housekeeping.run(core, configs)
        sentry_sync.run(core, configs)
    return done


def _write_metrics(core: CoreConfig, configs: Sequence[Config], plans: Sequence[_Plan], paused_projects: Sequence[str]) -> None:
    """The live state for the monitoring stack (metrics.py); never a reason to stop the loop."""
    if metrics.metrics_dir() is None:
        return
    try:
        snaps = {plan.config.project: plan.snap for plan in plans}
        states = [metrics.ProjectState(config.project, config.repo, snapshot=snaps.get(config.project)) for config in configs]
        states += [metrics.ProjectState(name, "", paused=True) for name in paused_projects]
        # Read again: the jobs this tick launched are live now, and their files must stay.
        live = {config.project: jobs.live_jobs(config.project) for config in configs}
        now = time.time()
        metrics.write_tick(
            projects=states,
            slots=core.slots,
            live=live,
            pauses=pool.pauses(core.state_dir, now),
            now=now,
            model_prices=prices.load(core.root),
        )
    except Exception as error:  # noqa: BLE001 - monitoring is a side channel (ADR-0009)
        log(f"metrics not written: {error!r}")


def _flows_outdated(config: Config, github: GitHub) -> bool:
    try:
        return picture.outdated(config, github)
    except (CommandError, OSError) as error:
        log(f"{config.project}: flow picture not compared: {error}")
        return False


def execute(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    if action.kind in JOB_KINDS:
        jobs.launch(action, config)
        return
    handler = {
        "update-workflow-chart": _update_workflow_chart,
        "close-issue": _close_issue,
        "mark-flows-pr": _mark_flows_pr,
        "recover-crashed": _recover_crashed,
        "reject-contract": _reject_contract,
        "needs-human": _needs_human,
        "update-branch": _update_branch,
        "merge-sub-pr": _merge_sub_pr,
        "discard": _discard,
        "mark-ready": _mark_ready,
        "unmark-ready": _unmark_ready,
        "request-rebase": _request_rebase,
        "close-adopted-stale": _close_adopted_stale,
        "back-merge": _back_merge,
    }[action.kind]
    handler(action, github, config, snap)


def _update_workflow_chart(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """Keep the bot PR in line with the drawing (picture.py); never a reason to stop the loop."""
    try:
        picture.propose(config, github)
    except (CommandError, OSError) as error:
        log(f"{config.project}: flows PR skipped: {error}")


def _close_issue(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """A human merged the PR of a task or of an epic: close the issue. The loop ends here for it."""
    epic = next((e for e in snap.epics if e.number == action.target), None)
    for label in (RUNNING, READY):
        github.remove_label(action.target, label)
    if epic is None:
        github.close_issue(action.target, "✅ PR merged, ticket done (ticketloop).")
        return
    github.update_marker(action.target, merged=True)
    github.close_issue(
        action.target,
        f"✅ Epic PR merged into `{config.develop}`. The loop ends here; releasing `{config.develop}` stays a human decision.",
    )


def _mark_flows_pr(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    github.set_status(str(action.extra["sha"]), context=LIVE_CONTEXT, state="success", description=action.detail)


def _recover_crashed(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """agent:running without a live job: the run died. Discard its branch, put the ticket back."""
    ticket = next((t for t in snap.tickets if t.number == action.target), None)
    if ticket is not None and not ticket.has_open_pr:
        github.delete_branch(ticket.branch)
    github.remove_label(action.target, RUNNING)
    github.add_labels(action.target, READY)
    github.comment(action.target, "♻️ Run without a live process found: branch discarded, back to `agent:ready`.")


def _reject_contract(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    github.remove_label(action.target, READY)
    github.add_labels(action.target, NEEDS_HUMAN)
    github.comment(
        action.target,
        f"🛑 Ticket contract violated: {action.detail}\n\n"
        + (f"Format: `{config.spec.contract_doc}`. " if config.spec.contract_doc else "")
        + f"After fixing it, remove `{NEEDS_HUMAN}` and set `{READY}`.",
    )


def _needs_human(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """The label on the target and on what it belongs to (a PR's issue, an epic's PR), and one comment that says why."""
    github.add_labels(action.target, NEEDS_HUMAN)
    github.comment(action.target, f"🙋 `{NEEDS_HUMAN}`: {action.detail}")
    pr = next((p for p in snap.pull_requests if p.number == action.target), None)
    if pr is not None:
        owner = pr.issue_number if pr.issue_number is not None else pr.epic_number
        if owner is not None:
            github.add_labels(owner, NEEDS_HUMAN)
    epic = next((e for e in snap.epics if e.number == action.target), None)
    if epic is not None and epic.pr is not None:
        github.add_labels(epic.pr.number, NEEDS_HUMAN)


def _update_branch(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    pr = next(p for p in snap.pull_requests if p.number == action.target)
    try:
        if pr.kind == "epic":
            # The epic branch is protected: the supervisor merges the integration branch into it itself.
            workspace.merge_into_protected(config, github, branch=pr.head, base=config.develop)
        else:
            github.update_branch(pr.number, head_sha=pr.head_sha)
    except CommandError as error:
        # A conflict shows up as `dirty` in the next snapshot and goes to the resolver.
        log(f"update-branch #{pr.number} failed: {error.output[-300:]}")


def _merge_sub_pr(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """agent-review green on the head: squash it into the epic (what auto-merge does where rulesets exist)."""
    try:
        github.merge_head(action.target, sha=str(action.extra["sha"]), method="squash")
    except CommandError as error:
        # A new head, a conflict, a race with a human: the next snapshot decides again.
        log(f"merge-sub-pr #{action.target} not merged: {error.output[-300:]}")


def _discard(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """Resolver failed twice: drop the branch, restart the ticket from the integration tip."""
    pr = next(p for p in snap.pull_requests if p.number == action.target)
    github.close_pull_request(pr.number, f"♻️ {action.detail}: the branch is discarded, the ticket starts again from `{pr.base}`.")
    github.delete_branch(pr.head)
    if pr.issue_number is not None:
        _, state = github.read_marker(pr.issue_number)
        github.write_marker(pr.issue_number, {**state, "restarts": pr.marker.get("restarts", 0) + 1})
        for label in (RUNNING, NEEDS_HUMAN):
            github.remove_label(pr.issue_number, label)
        github.add_labels(pr.issue_number, READY)


def _mark_ready(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """Pipeline, review and live review are green on this head: label it for the human who decides about the merge."""
    if action.extra.get("live_not_applicable"):
        github.set_status(
            str(action.extra["sha"]), context=LIVE_CONTEXT, state="success", description="Not applicable: live review skipped"
        )
    github.add_labels(action.target, READY_FOR_MERGE)
    github.update_marker(action.target, ready_sha=str(action.extra["sha"]))
    github.comment(action.target, f"✅ Ready for merge: pipeline, review and live review are green on `{str(action.extra['sha'])[:8]}`.")


def _unmark_ready(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    github.remove_label(action.target, READY_FOR_MERGE)
    github.update_marker(action.target, ready_sha=None)


def _request_rebase(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """An adopted PR the loop has not pushed to: let the bot rebase its own branch, never merge into it."""
    tag = "🔁 **Rebase requested by ticketloop**"
    try:
        github.add_labels(action.target, config.adopt_rebase_label)
        github.upsert_tagged_comment(
            action.target,
            tag,
            f"{tag}\n\nThe branch is behind `{config.develop}` or conflicts with it, and the loop has not pushed to this "
            f"PR yet. The bot maintains its own branch, so it rebases with the `{config.adopt_rebase_label}` label instead of "
            "the loop resolving the conflict or updating the branch. After the loop's first push it behaves as for its own PRs.",
        )
    except CommandError as error:
        # A missing label (the project creates it) or a race with the bot: the next tick asks again.
        log(f"request-rebase #{action.target} failed: {error.output[-300:]}")


def _close_adopted_stale(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """An adopted PR the bot no longer keeps current: close it; the bot recreates it on the current base."""
    github.close_pull_request(
        action.target,
        f"♻️ This adopted PR is {action.detail} and was not merged. Closing it so the bot recreates the update on the "
        f"current `{config.develop}`.",
    )


def _back_merge(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """An urgent fix went into a hotfix base: carry that base into the integration branch, then close the issue.

    The PR's head is the supervisor's own branch, not the hotfix base itself: the loop resolves its
    conflicts and updates it like any other PR's branch, and never pushes to the protected base."""
    base = str(action.extra["base"])
    branch = backmerge_branch(base, int(action.extra["pr"]))
    try:
        if github.find_pull_request(head=branch, base=config.develop) is None:
            workspace.fetch(config)
            tip = workspace.rev(config, f"origin/{base}")
            github.force_branch(branch, tip)
            number = github.create_pull_request(
                head=branch,
                base=config.develop,
                title=f"Back-merge `{base}` into `{config.develop}` (#{action.target})",
                body=(
                    f"The urgent fix of #{action.target} was merged into `{base}` (PR #{action.extra['pr']}). "
                    f"This PR carries `{base}` into `{config.develop}` so the fix is not lost in the next release.\n\n"
                    "Resolving a conflict here never changes the hotfix base; the loop works on its own "
                    f"`{branch}` branch."
                ),
            )
            github.comment(action.target, f"↩️ Back-merge PR #{number} opened: `{base}` → `{config.develop}`.")
    except CommandError as error:
        # No back-merge PR exists yet, so the next tick tries again.
        log(f"back-merge #{action.target} ({base}) failed: {error.output[-300:]}")
        return
    for label in (RUNNING, READY):
        github.remove_label(action.target, label)
    github.close_issue(action.target, f"✅ Fix merged into `{base}` and its back-merge into `{config.develop}` is open.")
