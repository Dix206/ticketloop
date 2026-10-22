"""Snapshot of GitHub state and the actions a tick derives from it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ticketloop.contract import TicketContract, task_branch

READY = "agent:ready"
RUNNING = "agent:running"
BLOCKED = "agent:blocked"
NEEDS_HUMAN = "needs-human"
LABELS = {
    READY: ("0e8a16", "May be pulled by the agent loop"),
    RUNNING: ("fbca04", "A run works on it (a comment names the run id)"),
    BLOCKED: ("d93f0b", "Self-repair exhausted; see the postmortem comment"),
    NEEDS_HUMAN: ("b60205", "Negative verdict or live verification done; a human decides (merging is a human's call)"),
}

REVIEW_CONTEXT = "agent-review"
LIVE_CONTEXT = "live-verification"
# The project's picture, proposed by the supervisor on its own branch (picture.py).
FLOWS_FILE = ".ticketloop/FLOWS.md"
FLOWS_HTML = ".ticketloop/FLOWS.html"
FLOWS_MERMAID = ".ticketloop/mermaid.min.js"
FLOWS_FILES = frozenset({FLOWS_FILE, FLOWS_HTML, FLOWS_MERMAID})
FLOWS_BRANCH = "ticketloop/flows"
FAILED_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "action_required", "error", "startup_failure"})


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    labels: frozenset[str]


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

    @property
    def number(self) -> int:
        return self.issue.number

    @property
    def branch(self) -> str:
        ticket_type = self.contract.type if self.contract else "impl"
        return task_branch(self.issue.number, self.issue.title, ticket_type, self.epic_branch)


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
    # Only read for standalone PRs into develop: check name → conclusion (or "pending").
    checks: dict[str, str] = field(default_factory=dict)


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
    # Wall clock of the snapshot (epoch seconds), so decide() stays pure.
    now: float = 0.0
    flows_pull_requests: tuple[FlowsPullRequest, ...] = ()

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

    @property
    def job_id(self) -> str:
        key = {
            "implement": issue_key,
            "review": pr_key,
            "review-fix": pr_key,
            "resolve": pr_key,
            "pr-finish": pr_key,
            "pr-fix": pr_key,
            "epic-finish": epic_key,
            "epic-fix": epic_key,
            "epic-sync": epic_key,
            "epic-describe": epic_key,
            "live-verify": epic_key,
            "pr-describe": pr_key,
            "pr-live-verify": pr_key,
        }[self.kind](self.target)
        return f"{self.kind}.{key}"


JOB_KINDS = frozenset(
    {
        "implement",
        "review",
        "review-fix",
        "resolve",
        "pr-finish",
        "pr-fix",
        "epic-finish",
        "epic-fix",
        "epic-sync",
        "epic-describe",
        "live-verify",
        "pr-describe",
        "pr-live-verify",
    }
)


# What the tick does itself, without a job and without a slot (tick.execute).
ACTION_KINDS = frozenset(
    {
        "close-merged",
        "mark-flows-pr",
        "recover-crashed",
        "reject-contract",
        "needs-human",
        "update-branch",
        "merge-sub-pr",
        "discard",
        "close-epic",
    }
)

# A job of the key's kind may run the value's step next, in its own container (flows), when
# decide() would start exactly that step next. Which pairs may share one (ADR-0042, Nachtrag):
# the step that judges runs first, and none waits for CI in between. review never inherits a container.
CHAINS = {
    "review": "review-fix",
    "pr-describe": "pr-live-verify",
    "epic-describe": "live-verify",
}
