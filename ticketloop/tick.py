"""One tick: snapshot → decide → execute. Takes seconds; agents run in launched jobs."""

from __future__ import annotations

import fcntl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ticketloop import coordination, deploy, jobs, sandbox, snapshot
from ticketloop.config import Config
from ticketloop.decide import decide, in_flight_jobs
from ticketloop.github import GitHub
from ticketloop.model import BLOCKED, JOB_KINDS, NEEDS_HUMAN, READY, RUNNING, Action, Snapshot
from ticketloop.shell import CommandError, log


@contextmanager
def tick_lock(config: Config, *, wait: bool = False) -> Iterator[bool]:
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with (config.state_dir / "tick.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def tick(config: Config, *, dry_run: bool = False, finished: str | None = None) -> list[Action]:
    """`finished`: the job whose last lines started this tick (jobs.follow_up). Such a tick first
    waits until that job's unit is gone, so it counts as finished and its id can be launched
    again; then it waits for a running tick instead of skipping: that one may have seen the job
    still live."""
    if finished is not None and not jobs.wait_until_gone(finished):
        log(f"{finished} still live; this tick counts it as running")
    with tick_lock(config, wait=finished is not None) as acquired:
        if not acquired:
            log("another tick is running; skipping")
            return []
        if dry_run:
            return _tick(config, dry_run=True, pool_dir=coordination.directory())
        # Ticks of every project on this host take turns, so two never hand out the same slot.
        pool_dir = coordination.directory()
        with coordination.lock(pool_dir) as pooled:
            if pooled is False:
                log(f"slot pool lock {pool_dir} still held by another project's tick; skipping")
                return []
            if pooled is None:
                log(f"slot pool {pool_dir} not usable: this project runs on its own")
            return _tick(config, dry_run=False, pool_dir=pool_dir if pooled else None)


def _tick(config: Config, *, dry_run: bool, pool_dir: Path | None) -> list[Action]:
    github = GitHub(config.repo)
    live = jobs.live_jobs()
    hold = False
    if not dry_run:
        # Before deciding: a crashed job's container must not hold a slot volume.
        sandbox.remove_orphans(live)
        try:
            hold = deploy.step(config, live)
        except (CommandError, OSError) as error:
            # Deploying is never a reason to stop the loop.
            log(f"deploy step skipped: {error}")
    snap = snapshot.build(github, config, live)
    now = time.time()
    pool = (
        coordination.read_pool(pool_dir, jobs.PROJECT, now=now, live_units=jobs.live_jobs)
        if pool_dir is not None
        else coordination.Pool(project=jobs.PROJECT)
    )
    actions = decide(snap, config, pool)
    in_flight = {(a.kind, a.target) for a in in_flight_jobs(snap, config)}
    started = 0
    for action in actions:
        if hold and action.kind in JOB_KINDS:
            log(f"held for deploy: {action.kind} #{action.target}")
            continue
        log(f"{'[dry-run] ' if dry_run else ''}{action.kind} #{action.target} {action.detail}".rstrip())
        if not dry_run:
            execute(action, github, config, snap)
        started += (action.kind, action.target) in in_flight
    if not dry_run:
        if pool_dir is not None:
            # Held for deploy, this project could not use a slot anyway: it claims none.
            unmet = 0 if hold else max(0, len(in_flight) - started)
            try:
                coordination.write_demand(pool_dir, jobs.PROJECT, unmet=unmet, now=now, previous=pool)
            except OSError as error:
                log(f"slot pool demand not written: {error}")
        try:
            sandbox.prewarm(config)
        except CommandError as error:
            log(f"prewarm skipped: {error}")
    return actions


def execute(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    if action.kind in JOB_KINDS:
        jobs.launch(action, config)
        return
    handler = {
        "close-merged": _close_merged,
        "recover-crashed": _recover_crashed,
        "reject-contract": _reject_contract,
        "needs-human": _needs_human,
        "update-branch": _update_branch,
        "discard": _discard,
        "close-epic": _close_epic,
    }[action.kind]
    handler(action, github, config, snap)


def _close_merged(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    for label in (RUNNING, READY):
        github.remove_label(action.target, label)
    github.close_issue(action.target, "✅ PR gemergt, Ticket erledigt (veridu-supervisor).")


def _recover_crashed(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """agent:running without a live job: the run died. Discard its branch, put the ticket back."""
    ticket = next((t for t in snap.tickets if t.number == action.target), None)
    if ticket is not None and not ticket.has_open_pr:
        github.delete_branch(ticket.branch)
    github.remove_label(action.target, RUNNING)
    github.add_labels(action.target, READY)
    github.comment(action.target, "♻️ Run ohne lebenden Prozess gefunden: Branch verworfen, zurück auf `agent:ready`.")


def _reject_contract(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    github.remove_label(action.target, READY)
    github.add_labels(action.target, BLOCKED)
    github.comment(
        action.target,
        f"🛑 Ticket-Vertrag verletzt: {action.detail}\n\n"
        "Format siehe `docs/engeneering/agent-workflow.md`, Abschnitt „Ticket-Vertrag“. "
        f"Nach dem Korrigieren `{BLOCKED}` entfernen und `{READY}` setzen.",
    )


def _needs_human(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    github.add_labels(action.target, NEEDS_HUMAN)
    github.comment(action.target, f"🙋 `{NEEDS_HUMAN}`: {action.detail}")
    pr = next((p for p in snap.pull_requests if p.number == action.target), None)
    if pr is not None and pr.issue_number is not None:
        github.add_labels(pr.issue_number, NEEDS_HUMAN)
    epic = next((e for e in snap.epics if e.number == action.target), None)
    if epic is not None and epic.pr is not None:
        github.add_labels(epic.pr.number, NEEDS_HUMAN)


def _update_branch(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    pr = next(p for p in snap.pull_requests if p.number == action.target)
    try:
        github.update_branch(pr.number, head_sha=pr.head_sha)
    except CommandError as error:
        # A conflict shows up as `dirty` in the next snapshot and goes to the resolver.
        log(f"update-branch #{pr.number} failed: {error.output[-300:]}")


def _discard(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """Resolver failed twice: drop the branch, restart the ticket from the integration tip."""
    pr = next(p for p in snap.pull_requests if p.number == action.target)
    github.close_pull_request(pr.number, f"♻️ {action.detail}: Branch wird verworfen, Ticket startet neu von `{pr.base}`.")
    github.delete_branch(pr.head)
    if pr.issue_number is not None:
        _, state = github.read_marker(pr.issue_number)
        github.write_marker(pr.issue_number, {**state, "restarts": pr.marker.get("restarts", 0) + 1})
        for label in (RUNNING, BLOCKED):
            github.remove_label(pr.issue_number, label)
        github.add_labels(pr.issue_number, READY)


def _close_epic(action: Action, github: GitHub, config: Config, snap: Snapshot) -> None:
    """A human merged the epic PR: close the epic. The loop ends here."""
    github.update_marker(action.target, merged=True)
    github.close_issue(
        action.target,
        f"✅ Epic-PR nach `{config.develop}` gemergt. Hier endet der Loop; `{config.develop}` → `stage` bleibt eine menschliche Entscheidung.",
    )
