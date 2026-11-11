"""Snapshot building blocks the tick's tests share: a project, and tickets, PRs and epics to put in a snapshot."""

from __future__ import annotations

import dataclasses

from ticketloop.config import Config
from ticketloop.contract import TicketContract
from ticketloop.model import Epic, FlowsPullRequest, Issue, PullRequest, Snapshot, Ticket
from ticketloop.project import JourneySpec, Models, ProjectSpec

# The project most rules are written against: tickets name REQ-IDs, epics end in a journey.
REQ_SPEC = ProjectSpec(
    apps=(),
    models=Models(implementer="m-impl", reviewer="m-review", resolver="m-resolve", fixer="m"),
    contract="req-ids",
    ticket_types=("impl", "fix", "journey", "security"),
    journeys=JourneySpec(app="e2e", glob="apps/e2e/tests/journeys/*.spec.ts"),
)

CONFIG = Config(
    repo="o/r",
    repo_dir=None,  # type: ignore[arg-type]
    runs_dir=None,  # type: ignore[arg-type]
    logs_dir=None,  # type: ignore[arg-type]
    develop="develop",
    hotfix_bases=(),
    implementer_agent="implementer",
    reviewer_agent="reviewer",
    resolver_agent="resolver",
    fixer_model="m",
    gate_rounds=4,
    gate_timeout_sec=7200,
    test_timeout_factor=3,
    infra_retries=1,
    resolver_attempts=2,
    restarts=1,
    pr_fix_local_rounds=2,
    agent_timeout_sec=60,
    rate_limit_pause_sec=600,
    state_dir=None,  # type: ignore[arg-type]
    run_image="ticketloop-shop:test",
    image_build_args=(),
    run_runtime="sysbox-runc",
    run_network="ticketloop-runs",
    run_memory="5g",
    run_cpus="3",
    run_pids=4096,
    run_dns=("1.1.1.1",),
    run_env_file=None,  # type: ignore[arg-type]
    run_opencode_auth=None,  # type: ignore[arg-type]
    git_name="shop-bot",
    git_email="bot@example.org",
    grafana_url="",
    project="shop",
    spec=REQ_SPEC,
    comment_rounds=4,
    check_fix_attempts=2,
)

# Strategy `merge.sub_pr: supervisor`: the tick merges a sub-PR itself.
SUPERVISOR = dataclasses.replace(CONFIG, spec=dataclasses.replace(CONFIG.spec, sub_pr_merge="supervisor"))
AUTO_MERGE = dataclasses.replace(CONFIG, spec=dataclasses.replace(CONFIG.spec, sub_pr_merge="auto-merge"))


def ticket(number: int, *labels: str, epic: int | None = 1, blockers: tuple[int, ...] = (), **kw) -> Ticket:
    return Ticket(
        issue=Issue(number=number, title=f"Ticket {number}", body="", labels=frozenset(labels)),
        contract=kw.pop("contract", TicketContract(type="impl", reqs=("REQ-A-001-S1",))),
        contract_error=kw.pop("contract_error", None),
        epic_number=epic,
        epic_branch="epic/x" if epic else None,
        open_blockers=blockers,
        has_open_pr=kw.pop("has_open_pr", False),
        marker=kw.pop("marker", {}),
        epic_needs_human=kw.pop("epic_needs_human", False),
    )


def pr(number: int, **kw) -> PullRequest:
    """A task PR into its epic's branch; `into_develop=True` for a standalone task, `epic=True` for the epic's own PR."""
    into_develop = kw.pop("into_develop", False)
    epic = kw.pop("epic", False)
    values = dict(
        number=number,
        head="epic/x" if epic else f"task/{number}-x",
        base="develop" if (into_develop or epic) else "epic/x",
        head_sha="abc",
        mergeable_state="clean",
        labels=frozenset(),
        auto_merge=False,
        review_state=None,
        issue_number=None if epic else number,
        marker={},
        checks={"ci": "success"},
    )
    values.update(kw)
    return PullRequest(**values)


def epic(**kw) -> Epic:
    values = dict(
        issue=Issue(number=1, title="Epic", body="", labels=frozenset()),
        branch="epic/x",
        branch_error=None,
        open_sub_issues=0,
        total_sub_issues=3,
        pr=None,
        checks={},
        marker={},
    )
    values.update(kw)
    return Epic(**values)


def flows_pr(number: int = 50, **kw) -> FlowsPullRequest:
    values = dict(number=number, head_sha="f00", labels=frozenset(), files=(".ticketloop/FLOWS.md",), live_state=None)
    values.update(kw)
    return FlowsPullRequest(**values)


def snap(tickets=(), prs=(), epics=(), merged=(), jobs=(), flows=(), now=1000.0, flows_outdated=False, hotfixes=()) -> Snapshot:
    return Snapshot(
        tickets=tuple(tickets),
        pull_requests=tuple(prs),
        epics=tuple(epics),
        merged_open_issues=tuple(merged),
        live_jobs=frozenset(jobs),
        now=now,
        flows_pull_requests=tuple(flows),
        flows_outdated=flows_outdated,
        merged_hotfixes=tuple(hotfixes),
    )


def kinds(actions) -> list[tuple[str, int]]:
    return [(action.kind, action.target) for action in actions]


def workflow_refusal(file: str = ".github/workflows/quality-checks.yml", sha: str = "a" * 40, branch: str = "task/7-x"):
    """The error a push raises when GitHub refuses it for the missing `workflow` scope."""
    from ticketloop.shell import CommandError
    from ticketloop.workspace import WorkflowScopeRejected

    output = (
        f" ! [remote rejected] {sha} -> {branch} (refusing to allow a Personal Access Token to create or update "
        f"workflow `{file}` without `workflow` scope)\nerror: failed to push some refs\n"
    )
    return WorkflowScopeRejected(CommandError(["git", "-C", "/r", "push", "origin", f"{sha}:refs/heads/{branch}"], 1, output))
