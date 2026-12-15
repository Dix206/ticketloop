"""Snapshot of GitHub state and the actions a tick derives from it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ticketloop.contract import EPIC, JOURNEY_LABEL, TicketContract, task_branch

READY = "agent:ready"
RUNNING = "agent:running"
# Legacy: issues a human parked with it before `needs-human` took its place are still left alone.
BLOCKED = "agent:blocked"
NEEDS_HUMAN = "needs-human"
# A main PR (into the integration branch) the loop is done with: a human decides about the merge.
READY_FOR_MERGE = "ready-for-merge"
# The PR of a `fix` ticket whose defect was never reproduced: a human released the suspected fix (diagnosis.py).
UNVERIFIED = "bug:unverified"
LABELS = {
    READY: ("0e8a16", "May be pulled by the agent loop"),
    RUNNING: ("fbca04", "A run works on it (a comment names the run id)"),
    NEEDS_HUMAN: ("b60205", "A human has to step in; see the comment that says why"),
    READY_FOR_MERGE: ("0e8a16", "Pipeline, review and live review are done on this head; merging is a human's call"),
    UNVERIFIED: ("d93f0b", "A fix whose defect was never reproduced: a human released the suspected fix"),
    JOURNEY_LABEL: ("5319e7", "The journey Task of an epic: writes the epic's journeys after every other task"),
}

REVIEW_CONTEXT = "agent-review"
LIVE_CONTEXT = "live-verification"
# The project's picture, proposed by the supervisor on its own branch (picture.py).
FLOWS_FILE = ".ticketloop/FLOWS.md"
FLOWS_HTML = ".ticketloop/FLOWS.html"
FLOWS_MERMAID = ".ticketloop/mermaid.min.js"
FLOWS_FILES = frozenset({FLOWS_FILE, FLOWS_HTML, FLOWS_MERMAID})
FLOWS_BRANCH = "ticketloop/flows"
# The supervisor's branch that carries a merged hotfix base into the integration branch (back-merge PR):
# `backmerge/<base>-<pull request>`; one per merged hotfix PR, so a handled one is never reopened.
BACKMERGE_PREFIX = "backmerge/"


def backmerge_branch(base: str, pull_request: int) -> str:
    return f"{BACKMERGE_PREFIX}{base}-{pull_request}"


def backmerge_target(head: str) -> int | None:
    """The hotfix PR a back-merge branch carries, or None when `head` is no back-merge branch."""
    if not head.startswith(BACKMERGE_PREFIX):
        return None
    _, _, number = head.rpartition("-")
    return int(number) if number.isdigit() else None


FAILED_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "action_required", "error", "startup_failure"})


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    labels: frozenset[str]
    # GitHub's issue type (contract.ISSUE_TYPES); empty when the issue has none.
    issue_type: str = ""

    @property
    def is_epic(self) -> bool:
        return self.issue_type == EPIC


@dataclass(frozen=True)
class Ticket:
    issue: Issue
    contract: TicketContract | None
    contract_error: str | None
    epic_number: int | None
    epic_branch: str | None
    open_blockers: tuple[int, ...]
    has_open_pr: bool
    marker: dict[str, Any] = field(default_factory=dict)
    # The epic this is a task of is parked for a human (`needs-human`).
    epic_needs_human: bool = False

    @property
    def number(self) -> int:
        return self.issue.number

    @property
    def branch(self) -> str:
        ticket_type = self.contract.type if self.contract else "impl"
        prepared = self.contract.branch if self.contract else ""
        return task_branch(self.issue.number, self.issue.title, ticket_type, self.epic_branch, prepared)


@dataclass(frozen=True)
class PullRequest:
    number: int
    head: str
    base: str
    head_sha: str
    mergeable_state: str
    labels: frozenset[str]
    auto_merge: bool
    review_state: str | None
    issue_number: int | None
    marker: dict[str, Any] = field(default_factory=dict)
    # Only set for PRs into develop: its ruleset is strict, so a PR behind it cannot merge.
    behind_base: bool = False
    # The head's checks: check name → conclusion (or "pending"). Not `live-verification`: that is `live_state`.
    checks: dict[str, str] = field(default_factory=dict)
    # The epic whose PR this is (head `epic/…` into the integration branch); None for task PRs.
    epic_number: int | None = None
    # Review threads nobody has resolved yet.
    open_threads: int = 0
    # The head's `live-verification` status as GitHub reports it (None: not set).
    live_state: str | None = None
    # The PR's author (GitHub login) and when it was opened (epoch seconds, 0 when unknown).
    author: str = ""
    created_at: float = 0.0
    # Opened by a bot in `adopt.authors`: the loop works on it without a ticket.
    adopted: bool = False
    # Its ticket carries one of the project's `priority_labels`: the tick handles it before all other work.
    priority: bool = False
    # Its ticket carries one of the project's `live.skip_labels`: no live review before `ready-for-merge`.
    skip_live_review: bool = False

    @property
    def adopted_untouched(self) -> bool:
        """An adopted PR the loop has not pushed to yet: the bot still maintains its branch."""
        return self.adopted and not self.marker.get("adopted_pushed")

    @property
    def kind(self) -> str:
        """`sub` (a task into its epic's branch), `epic` (the epic branch into develop) or `standalone` (a task into develop)."""
        if self.base.startswith("epic/"):
            return "sub"
        return "epic" if self.head.startswith("epic/") else "standalone"

    @property
    def into_epic(self) -> bool:
        return self.kind == "sub"


@dataclass(frozen=True)
class FlowsPullRequest:
    """The supervisor's PR of the project's picture (branch FLOWS_BRANCH into the integration branch)."""

    number: int
    head_sha: str
    labels: frozenset[str]
    # Files the PR changes; read only while `live-verification` is not yet set.
    files: tuple[str, ...]
    live_state: str | None


@dataclass(frozen=True)
class HotfixMerge:
    """A ticket's PR was merged into a hotfix base (`branches.hotfix_bases`): its fix must reach the integration branch."""

    issue: int
    # The base the PR went into (e.g. `main`).
    base: str
    # The merged PR whose branch names the issue.
    pull_request: int


@dataclass(frozen=True)
class Epic:
    issue: Issue
    branch: str | None
    branch_error: str | None
    open_sub_issues: int
    total_sub_issues: int
    pr: PullRequest | None
    checks: dict[str, str]
    marker: dict[str, Any] = field(default_factory=dict)
    # The epic PR was merged (by a human): the epic only needs closing.
    pr_merged: bool = False
    # Open "blocked by" dependencies of the epic issue.
    open_blockers: tuple[int, ...] = ()

    @property
    def number(self) -> int:
        return self.issue.number


@dataclass(frozen=True)
class Snapshot:
    tickets: tuple[Ticket, ...]
    pull_requests: tuple[PullRequest, ...]
    epics: tuple[Epic, ...]
    merged_open_issues: tuple[int, ...]
    live_jobs: frozenset[str]
    # Wall clock of the snapshot (epoch seconds), so the decision stays pure.
    now: float = 0.0
    flows_pull_requests: tuple[FlowsPullRequest, ...] = ()
    # The project's drawn workflow differs from the one on the integration branch (picture.py).
    flows_outdated: bool = False
    # Merged urgent fixes whose back-merge PR into the integration branch does not exist yet.
    merged_hotfixes: tuple[HotfixMerge, ...] = ()

    def busy(self, key: str) -> bool:
        return any(job.endswith(f".{key}") for job in self.live_jobs)


def issue_key(number: int) -> str:
    return f"issue{number}"


def pr_key(number: int) -> str:
    return f"pr{number}"


def epic_key(number: int) -> str:
    return f"epic{number}"


@dataclass(frozen=True)
class Action:
    kind: str
    target: int
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    # The path of an item the project marks as priority: its job takes the next free slot before all other work.
    priority: bool = False

    @property
    def job_id(self) -> str:
        key = {
            "implement-issue": issue_key,
            "implement-subissue": issue_key,
            "epic-finish": epic_key,
            "resolve": pr_key,
            "pipeline-error-fix": pr_key,
            "fix-comments": pr_key,
            "review": pr_key,
            "pr-describe": pr_key,
            "live-review": pr_key,
            "sentry-triage": issue_key,
        }[self.kind](self.target)
        return f"{self.kind}.{key}"


# What a job is (flows.py): the tick starts it in its own unit and it holds a slot (workflows/*.md).
JOB_KINDS = frozenset(
    {
        "implement-issue",
        "implement-subissue",
        "epic-finish",
        "resolve",
        "pipeline-error-fix",
        "fix-comments",
        "review",
        "pr-describe",
        "live-review",
        "sentry-triage",
    }
)


# What the tick does itself, without a job and without a slot (tick.execute).
ACTION_KINDS = frozenset(
    {
        "update-workflow-chart",
        "recover-crashed",
        "reject-contract",
        "close-issue",
        "needs-human",
        "update-branch",
        "merge-sub-pr",
        "discard",
        "mark-ready",
        "unmark-ready",
        "mark-flows-pr",
        "request-rebase",
        "close-adopted-stale",
        "back-merge",
    }
)

# A job of the key's kind may run the value's step next, in its own container (flows), when the tick
# would start exactly that step next. Which pairs may share one: the step that judges runs first,
# and none waits for CI in between. review never inherits a container.
CHAINS = {
    "review": "fix-comments",
    "pr-describe": "live-review",
}
