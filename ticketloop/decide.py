"""The heart of a tick: a pure function from a GitHub snapshot to actions.

No I/O here. What happens next is declared in lifecycles.py (states, guards, transitions,
limits); this module only evaluates those declarations over a snapshot and sorts the result:
non-job actions cost no slot, in-flight work (PRs, epics) is served before new tickets.
"""

from __future__ import annotations

from ticketloop.config import Config
from ticketloop.lifecycle import Env
from ticketloop.lifecycles import EPIC, FLOWS_PR, MAX_JOB_ATTEMPTS, MERGED_ISSUE, SUB_PR_MERGEABLE, TICKET, for_pull_request
from ticketloop.model import CHAINS, JOB_KINDS, Action, Epic, PullRequest, Snapshot

__all__ = ["MAX_JOB_ATTEMPTS", "SUB_PR_MERGEABLE", "candidates", "decide", "in_flight_jobs", "next_step"]


def decide(snapshot: Snapshot, config: Config, *, free: int = 1) -> list[Action]:
    """One project on its own with `free` slots: non-job actions, then in-flight work, then new tickets.

    With several projects the tick asks `candidates` and lets the slot pool share the slots
    (pool.py); this is the same rule for a single project.
    """
    actions, in_flight, new = candidates(snapshot, config)
    take_in_flight = in_flight[: max(0, free)]
    take_new = new[: max(0, free - len(take_in_flight))] if len(take_in_flight) == len(in_flight) else []
    return actions + take_in_flight + take_new


def in_flight_jobs(snapshot: Snapshot, config: Config) -> list[Action]:
    """The jobs on PRs and epics already under way this snapshot calls for, slots aside."""
    return candidates(snapshot, config)[1]


def candidates(snapshot: Snapshot, config: Config) -> tuple[list[Action], list[Action], list[Action]]:
    """(non-job actions, in-flight jobs, new tickets to pull)."""
    env = Env(config=config, snapshot=snapshot)
    actions: list[Action] = []
    in_flight: list[Action] = []
    new: list[Action] = []

    def take(action: Action | None, *, new_work: bool = False) -> None:
        if action is None:
            return
        if action.kind not in JOB_KINDS:
            actions.append(action)
        else:
            (new if new_work else in_flight).append(action)

    for number in snapshot.merged_open_issues:
        take(MERGED_ISSUE.evaluate(number, env)[1])
    for ticket in snapshot.tickets:
        take(TICKET.evaluate(ticket, env)[1], new_work=TICKET.new_work)
    for pr in snapshot.pull_requests:
        take(for_pull_request(pr, env).evaluate(pr, env)[1])
    for epic in snapshot.epics:
        take(EPIC.evaluate(epic, env)[1])
    for flows_pr in snapshot.flows_pull_requests:
        take(FLOWS_PR.evaluate(flows_pr, env)[1])
    return actions, in_flight, sorted(new, key=lambda action: action.target)


def next_step(after: str, target: PullRequest | Epic, config: Config, *, now: float) -> Action | None:
    """The step a job of kind `after` may run next in its own container, or None.

    Asked by the job itself once its first step is written back, on the target read afresh. The
    rules are the lifecycle's: the chained step runs only if the next tick would start exactly it.
    The target is not busy: the only live job on it is the one asking.
    """
    follow = CHAINS.get(after)
    if follow is None:
        return None
    snapshot = Snapshot(
        tickets=(),
        pull_requests=(target,) if isinstance(target, PullRequest) else (),
        epics=(target,) if isinstance(target, Epic) else (),
        merged_open_issues=(),
        live_jobs=frozenset(),
        now=now,
    )
    env = Env(config=config, snapshot=snapshot)
    lifecycle = EPIC if isinstance(target, Epic) else for_pull_request(target, env)
    action = lifecycle.evaluate(target, env)[1]
    return action if action is not None and action.kind == follow else None
