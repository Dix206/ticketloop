"""The heart of a tick: a pure function from a GitHub snapshot to actions.

No I/O here. Every rule that decides *what* happens next (docs/design.md §5) lives in this
file, so it can be tested against snapshot fixtures.

Non-job actions (labels, comments, merges) cost no slot. Job actions occupy one slot each of
the server-wide pool (pool.py); in-flight work (PRs, epics) is served before new tickets are
pulled.
"""

from __future__ import annotations

from ticketloop.config import Config
from ticketloop.model import (
    BLOCKED,
    CHAINS,
    FAILED_CONCLUSIONS,
    JOB_KINDS,
    NEEDS_HUMAN,
    READY,
    RUNNING,
    Action,
    Epic,
    PullRequest,
    Snapshot,
    Ticket,
    epic_key,
    issue_key,
    pr_key,
)

# A job killed from outside (OOM, RuntimeMaxSec) leaves no verdict; without a cap the next
# tick would start the same expensive Opus run again, forever.
MAX_JOB_ATTEMPTS = 2

# Strategy `merge.sub_pr: supervisor` (no rulesets, nothing on GitHub waits for agent-review):
# mergeable states of a sub-PR the supervisor squashes into its epic once agent-review is
# green on the head. `unstable` is a red check nobody requires; on epic/** only agent-review
# decides (CI judges the epic PR into the integration branch).
SUB_PR_MERGEABLE = frozenset({"clean", "unstable", "has_hooks", "behind"})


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
    actions: list[Action] = []
    actions += [Action("close-merged", number) for number in snapshot.merged_open_issues]

    for ticket in snapshot.tickets:
        actions += _ticket_housekeeping(ticket, snapshot)

    in_flight: list[Action] = []
    for pr in snapshot.pull_requests:
        action = _decide_pull_request(pr, snapshot, config)
        if action is not None:
            (in_flight if action.kind in JOB_KINDS else actions).append(action)
    for epic in snapshot.epics:
        action = _decide_epic(epic, snapshot, config)
        if action is not None:
            (in_flight if action.kind in JOB_KINDS else actions).append(action)
    new = [
        Action("implement", ticket.number) for ticket in sorted(snapshot.tickets, key=lambda t: t.number) if _is_pullable(ticket, snapshot)
    ]
    return actions, in_flight, new


def next_step(after: str, target: PullRequest | Epic, config: Config, *, now: float) -> Action | None:
    """The step a job of kind `after` may run next in its own container, or None.

    Asked by the job itself once its first step is written back, on the target read afresh. The
    rules are decide()'s: the chained step runs only if the next tick would start exactly it. The
    target is not busy: the only live job on it is the one asking.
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
    if isinstance(target, Epic):
        action = _decide_epic(target, snapshot, config)
    else:
        action = _decide_pull_request(target, snapshot, config)
    return action if action is not None and action.kind == follow else None


def _ticket_housekeeping(ticket: Ticket, snapshot: Snapshot) -> list[Action]:
    labels = ticket.issue.labels
    if RUNNING in labels and not snapshot.busy(issue_key(ticket.number)):
        return [Action("recover-crashed", ticket.number, detail=ticket.branch)]
    if READY in labels and ticket.contract_error is not None:
        return [Action("reject-contract", ticket.number, detail=ticket.contract_error)]
    return []


def _is_pullable(ticket: Ticket, snapshot: Snapshot) -> bool:
    labels = ticket.issue.labels
    return (
        READY in labels
        and not labels & {RUNNING, BLOCKED, NEEDS_HUMAN}
        and ticket.contract is not None
        and not ticket.open_blockers
        and not ticket.has_open_pr
        and not (ticket.epic_number is not None and ticket.epic_branch is None)
        and not snapshot.busy(issue_key(ticket.number))
        # A run that hit a model rate limit waits, instead of hammering the provider every tick.
        and float(ticket.marker.get("retry_after", 0) or 0) <= snapshot.now
    )


def _decide_pull_request(pr: PullRequest, snapshot: Snapshot, config: Config) -> Action | None:
    if NEEDS_HUMAN in pr.labels or snapshot.busy(pr_key(pr.number)):
        return None

    if pr.mergeable_state == "dirty":
        if pr.marker.get("resolver_attempts", 0) < config.resolver_attempts:
            return Action("resolve", pr.number)
        if pr.marker.get("restarts", 0) < config.restarts:
            return Action("discard", pr.number, detail="resolver failed twice")
        return Action("needs-human", pr.number, detail="conflict still unresolvable after a restart")

    if pr.base == config.develop:
        return _decide_standalone(pr, config)

    if pr.review_state in (None, "pending"):
        return Action("review", pr.number)
    if pr.review_state in ("failure", "error"):
        if pr.marker.get("review_rounds", 0) < config.review_rounds:
            return Action("review-fix", pr.number)
        return Action("needs-human", pr.number, detail=f"agent-review red after {config.review_rounds} review fixes")
    if config.spec.sub_pr_merge == "supervisor" and pr.review_state == "success" and pr.mergeable_state in SUB_PR_MERGEABLE:
        # The verdict is the head's status: a push after it leaves the new head without one.
        return Action("merge-sub-pr", pr.number, extra={"sha": pr.head_sha})
    return None


def _decide_standalone(pr: PullRequest, config: Config) -> Action | None:
    """A ticket straight into develop: reviewed once, branch-reviewed once, then CI decides.

    Like the epic PR: green CI, PR description, live verification, then a human decides. The
    review verdict belongs to the ticket, not to a SHA: the branch-review commit and the fix
    rounds after it are not judged again (resolving a conflict is, the resolver clears the
    verdict). The supervisor never merges: the human reads the description and merges.
    """
    if pr.auto_merge:
        # Armed before the fix loop existed: GitHub merges it; keep it current for the strict ruleset.
        return Action("update-branch", pr.number) if pr.behind_base else None
    if pr.marker.get("review") != "pass" and pr.review_state != "success":
        if pr.review_state in (None, "pending"):
            return Action("review", pr.number)
        if pr.marker.get("review_rounds", 0) < config.review_rounds:
            return Action("review-fix", pr.number)
        return Action("needs-human", pr.number, detail=f"agent-review red after {config.review_rounds} review fixes")
    if not pr.marker.get("finished"):
        if pr.marker.get("finish_attempts", 0) >= MAX_JOB_ATTEMPTS:
            return Action("needs-human", pr.number, detail="branch-review finished twice without a result")
        return Action("pr-finish", pr.number)
    if pr.behind_base:
        return Action("update-branch", pr.number)
    if not pr.checks or "pending" in pr.checks.values():
        return None
    red = sorted(name for name, conclusion in pr.checks.items() if conclusion in FAILED_CONCLUSIONS)
    if red:
        if len(pr.marker.get("fix_rounds", [])) >= config.pr_fix_rounds:
            return Action("needs-human", pr.number, detail=f"PR still red after {config.pr_fix_rounds} fix rounds")
        return Action("pr-fix", pr.number, extra={"red": red})
    if not pr.marker.get("described"):
        return Action("pr-describe", pr.number)
    return _live_step(pr.number, pr.head_sha, pr.marker, verify="pr-live-verify")


def _live_step(target: int, head_sha: str, marker: dict, *, verify: str) -> Action:
    """The last gate, enforced by the supervisor only. Green or red, the answer is a human's."""
    verdict = marker.get("live", {}).get(head_sha)
    if verdict == "pass":
        return Action(
            "needs-human",
            target,
            detail="CI and live verification green. The merge risk is in the PR description; the decision is yours.",
        )
    if verdict == "fail":
        return Action("needs-human", target, detail="live verification red")
    if marker.get("live_attempts", {}).get(head_sha, 0) >= MAX_JOB_ATTEMPTS:
        return Action("needs-human", target, detail="live verification aborted twice without a verdict")
    return Action(verify, target)


def _decide_epic(epic: Epic, snapshot: Snapshot, config: Config) -> Action | None:
    if epic.pr_merged:
        return Action("close-epic", epic.number)
    if NEEDS_HUMAN in epic.issue.labels or snapshot.busy(epic_key(epic.number)):
        return None
    if epic.branch is None:
        return Action("needs-human", epic.number, detail=f"epic contract violated: {epic.branch_error}")
    if epic.total_sub_issues == 0 or epic.open_sub_issues > 0:
        return None
    if epic.pr is None:
        if epic.marker.get("merged"):
            return None
        if epic.marker.get("finish_attempts", 0) >= MAX_JOB_ATTEMPTS:
            return Action("needs-human", epic.number, detail="epic end finished twice without a PR")
        return Action("epic-finish", epic.number)

    # The develop ruleset is strict: a PR behind develop cannot merge, and CI or a live verdict
    # on a stale head proves nothing about what would be merged. Sync first, then judge anew.
    if epic.pr.behind_base:
        return Action("epic-sync", epic.number)

    if not epic.checks or "pending" in epic.checks.values():
        return None

    red = sorted(name for name, conclusion in epic.checks.items() if conclusion in FAILED_CONCLUSIONS)
    if red:
        # No progress and failures develop has too are judged by the fix job itself, on the
        # failing test cases rather than check names (runner/ci.py).
        rounds = len(epic.marker.get("fix_rounds", []))
        if rounds >= config.pr_fix_rounds:
            return Action("needs-human", epic.number, detail=f"epic PR still red after {rounds} fix rounds")
        return Action("epic-fix", epic.number, extra={"red": red})

    if not epic.marker.get("described"):
        return Action("epic-describe", epic.number)
    return _live_step(epic.number, epic.pr.head_sha, epic.marker, verify="live-verify")
