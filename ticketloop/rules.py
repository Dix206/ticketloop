"""What the nodes of the workflows mean: one function per question, action and step.

The drawings in `ticketloop/workflows/` fix the structure; this module binds a function to every
node id. A question is a predicate over the snapshot (or over one item of it), an action returns
what the tick does, a step names the workflow it runs. `engine.py` walks the graph and calls them;
`engine.binding_problems` reports a node without a function and a function without a node.

Three kinds of binding:

- `each(workflow, node)`: a question about several items ("an open PR without needs-human?").
  The function returns the matching items in the order they are asked; the drawing's `yes` path
  runs once for each of them.
- `when(workflow, node)`: a yes/no question. With an item (inside a workflow run for one PR) the
  function takes it; at the top of the tick it only takes the environment.
- `do(workflow, node)`: an action or a job. It returns the Action (or None: nothing to do after all).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ticketloop import sentry
from ticketloop.config import Config
from ticketloop.model import (
    BLOCKED,
    FAILED_CONCLUSIONS,
    FLOWS_FILES,
    NEEDS_HUMAN,
    READY,
    READY_FOR_MERGE,
    REVIEW_CONTEXT,
    RUNNING,
    Action,
    Epic,
    FlowsPullRequest,
    HotfixMerge,
    PullRequest,
    Snapshot,
    Ticket,
    epic_key,
    issue_key,
    pr_key,
)
from ticketloop.project import AdoptSpec, Limits, ProjectSpec

# Mergeable states of a sub-PR the supervisor squashes into its epic (merge.sub_pr: supervisor):
# `unstable` is a red check nobody requires, `behind` a branch the epic has moved past.
SUB_PR_MERGEABLE = frozenset({"clean", "unstable", "has_hooks", "behind"})
LIVE_CHECK = "live-verification"
FLOWS_NOT_APPLICABLE = "not applicable: generated flow diagram only"


@dataclass(frozen=True)
class Env:
    """What a function may look at besides the item."""

    config: Config
    snapshot: Snapshot

    def busy(self, key: str) -> bool:
        return self.snapshot.busy(key)


@dataclass(frozen=True)
class Setting:
    """A setting of the project a question depends on: its key in `project.yaml`, what it means, its value and its default."""

    key: str
    meaning: str
    value: Callable[[Config], Any]
    default: Any


@dataclass(frozen=True)
class Question:
    fn: Callable[..., Any]
    each: bool


QUESTIONS: dict[tuple[str, str], Question] = {}
ACTIONS: dict[tuple[str, str], Callable[..., Action | None]] = {}
# (workflow, node) → the workflow the step runs.
STEPS: dict[tuple[str, str], str] = {
    ("tick", "cleanup"): "cleanup",
    ("tick", "workPriorityPR"): "pull-request",
    ("tick", "workPR"): "pull-request",
}


def each(workflow: str, node: str) -> Callable[[Callable[[Env], Iterable[Any]]], Callable[[Env], Iterable[Any]]]:
    def register(fn: Callable[[Env], Iterable[Any]]) -> Callable[[Env], Iterable[Any]]:
        QUESTIONS[(workflow, node)] = Question(fn, each=True)
        return fn

    return register


def when(workflow: str, node: str) -> Callable[[Callable[..., bool]], Callable[..., bool]]:
    def register(fn: Callable[..., bool]) -> Callable[..., bool]:
        QUESTIONS[(workflow, node)] = Question(fn, each=False)
        return fn

    return register


def do(workflow: str, node: str) -> Callable[[Callable[..., Action | None]], Callable[..., Action | None]]:
    def register(fn: Callable[..., Action | None]) -> Callable[..., Action | None]:
        ACTIONS[(workflow, node)] = fn
        return fn

    return register


_LIMITS = Limits()
# (workflow, question) → the setting that bounds it. The pictures show it with the project's value, not in the node's text.
SETTINGS: dict[tuple[str, str], Setting] = {
    ("pull-request", "resolverLeft"): Setting(
        "limits.resolver_attempts", "Resolver attempts per PR", lambda config: config.resolver_attempts, _LIMITS.resolver_attempts
    ),
    ("pull-request", "restartsLeft"): Setting(
        "limits.restarts", "Restarts of a ticket: discard the branch and start over", lambda config: config.restarts, _LIMITS.restarts
    ),
    ("pull-request", "pipelineFixesSpent"): Setting(
        "limits.check_fix_attempts",
        "Fix attempts per red check",
        lambda config: config.check_fix_attempts,
        _LIMITS.check_fix_attempts,
    ),
    ("pull-request", "commentRoundsLeft"): Setting(
        "limits.comment_rounds",
        "Rounds in which open review threads are worked off",
        lambda config: config.comment_rounds,
        _LIMITS.comment_rounds,
    ),
    ("pull-request", "subMergeable"): Setting(
        "merge.sub_pr",
        "`supervisor`: the tick merges sub-PRs itself. `auto-merge`: GitHub merges as soon as the rules are met",
        lambda config: config.spec.sub_pr_merge,
        ProjectSpec.__dataclass_fields__["sub_pr_merge"].default,
    ),
    ("cleanup", "adoptedStale"): Setting(
        "adopt.max_age_days",
        "Days after which an adopted PR is closed; the bot recreates it (0: never)",
        lambda config: config.adopt_max_age_days,
        AdoptSpec.max_age_days,
    ),
    ("pull-request", "hasLiveReview"): Setting(
        "adopt.live_review",
        "`false`: an adopted PR skips the live review (`live.skip_labels` does the same for tickets)",
        lambda config: config.adopt_live_review,
        AdoptSpec.live_review,
    ),
    ("tick", "priorityPR"): Setting(
        "priority_labels",
        "Labels that put a ticket and its PR before all other work (empty: no priority)",
        lambda config: ", ".join(sorted(config.priority_labels)) or "none",
        "none",
    ),
    ("tick", "prioritySubissue"): Setting(
        "priority_labels",
        "Labels that put a ticket and its PR before all other work (empty: no priority)",
        lambda config: ", ".join(sorted(config.priority_labels)) or "none",
        "none",
    ),
    ("tick", "priorityMainIssue"): Setting(
        "priority_labels",
        "Labels that put a ticket and its PR before all other work (empty: no priority)",
        lambda config: ", ".join(sorted(config.priority_labels)) or "none",
        "none",
    ),
}


def _marker(item: Any, key: str, default: Any = 0) -> Any:
    return item.marker.get(key, default)


def is_priority(env: Env, item: Any) -> bool:
    """Whether the tick handles this item before all other work: its ticket carries one of `priority_labels`."""
    if isinstance(item, PullRequest):
        return item.priority
    if isinstance(item, Ticket):
        return bool(item.issue.labels & env.config.priority_labels)
    return False


# ── tick ─────────────────────────────────────────────────────────────────────

NEW_WORK = frozenset({"implement-issue", "implement-subissue"})


@when("tick", "workflowChanges")
def workflow_changes(env: Env) -> bool:
    return env.snapshot.flows_outdated


@do("tick", "updateWorkflowChart")
def update_workflow_chart(env: Env, item: Any, trail: list[str]) -> Action:
    return Action("update-workflow-chart", 0)


@each("tick", "sentryTriage")
def sentry_triage_tickets(env: Env) -> list[Ticket]:
    """Tickets the Sentry intake opened that wait for the triager (sentry_sync.py)."""
    if not (env.config.spec.sentry.enabled and env.config.sentry_token):
        return []
    return [
        ticket
        for ticket in sorted(env.snapshot.tickets, key=lambda ticket: ticket.number)
        if sentry.TRIAGE in ticket.issue.labels
        and not ticket.issue.labels & {RUNNING, NEEDS_HUMAN}
        and not env.busy(issue_key(ticket.number))
        and float(ticket.marker.get("retry_after", 0) or 0) <= env.snapshot.now
    ]


@do("tick", "triageSentry")
def triage_sentry(env: Env, ticket: Ticket, trail: list[str]) -> Action:
    return Action("sentry-triage", ticket.number)


@each("tick", "priorityPR")
def priority_pull_requests(env: Env) -> list[PullRequest]:
    return [pr for pr in _workable_pull_requests(env) if pr.priority]


@each("tick", "openPR")
def open_pull_requests(env: Env) -> list[PullRequest]:
    return [pr for pr in _workable_pull_requests(env) if not pr.priority]


def _workable_pull_requests(env: Env) -> list[PullRequest]:
    return [
        pr
        for pr in sorted(env.snapshot.pull_requests, key=lambda pr: pr.number)
        if NEEDS_HUMAN not in pr.labels
        and not env.busy(pr_key(pr.number))
        and not (pr.epic_number is not None and env.busy(epic_key(pr.epic_number)))
    ]


@each("tick", "epicToFinish")
def epics_to_finish(env: Env) -> list[Epic]:
    return [
        epic
        for epic in sorted(env.snapshot.epics, key=lambda epic: epic.number)
        if epic.total_sub_issues > 0
        and epic.open_sub_issues == 0
        and epic.pr is None
        and not epic.pr_merged
        and not epic.marker.get("merged")
        and epic.branch is not None
        and NEEDS_HUMAN not in epic.issue.labels
        and not epic.open_blockers
        and not env.busy(epic_key(epic.number))
    ]


@do("tick", "finishEpic")
def finish_epic(env: Env, epic: Epic, trail: list[str]) -> Action:
    return Action("epic-finish", epic.number)


def _ready_for_agent(env: Env, ticket: Ticket) -> bool:
    return (
        READY in ticket.issue.labels
        and not ticket.issue.labels & {RUNNING, NEEDS_HUMAN, BLOCKED}
        and ticket.contract is not None
        and not ticket.open_blockers
        and not ticket.has_open_pr
        and not env.busy(issue_key(ticket.number))
        # A run that hit a model rate limit waits, instead of hammering the provider every tick.
        and float(ticket.marker.get("retry_after", 0) or 0) <= env.snapshot.now
    )


@each("tick", "prioritySubissue")
def priority_subissues(env: Env) -> list[Ticket]:
    return [ticket for ticket in _ready_subissues(env) if is_priority(env, ticket)]


@each("tick", "openSubissues")
def open_subissues(env: Env) -> list[Ticket]:
    return [ticket for ticket in _ready_subissues(env) if not is_priority(env, ticket)]


def _ready_subissues(env: Env) -> list[Ticket]:
    return [
        ticket
        for ticket in sorted(env.snapshot.tickets, key=lambda ticket: ticket.number)
        if _ready_for_agent(env, ticket)
        and ticket.epic_number is not None
        and ticket.epic_branch is not None
        and not ticket.epic_needs_human
    ]


@do("tick", "implementPrioritySubissue")
def implement_priority_subissue(env: Env, ticket: Ticket, trail: list[str]) -> Action:
    return Action("implement-subissue", ticket.number)


@do("tick", "implementSubissue")
def implement_subissue(env: Env, ticket: Ticket, trail: list[str]) -> Action:
    return Action("implement-subissue", ticket.number)


@each("tick", "priorityMainIssue")
def priority_main_issues(env: Env) -> list[Ticket]:
    return [ticket for ticket in _ready_main_issues(env) if is_priority(env, ticket)]


@each("tick", "openMainIssue")
def open_main_issues(env: Env) -> list[Ticket]:
    return [ticket for ticket in _ready_main_issues(env) if not is_priority(env, ticket)]


def _ready_main_issues(env: Env) -> list[Ticket]:
    return [
        ticket
        for ticket in sorted(env.snapshot.tickets, key=lambda ticket: ticket.number)
        if _ready_for_agent(env, ticket) and ticket.epic_number is None
    ]


@do("tick", "implementPriorityMainIssue")
def implement_priority_main_issue(env: Env, ticket: Ticket, trail: list[str]) -> Action:
    return Action("implement-issue", ticket.number)


@do("tick", "implementMainIssue")
def implement_main_issue(env: Env, ticket: Ticket, trail: list[str]) -> Action:
    return Action("implement-issue", ticket.number)


# ── cleanup ──────────────────────────────────────────────────────────────────


@each("cleanup", "crashed")
def crashed_tickets(env: Env) -> list[Ticket]:
    return [
        ticket
        for ticket in sorted(env.snapshot.tickets, key=lambda ticket: ticket.number)
        if RUNNING in ticket.issue.labels and not env.busy(issue_key(ticket.number))
    ]


@do("cleanup", "recover")
def recover(env: Env, ticket: Ticket, trail: list[str]) -> Action:
    return Action("recover-crashed", ticket.number, detail=ticket.branch)


@each("cleanup", "contractInvalid")
def invalid_contracts(env: Env) -> list[Ticket]:
    return [
        ticket
        for ticket in sorted(env.snapshot.tickets, key=lambda ticket: ticket.number)
        if READY in ticket.issue.labels and ticket.contract_error is not None
    ]


@do("cleanup", "reject")
def reject(env: Env, ticket: Ticket, trail: list[str]) -> Action:
    return Action("reject-contract", ticket.number, detail=ticket.contract_error or "")


@each("cleanup", "epicNameInvalid")
def epics_without_branch(env: Env) -> list[Epic]:
    return [
        epic
        for epic in sorted(env.snapshot.epics, key=lambda epic: epic.number)
        if epic.branch is None and NEEDS_HUMAN not in epic.issue.labels
    ]


@do("cleanup", "epicHuman")
def epic_needs_human(env: Env, epic: Epic, trail: list[str]) -> Action:
    return Action("needs-human", epic.number, detail=f"epic contract violated: {epic.branch_error}")


@each("cleanup", "mergedIssue")
def merged_issues(env: Env) -> list[int]:
    numbers = {*env.snapshot.merged_open_issues, *(epic.number for epic in env.snapshot.epics if epic.pr_merged)}
    return sorted(numbers)


@do("cleanup", "closeIssue")
def close_issue(env: Env, number: int, trail: list[str]) -> Action:
    return Action("close-issue", number)


@each("cleanup", "hotfixMerged")
def merged_hotfixes(env: Env) -> list[HotfixMerge]:
    """Urgent fixes merged into a hotfix base whose back-merge PR into the integration branch is still missing."""
    return [
        merge
        for merge in sorted(env.snapshot.merged_hotfixes, key=lambda merge: (merge.issue, merge.base))
        if not env.busy(issue_key(merge.issue))
    ]


@do("cleanup", "backMerge")
def back_merge(env: Env, merge: HotfixMerge, trail: list[str]) -> Action:
    return Action(
        "back-merge",
        merge.issue,
        detail=f"`{merge.base}` → `{env.config.develop}`",
        extra={"base": merge.base, "pr": merge.pull_request},
    )


@each("cleanup", "readyStale")
def stale_ready(env: Env) -> list[PullRequest]:
    return [
        pr
        for pr in sorted(env.snapshot.pull_requests, key=lambda pr: pr.number)
        if READY_FOR_MERGE in pr.labels and pr.marker.get("ready_sha") != pr.head_sha
    ]


@do("cleanup", "unmarkReady")
def unmark_ready(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("unmark-ready", pr.number)


@each("cleanup", "adoptedStale")
def adopted_stale(env: Env) -> list[PullRequest]:
    """Adopted PRs the bot no longer keeps current: close them, it recreates the update on the current base."""
    days = env.config.adopt_max_age_days
    if days <= 0:
        return []
    oldest = days * 86400
    return [
        pr
        for pr in sorted(env.snapshot.pull_requests, key=lambda pr: pr.number)
        if pr.adopted
        and NEEDS_HUMAN not in pr.labels
        and READY_FOR_MERGE not in pr.labels
        and not env.busy(pr_key(pr.number))
        and pr.created_at > 0
        and env.snapshot.now - pr.created_at > oldest
    ]


@do("cleanup", "closeAdoptedStale")
def close_adopted_stale(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("close-adopted-stale", pr.number, detail=f"older than {env.config.adopt_max_age_days} days")


def only_flow_files(pr: FlowsPullRequest) -> bool:
    return pr.live_state == "success" or (bool(pr.files) and set(pr.files) <= FLOWS_FILES)


@each("cleanup", "flowsForeign")
def flows_with_foreign_changes(env: Env) -> list[FlowsPullRequest]:
    return [pr for pr in env.snapshot.flows_pull_requests if NEEDS_HUMAN not in pr.labels and not only_flow_files(pr)]


@do("cleanup", "flowsHuman")
def flows_needs_human(env: Env, pr: FlowsPullRequest, trail: list[str]) -> Action:
    detail = "this PR changes more than the generated flow picture; the supervisor only proposes FLOWS.md, FLOWS.html and mermaid.min.js"
    return Action("needs-human", pr.number, detail=detail)


@each("cleanup", "flowsUnmarked")
def flows_unmarked(env: Env) -> list[FlowsPullRequest]:
    return [
        pr for pr in env.snapshot.flows_pull_requests if NEEDS_HUMAN not in pr.labels and only_flow_files(pr) and pr.live_state != "success"
    ]


@do("cleanup", "markFlowsPr")
def mark_flows_pr(env: Env, pr: FlowsPullRequest, trail: list[str]) -> Action:
    return Action("mark-flows-pr", pr.number, detail=FLOWS_NOT_APPLICABLE, extra={"sha": pr.head_sha})


# ── pull request ─────────────────────────────────────────────────────────────

PR = "pull-request"


def failed_checks(pr: PullRequest) -> list[str]:
    """Every red check on the head: CI's, the agent's review, and the live review."""
    red = sorted(name for name, conclusion in pr.checks.items() if conclusion in FAILED_CONCLUSIONS)
    if pr.live_state in ("failure", "error"):
        red.append(LIVE_CHECK)
    return red


def unfixable_checks(pr: PullRequest, human: str = "") -> list[str]:
    """Red checks a pipeline fixer cannot repair: a cancelled run, the agent's review, the live review, and
    the checks only a human decides (`ci.human_checks`, a pattern on the check name)."""
    red = [
        name
        for name, conclusion in pr.checks.items()
        if conclusion in FAILED_CONCLUSIONS
        and (conclusion == "cancelled" or name == REVIEW_CONTEXT or (human and re.search(human, name, re.IGNORECASE)))
    ]
    if pr.live_state in ("failure", "error"):
        red.append(LIVE_CHECK)
    return sorted(red)


def red_checks(pr: PullRequest, human: str = "") -> list[str]:
    """The red checks a pipeline fixer may work on: real CI failures, not a verdict, a cancelled run or a human's check."""
    blocked = set(unfixable_checks(pr, human))
    return [name for name in failed_checks(pr) if name not in blocked]


@when(PR, "conflict")
def conflict(env: Env, pr: PullRequest) -> bool:
    return pr.mergeable_state == "dirty"


@when(PR, "adoptConflict")
def adopt_conflict(env: Env, pr: PullRequest) -> bool:
    """An adopted PR the loop has not pushed to: the bot rebases its own branch instead of a resolver."""
    return pr.adopted_untouched


@do(PR, "requestRebase")
def request_rebase(env: Env, pr: PullRequest, trail: list[str]) -> Action | None:
    label = env.config.adopt_rebase_label
    if label in pr.labels:
        return None
    return Action("request-rebase", pr.number, detail=f"set `{label}`")


@when(PR, "resolverLeft")
def resolver_left(env: Env, pr: PullRequest) -> bool:
    return _marker(pr, "resolver_attempts") < env.config.resolver_attempts


@do(PR, "resolve")
def resolve(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("resolve", pr.number)


@when(PR, "restartsLeft")
def restarts_left(env: Env, pr: PullRequest) -> bool:
    # An epic PR carries the work of every subissue: it is never thrown away.
    return pr.kind != "epic" and pr.issue_number is not None and _marker(pr, "restarts") < env.config.restarts


@do(PR, "discard")
def discard(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("discard", pr.number, detail="resolver failed twice")


HUMAN_REASONS = {
    "restartsLeft": "conflict still unresolvable after a restart",
    "pipelineFixable": "the red check is not one a pipeline fix can repair (a cancelled run, the agent's review, the live verification or a check only a human decides)",
    "pipelineFixesSpent": "a red check is still red after its fix attempts",
    "commentRoundsLeft": "the review comments are not worked off after the allowed rounds",
}


def _human_checks(env: Env) -> str:
    return env.config.spec.ci.human_checks


def _human_reason(env: Env, pr: PullRequest, trail: list[str]) -> str:
    if trail and trail[-1] == "pipelineFixable":
        names = ", ".join(f"`{name}`" for name in unfixable_checks(pr, _human_checks(env))) or "a red check"
        return f"{HUMAN_REASONS['pipelineFixable']}: {names}"
    return HUMAN_REASONS.get(trail[-1], "a human has to look at this") if trail else "a human has to look at this"


@do(PR, "human")
def human(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("needs-human", pr.number, detail=_human_reason(env, pr, trail))


@when(PR, "behind")
def behind(env: Env, pr: PullRequest) -> bool:
    return pr.behind_base


@when(PR, "adoptBehind")
def adopt_behind(env: Env, pr: PullRequest) -> bool:
    """An adopted PR behind the integration branch the loop has not pushed to: ask the bot to rebase."""
    return pr.adopted_untouched


@do(PR, "updateBranch")
def update_branch(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("update-branch", pr.number)


@when(PR, "isPipelineRunning")
def is_pipeline_running(env: Env, pr: PullRequest) -> bool:
    # A pending `agent-review` is no pipeline: it asks for a review (noReview), and waiting for it would wait forever.
    if any(conclusion == "pending" for name, conclusion in pr.checks.items() if name != REVIEW_CONTEXT):
        return True
    # A PR into develop has CI: no check reported yet means it has not started. A sub-PR may have none.
    return not pr.checks and not pr.into_epic


@when(PR, "pipelineError")
def pipeline_error(env: Env, pr: PullRequest) -> bool:
    return bool(failed_checks(pr))


@when(PR, "pipelineFixable")
def pipeline_fixable(env: Env, pr: PullRequest) -> bool:
    """Whether a fixer can help at all: a cancelled run, the review and the live review are no code findings."""
    return bool(red_checks(pr, _human_checks(env)))


@when(PR, "pipelineFixesSpent")
def pipeline_fixes_spent(env: Env, pr: PullRequest) -> bool:
    attempts = pr.marker.get("fix_attempts", {})
    return any(int(attempts.get(name, 0)) >= env.config.check_fix_attempts for name in red_checks(pr, _human_checks(env)))


@do(PR, "pipelineErrorFix")
def pipeline_error_fix(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("pipeline-error-fix", pr.number, extra={"red": red_checks(pr, _human_checks(env))})


@when(PR, "openComments")
def open_comments(env: Env, pr: PullRequest) -> bool:
    # A red review whose findings GitHub would not take as threads still has them in its text.
    return pr.open_threads > 0 or pr.review_state == "failure"


@when(PR, "commentRoundsLeft")
def comment_rounds_left(env: Env, pr: PullRequest) -> bool:
    return _marker(pr, "comment_rounds") < env.config.comment_rounds


@do(PR, "fixComments")
def fix_comments(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("fix-comments", pr.number)


@when(PR, "noReview")
def no_review(env: Env, pr: PullRequest) -> bool:
    return pr.review_state in (None, "pending")


@do(PR, "review")
def review(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("review", pr.number)


@when(PR, "isSubPr")
def is_sub_pr(env: Env, pr: PullRequest) -> bool:
    return pr.into_epic


@when(PR, "subMergeable")
def sub_mergeable(env: Env, pr: PullRequest) -> bool:
    return env.config.spec.sub_pr_merge == "supervisor" and pr.review_state == "success" and pr.mergeable_state in SUB_PR_MERGEABLE


@do(PR, "mergeSub")
def merge_sub(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    # The verdict belongs to the head: a push after it leaves the new head without one.
    return Action("merge-sub-pr", pr.number, extra={"sha": pr.head_sha})


@when(PR, "undescribed")
def undescribed(env: Env, pr: PullRequest) -> bool:
    return not pr.marker.get("described")


@do(PR, "prDescribe")
def pr_describe(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("pr-describe", pr.number)


def _live_review_skipped(env: Env, pr: PullRequest) -> bool:
    return (pr.adopted and not env.config.adopt_live_review) or pr.skip_live_review


@when(PR, "hasLiveReview")
def has_live_review(env: Env, pr: PullRequest) -> bool:
    return _live_review_skipped(env, pr) or pr.live_state == "success"


@do(PR, "startLiveReview")
def start_live_review(env: Env, pr: PullRequest, trail: list[str]) -> Action:
    return Action("live-review", pr.number)


@do(PR, "markAsReady4Merge")
def mark_as_ready(env: Env, pr: PullRequest, trail: list[str]) -> Action | None:
    if READY_FOR_MERGE in pr.labels and pr.marker.get("ready_sha") == pr.head_sha:
        return None
    # A ruleset may require `live-verification`: a skipped live review sets it as not applicable.
    unset = _live_review_skipped(env, pr) and pr.live_state != "success"
    return Action("mark-ready", pr.number, extra={"sha": pr.head_sha, "live_not_applicable": unset})
