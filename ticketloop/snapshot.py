"""Read GitHub (plus the set of live jobs) into a Snapshot for the tick's decision (engine.py)."""

from __future__ import annotations

import dataclasses
import time
from datetime import datetime
from typing import Any

from ticketloop import contract, sentry
from ticketloop.config import Config
from ticketloop.github import GitHub
from ticketloop.model import (
    FLOWS_BRANCH,
    LIVE_CONTEXT,
    NEEDS_HUMAN,
    READY,
    REVIEW_CONTEXT,
    RUNNING,
    Epic,
    FlowsPullRequest,
    HotfixMerge,
    Issue,
    PullRequest,
    Snapshot,
    Ticket,
    backmerge_target,
)
from ticketloop.shell import log


def _issue(raw: dict[str, Any]) -> Issue:
    return Issue(
        number=raw["number"],
        title=raw.get("title", ""),
        body=raw.get("body") or "",
        labels=frozenset(label["name"] for label in raw.get("labels", [])),
        issue_type=issue_type_of(raw),
    )


def issue_type_of(raw: dict[str, Any] | None) -> str:
    """The name of an issue's GitHub issue type; empty when it has none."""
    value = (raw or {}).get("type")
    return str(value.get("name") or "") if isinstance(value, dict) else ""


_UNCHECKED = object()


def parse(config: Config, raw: dict[str, Any], *, parent: dict[str, Any] | None | object = _UNCHECKED) -> contract.TicketContract:
    """An issue's ticket contract by the project's strategy; `parent` given (None: it has none), its place is checked too."""
    issue_type = issue_type_of(raw)
    if parent is not _UNCHECKED:
        contract.check_parent(issue_type, issue_type_of(parent) if isinstance(parent, dict) else None)
    body, number = raw.get("body"), raw.get("number")
    return contract.parse_ticket(
        body if isinstance(body, str) else "",
        config.spec.contract,
        config.spec.ticket_types,
        config.hotfix_bases,
        issue_type=issue_type,
        labels=_label_names(raw.get("labels")),
        number=number if isinstance(number, int) else None,
    )


def _label_names(labels: Any) -> frozenset[str]:
    if not isinstance(labels, list):
        return frozenset()
    return frozenset(str(label["name"]) for label in labels if isinstance(label, dict) and "name" in label)


def _raw(issue: Issue) -> dict[str, Any]:
    """An Issue back in GitHub's shape, for parse()."""
    return {
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "labels": [{"name": name} for name in issue.labels],
        "type": {"name": issue.issue_type} if issue.issue_type else None,
    }


def _epic_branch(issue: Issue) -> tuple[str | None, str | None]:
    try:
        return contract.parse_epic_branch(issue.body), None
    except contract.ContractError as error:
        return None, str(error)


def _timestamp(value: Any) -> float:
    """A GitHub ISO timestamp as epoch seconds; 0.0 when it cannot be read."""
    if not isinstance(value, str) or not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _pull_request(
    github: GitHub,
    config: Config,
    raw: dict[str, Any],
    detail: dict[str, Any],
    *,
    epic_number: int | None = None,
    priority: bool = False,
    skip_live_review: bool = False,
) -> PullRequest:
    """Any PR the loop works on: a task into its epic, a task or the epic into develop; `raw` from the PR list (or the detail itself)."""
    head, base, sha = raw["head"]["ref"], raw["base"]["ref"], raw["head"]["sha"]
    author = str((raw.get("user") or detail.get("user") or {}).get("login") or "")
    _, state = github.read_marker(raw["number"])
    statuses = _carry_over_statuses(github, config, raw["number"], base, sha, github.statuses(sha))
    return PullRequest(
        number=raw["number"],
        head=head,
        base=base,
        head_sha=sha,
        mergeable_state=detail.get("mergeable_state") or "unknown",
        labels=frozenset(label["name"] for label in raw.get("labels", [])),
        auto_merge=raw.get("auto_merge") is not None,
        review_state=statuses.get(REVIEW_CONTEXT),
        issue_number=contract.issue_number_of_branch(head),
        marker=state,
        # A PR into develop (or into a hotfix base) is behind it when its ruleset is strict, and cannot merge.
        behind_base=base in (config.develop, *config.hotfix_bases) and github.behind_by(base=base, head=head) > 0,
        checks=github.pr_checks(raw["number"], sha),
        epic_number=epic_number,
        open_threads=github.open_thread_count(raw["number"]),
        live_state=statuses.get(LIVE_CONTEXT),
        author=author,
        created_at=_timestamp(raw.get("created_at") or detail.get("created_at")),
        adopted=author in config.adopt_authors,
        priority=priority,
        skip_live_review=skip_live_review,
    )


def _carry_over_statuses(github: GitHub, config: Config, number: int, base: str, sha: str, statuses: dict[str, str]) -> dict[str, str]:
    """A head that only merged the base into the PR keeps the previous head's green review and live review.

    Both statuses belong to a commit, and the loop's own `update-branch` makes a new one. When the PR's files are
    byte-identical before and after that merge, the verdicts still hold: they are set on the new head, as a ruleset
    that requires `agent-review` needs them there too. CI runs on the new head by itself.
    """
    missing = [context for context in (REVIEW_CONTEXT, LIVE_CONTEXT) if statuses.get(context) in (None, "")]
    if not missing or base not in (config.develop, *config.hotfix_bases):
        return statuses
    previous = github.merged_base_parent(sha)
    if previous is None:
        return statuses
    earlier = github.statuses(previous)
    carried = [context for context in missing if earlier.get(context) == "success"]
    if not carried:
        return statuses
    before = github.pull_request_blobs(base=base, head=previous)
    if before is None or before != github.pull_request_blobs(base=base, head=sha):
        return statuses
    for context in carried:
        github.set_status(
            sha,
            context=context,
            state="success",
            description=f"Carried over from {previous[:8]}: base merged, the PR's files are unchanged",
        )
    log(f"#{number}: {', '.join(carried)} carried over from {previous[:8]} to {sha[:8]} (only the base was merged)")
    return {**statuses, **{context: "success" for context in carried}}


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


def _epic(github: GitHub, issue: Issue, pr: PullRequest | None, merged_prs: set[int] | frozenset[int]) -> Epic:
    branch, error = _epic_branch(issue)
    subs = github.sub_issues(issue.number)
    _, state = github.read_marker(issue.number)
    return Epic(
        issue=issue,
        branch=branch,
        branch_error=error,
        open_sub_issues=sum(1 for sub in subs if sub.get("state") == "open"),
        total_sub_issues=len(subs),
        pr=pr,
        checks=pr.checks if pr is not None else {},
        marker=state,
        pr_merged=pr is None and state.get("pr") in merged_prs,
        open_blockers=tuple(item["number"] for item in github.blocked_by(issue.number) if item.get("state") == "open"),
    )


def pull_request(github: GitHub, config: Config, number: int) -> PullRequest:
    """One PR as build() would see it, read afresh (engine.next_step)."""
    detail = github.pull_request(number)
    issue_number = contract.issue_number_of_branch(detail["head"]["ref"])
    labels = _issue(github.issue(issue_number)).labels if issue_number is not None else frozenset()
    return _pull_request(
        github,
        config,
        detail,
        detail,
        priority=bool(labels & config.priority_labels),
        skip_live_review=bool(labels & config.live_skip_labels),
    )


def build(github: GitHub, config: Config, live_jobs: frozenset[str]) -> Snapshot:
    open_issues = [_issue(raw) for raw in github.open_issues()]
    open_numbers = {issue.number for issue in open_issues}
    labels_by_number = {issue.number: issue.labels for issue in open_issues}
    epic_issues = [issue for issue in open_issues if issue.is_epic]
    epic_by_branch: dict[str, Issue] = {}
    for issue in epic_issues:
        branch, _ = _epic_branch(issue)
        if branch is not None:
            epic_by_branch[branch] = issue

    pull_requests: list[PullRequest] = []
    flows_prs: list[FlowsPullRequest] = []
    epic_prs: dict[str, PullRequest] = {}
    pr_issue_numbers: set[int] = set()
    open_prs = github.open_pull_requests()
    for raw in open_prs:
        head, base = raw["head"]["ref"], raw["base"]["ref"]
        issue_number = contract.issue_number_of_branch(head)
        if head.startswith("epic/") and base == config.develop:
            owner = epic_by_branch.get(head)
            if owner is not None:
                pr = _pull_request(github, config, raw, github.pull_request(raw["number"]), epic_number=owner.number)
                epic_prs[head] = pr
                pull_requests.append(pr)
            continue
        if head == FLOWS_BRANCH and base == config.develop:
            flows_prs.append(_flows_pull_request(github, raw))
            continue
        if backmerge_target(head) is not None and base == config.develop:
            # A merged hotfix base on its way into the integration branch: a PR like any other,
            # with the supervisor's own branch as its head.
            pull_requests.append(_pull_request(github, config, raw, github.pull_request(raw["number"])))
            continue
        author = str((raw.get("user") or {}).get("login") or "")
        if author in config.adopt_authors and base == config.develop:
            # A bot's PR the loop adopts although no ticket branch names an issue.
            pull_requests.append(_pull_request(github, config, raw, github.pull_request(raw["number"])))
            continue
        if issue_number is None or not (base.startswith("epic/") or base == config.develop or base in config.hotfix_bases):
            continue
        pr_issue_numbers.add(issue_number)
        pull_requests.append(
            _pull_request(
                github,
                config,
                raw,
                github.pull_request(raw["number"]),
                priority=bool(labels_by_number.get(issue_number, frozenset()) & config.priority_labels),
                skip_live_review=bool(labels_by_number.get(issue_number, frozenset()) & config.live_skip_labels),
            )
        )

    recently_closed = github.recently_closed()
    recently_merged = [raw for raw in recently_closed if raw.get("merged_at")]
    merged_prs = {raw["number"] for raw in recently_merged}
    epics: list[Epic] = []
    epic_branches: dict[int, str | None] = {}
    for issue in epic_issues:
        branch, _ = _epic_branch(issue)
        epic_branches[issue.number] = branch
        epics.append(_epic(github, issue, epic_prs.get(branch or ""), merged_prs))

    tickets: list[Ticket] = []
    for issue in open_issues:
        # A ticket the Sentry intake opened is in the snapshot for its triage (rules.sentry_triage_tickets).
        if not issue.labels & {READY, RUNNING, sentry.TRIAGE} or issue.number in epic_branches:
            continue
        parent = github.parent(issue.number)
        parsed, error = None, None
        try:
            parsed = parse(config, _raw(issue), parent=parent)
        except contract.ContractError as exc:
            error = str(exc)
        epic_number: int | None = parent["number"] if parent else None
        epic_needs_human = False
        if parent is not None and epic_number is not None:
            parent_issue = _issue(parent)
            epic_needs_human = NEEDS_HUMAN in parent_issue.labels
            if epic_number not in epic_branches:
                epic_branches[epic_number], _ = _epic_branch(parent_issue)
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
                epic_needs_human=epic_needs_human,
            )
        )

    hotfix_bases = set(config.hotfix_bases)
    # A merged hotfix PR is done with once a PR (open, merged or closed) carries it into the integration branch.
    carried = {target for raw in [*open_prs, *recently_merged] if (target := backmerge_target(raw["head"]["ref"])) is not None}
    merged_hotfixes = sorted(
        {
            HotfixMerge(issue=number, base=raw["base"]["ref"], pull_request=raw["number"])
            for raw in recently_merged
            if raw["base"]["ref"] in hotfix_bases
            and (number := contract.issue_number_of_branch(raw["head"]["ref"])) is not None
            and raw["number"] not in carried
            and number not in pr_issue_numbers
        },
        key=lambda merge: (merge.issue, merge.base),
    )
    open_by_number = {issue.number: issue for issue in open_issues}
    merged_open = sorted(
        {
            number
            for raw in recently_merged
            if raw["base"]["ref"] not in hotfix_bases
            and (number := contract.issue_number_of_branch(raw["head"]["ref"])) in open_numbers
            and number not in pr_issue_numbers
            and not _awaits_hotfix_base(github, config, open_by_number[number], raw)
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
        merged_hotfixes=tuple(merged_hotfixes),
    )


# ── recording ────────────────────────────────────────────────────────────────
# A snapshot as JSON: recorded on a real project (`ticketloop snapshot`), it is a fixture that
# shows whether a change to decide keeps every decision.


def to_json(snap: Snapshot) -> dict[str, Any]:
    def issue(value: Issue) -> dict[str, Any]:
        return {
            "number": value.number,
            "title": value.title,
            "body": value.body,
            "labels": sorted(value.labels),
            "issue_type": value.issue_type,
        }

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
            "epic_needs_human": value.epic_needs_human,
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
            "open_blockers": list(value.open_blockers),
        }

    return {
        "tickets": [ticket(t) for t in snap.tickets],
        "pull_requests": [pull_request(p) for p in snap.pull_requests],
        "epics": [epic_(e) for e in snap.epics],
        "merged_open_issues": list(snap.merged_open_issues),
        "live_jobs": sorted(snap.live_jobs),
        "now": snap.now,
        "flows_pull_requests": [{**dataclasses.asdict(value), "labels": sorted(value.labels)} for value in snap.flows_pull_requests],
        "flows_outdated": snap.flows_outdated,
        "merged_hotfixes": [dataclasses.asdict(value) for value in snap.merged_hotfixes],
    }


def from_json(data: dict[str, Any]) -> Snapshot:
    def issue(raw: dict[str, Any]) -> Issue:
        return Issue(
            number=raw["number"],
            title=raw["title"],
            body=raw["body"],
            labels=frozenset(raw["labels"]),
            issue_type=raw.get("issue_type", ""),
        )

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
                base=str(parsed.get("base") or ""),
            )
            if parsed
            else None,
            contract_error=raw["contract_error"],
            epic_number=raw["epic_number"],
            epic_branch=raw["epic_branch"],
            open_blockers=tuple(raw["open_blockers"]),
            has_open_pr=raw["has_open_pr"],
            marker=raw["marker"],
            epic_needs_human=raw.get("epic_needs_human", False),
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
            open_blockers=tuple(raw.get("open_blockers", ())),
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
        flows_outdated=bool(data.get("flows_outdated", False)),
        merged_hotfixes=tuple(HotfixMerge(**raw) for raw in data.get("merged_hotfixes", [])),
    )


def _awaits_hotfix_base(github: GitHub, config: Config, issue: Issue, raw_pr: dict[str, Any]) -> bool:
    """An urgent ticket (`- base: main`) is done only once its merged PR is in that base.

    A PR that went into the integration branch (an earlier fix of the same finding) says nothing about
    production: the ticket stays open until the base contains it. Tickets without a base are unaffected.
    """
    try:
        parsed = parse(config, _raw(issue))
    except contract.ContractError:
        return False
    if not parsed.base:
        return False
    sha = raw_pr.get("merge_commit_sha")
    return not sha or github.behind_by(base=sha, head=parsed.base) > 0
