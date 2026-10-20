"""Read GitHub (plus the set of live jobs) into a Snapshot for decide()."""

from __future__ import annotations

import dataclasses
import time
from typing import Any

from ticketloop import contract
from ticketloop.config import Config
from ticketloop.github import GitHub
from ticketloop.model import (
    FLOWS_BRANCH,
    LIVE_CONTEXT,
    READY,
    REVIEW_CONTEXT,
    RUNNING,
    Epic,
    FlowsPullRequest,
    Issue,
    PullRequest,
    Snapshot,
    Ticket,
)


def _issue(raw: dict[str, Any]) -> Issue:
    return Issue(
        number=raw["number"],
        title=raw.get("title", ""),
        body=raw.get("body") or "",
        labels=frozenset(label["name"] for label in raw.get("labels", [])),
    )


def _is_epic(issue: Issue) -> bool:
    try:
        contract.parse_epic_branch(issue.body)
    except contract.ContractError:
        return "- epic:" in issue.body
    return True


def _epic_branch(issue: Issue) -> tuple[str | None, str | None]:
    try:
        return contract.parse_epic_branch(issue.body), None
    except contract.ContractError as error:
        return None, str(error)


def _pull_request(github: GitHub, config: Config, raw: dict[str, Any], detail: dict[str, Any]) -> PullRequest:
    """A task or standalone PR; `raw` from the PR list (or the detail itself), `detail` from its own endpoint."""
    head, base = raw["head"]["ref"], raw["base"]["ref"]
    _, state = github.read_marker(raw["number"])
    return PullRequest(
        number=raw["number"],
        head=head,
        base=base,
        head_sha=raw["head"]["sha"],
        mergeable_state=detail.get("mergeable_state") or "unknown",
        labels=frozenset(label["name"] for label in raw.get("labels", [])),
        auto_merge=raw.get("auto_merge") is not None,
        review_state=github.status_of(raw["head"]["sha"], REVIEW_CONTEXT),
        issue_number=contract.issue_number_of_branch(head),
        marker=state,
        behind_base=base == config.develop and github.behind_by(base=base, head=head) > 0,
        # A standalone PR into develop is judged by CI like the epic PR; task PRs into
        # an epic only by agent-review.
        checks=github.pr_checks(raw["number"], raw["head"]["sha"]) if base == config.develop else {},
    )


def _flows_pull_request(github: GitHub, raw: dict[str, Any]) -> FlowsPullRequest:
    sha = raw["head"]["sha"]
    live = github.status_of(sha, LIVE_CONTEXT)
    return FlowsPullRequest(
        number=raw["number"],
        head_sha=sha,
        labels=frozenset(label["name"] for label in raw.get("labels", [])),
        files=tuple(github.pull_request_files(raw["number"])) if live != "success" else (),
        live_state=live,
    )


def _epic(github: GitHub, config: Config, issue: Issue, pr_raw: dict[str, Any] | None, merged_prs: set[int] | frozenset[int]) -> Epic:
    branch, error = _epic_branch(issue)
    subs = github.sub_issues(issue.number)
    _, state = github.read_marker(issue.number)
    pr, checks = None, {}
    if pr_raw is not None:
        pr = PullRequest(
            number=pr_raw["number"],
            head=pr_raw["head"]["ref"],
            base=pr_raw["base"]["ref"],
            head_sha=pr_raw["head"]["sha"],
            mergeable_state="unknown",
            labels=frozenset(label["name"] for label in pr_raw.get("labels", [])),
            auto_merge=False,
            review_state=None,
            issue_number=None,
            behind_base=github.behind_by(base=config.develop, head=pr_raw["head"]["ref"]) > 0,
        )
        checks = github.pr_checks(pr.number, pr.head_sha)
    return Epic(
        issue=issue,
        branch=branch,
        branch_error=error,
        open_sub_issues=sum(1 for sub in subs if sub.get("state") == "open"),
        total_sub_issues=len(subs),
        pr=pr,
        checks=checks,
        marker=state,
        pr_merged=pr is None and state.get("pr") in merged_prs,
    )


def pull_request(github: GitHub, config: Config, number: int) -> PullRequest:
    """One PR as build() would see it, read afresh (decide.next_step)."""
    detail = github.pull_request(number)
    return _pull_request(github, config, detail, detail)


def epic(github: GitHub, config: Config, number: int) -> Epic:
    """One epic as build() would see it, read afresh (decide.next_step)."""
    issue = _issue(github.issue(number))
    branch, _ = _epic_branch(issue)
    pr_number = github.find_pull_request(head=branch, base=config.develop) if branch else None
    pr_raw = github.pull_request(pr_number) if pr_number is not None else None
    merged = {raw["number"] for raw in github.recently_merged()} if pr_raw is None else set()
    return _epic(github, config, issue, pr_raw, merged)


def build(github: GitHub, config: Config, live_jobs: frozenset[str]) -> Snapshot:
    open_issues = [_issue(raw) for raw in github.open_issues()]
    open_numbers = {issue.number for issue in open_issues}
    raw_prs = github.open_pull_requests()

    pull_requests: list[PullRequest] = []
    flows_prs: list[FlowsPullRequest] = []
    epic_prs: dict[str, dict[str, Any]] = {}
    pr_issue_numbers: set[int] = set()
    for raw in raw_prs:
        head, base = raw["head"]["ref"], raw["base"]["ref"]
        issue_number = contract.issue_number_of_branch(head)
        if head.startswith("epic/") and base == config.develop:
            epic_prs[head] = raw
            continue
        if head == FLOWS_BRANCH and base == config.develop:
            flows_prs.append(_flows_pull_request(github, raw))
            continue
        if issue_number is None or not (base.startswith("epic/") or base == config.develop):
            continue
        pr_issue_numbers.add(issue_number)
        pull_requests.append(_pull_request(github, config, raw, github.pull_request(raw["number"])))

    recently_merged = github.recently_merged()
    merged_prs = {raw["number"] for raw in recently_merged}
    epics: list[Epic] = []
    epic_branches: dict[int, str | None] = {}
    for issue in open_issues:
        if not _is_epic(issue):
            continue
        branch, _ = _epic_branch(issue)
        epic_branches[issue.number] = branch
        epics.append(_epic(github, config, issue, epic_prs.get(branch or ""), merged_prs))

    tickets: list[Ticket] = []
    for issue in open_issues:
        if not issue.labels & {READY, RUNNING}:
            continue
        parsed, error = None, None
        try:
            parsed = contract.parse_ticket(issue.body, config.spec.contract, config.spec.ticket_types)
        except contract.ContractError as exc:
            error = str(exc)
        parent = github.parent(issue.number)
        epic_number = parent["number"] if parent else None
        if epic_number is not None and epic_number not in epic_branches:
            epic_branches[epic_number], _ = _epic_branch(_issue(github.issue(epic_number)))
        blockers = tuple(item["number"] for item in github.blocked_by(issue.number) if item.get("state") == "open")
        _, state = github.read_marker(issue.number)
        tickets.append(
            Ticket(
                issue=issue,
                contract=parsed,
                contract_error=error,
                epic_number=epic_number,
                epic_branch=epic_branches.get(epic_number) if epic_number is not None else None,
                open_blockers=blockers,
                has_open_pr=issue.number in pr_issue_numbers,
                marker=state,
            )
        )

    merged_open = sorted(
        {
            number
            for raw in recently_merged
            if (number := contract.issue_number_of_branch(raw["head"]["ref"])) in open_numbers and number not in pr_issue_numbers
        }
    )
    return Snapshot(
        tickets=tuple(tickets),
        pull_requests=tuple(pull_requests),
        epics=tuple(epics),
        merged_open_issues=tuple(merged_open),
        live_jobs=live_jobs,
        now=time.time(),
        flows_pull_requests=tuple(flows_prs),
    )


# ── recording ────────────────────────────────────────────────────────────────
# A snapshot as JSON: recorded on a real project (`ticketloop snapshot`), it is a fixture that
# shows whether a change to decide keeps every decision (docs/design.md §12, step 2).


def to_json(snap: Snapshot) -> dict[str, Any]:
    def issue(value: Issue) -> dict[str, Any]:
        return {"number": value.number, "title": value.title, "body": value.body, "labels": sorted(value.labels)}

    def pull_request(value: PullRequest) -> dict[str, Any]:
        data = dataclasses.asdict(value)
        data["labels"] = sorted(value.labels)
        return data

    def ticket(value: Ticket) -> dict[str, Any]:
        return {
            "issue": issue(value.issue),
            "contract": dataclasses.asdict(value.contract) if value.contract else None,
            "contract_error": value.contract_error,
            "epic_number": value.epic_number,
            "epic_branch": value.epic_branch,
            "open_blockers": list(value.open_blockers),
            "has_open_pr": value.has_open_pr,
            "marker": value.marker,
        }

    def epic_(value: Epic) -> dict[str, Any]:
        return {
            "issue": issue(value.issue),
            "branch": value.branch,
            "branch_error": value.branch_error,
            "open_sub_issues": value.open_sub_issues,
            "total_sub_issues": value.total_sub_issues,
            "pr": pull_request(value.pr) if value.pr else None,
            "checks": value.checks,
            "marker": value.marker,
            "pr_merged": value.pr_merged,
        }

    return {
        "tickets": [ticket(t) for t in snap.tickets],
        "pull_requests": [pull_request(p) for p in snap.pull_requests],
        "epics": [epic_(e) for e in snap.epics],
        "merged_open_issues": list(snap.merged_open_issues),
        "live_jobs": sorted(snap.live_jobs),
        "now": snap.now,
        "flows_pull_requests": [{**dataclasses.asdict(value), "labels": sorted(value.labels)} for value in snap.flows_pull_requests],
    }


def from_json(data: dict[str, Any]) -> Snapshot:
    def issue(raw: dict[str, Any]) -> Issue:
        return Issue(number=raw["number"], title=raw["title"], body=raw["body"], labels=frozenset(raw["labels"]))

    def pull_request(raw: dict[str, Any]) -> PullRequest:
        return PullRequest(**{**raw, "labels": frozenset(raw["labels"])})

    def ticket(raw: dict[str, Any]) -> Ticket:
        parsed = raw["contract"]
        return Ticket(
            issue=issue(raw["issue"]),
            contract=contract.TicketContract(
                type=str(parsed["type"]),
                reqs=tuple(parsed.get("reqs") or ()),
                e2e_reqs=tuple(parsed.get("e2e_reqs") or ()),
                criteria=tuple(parsed.get("criteria") or ()),
            )
            if parsed
            else None,
            contract_error=raw["contract_error"],
            epic_number=raw["epic_number"],
            epic_branch=raw["epic_branch"],
            open_blockers=tuple(raw["open_blockers"]),
            has_open_pr=raw["has_open_pr"],
            marker=raw["marker"],
        )

    def epic_(raw: dict[str, Any]) -> Epic:
        return Epic(
            issue=issue(raw["issue"]),
            branch=raw["branch"],
            branch_error=raw["branch_error"],
            open_sub_issues=raw["open_sub_issues"],
            total_sub_issues=raw["total_sub_issues"],
            pr=pull_request(raw["pr"]) if raw["pr"] else None,
            checks=raw["checks"],
            marker=raw["marker"],
            pr_merged=raw["pr_merged"],
        )

    return Snapshot(
        tickets=tuple(ticket(t) for t in data["tickets"]),
        pull_requests=tuple(pull_request(p) for p in data["pull_requests"]),
        epics=tuple(epic_(e) for e in data["epics"]),
        merged_open_issues=tuple(data["merged_open_issues"]),
        live_jobs=frozenset(data["live_jobs"]),
        now=float(data["now"]),
        flows_pull_requests=tuple(
            FlowsPullRequest(**{**raw, "labels": frozenset(raw["labels"]), "files": tuple(raw["files"])})
            for raw in data.get("flows_pull_requests", [])
        ),
    )
