"""The Sentry intake: Sentry issues become tickets, and the tickets' outcome goes back to Sentry (ADR-0014).

At most every `EVERY_SEC` per project, from the tick, and never a reason to stop the loop:

1. **Sync.** A closed `sentry` ticket that is not yet `sentry:synced` carries its outcome over: closed as
   completed (its fix merged) resolves the Sentry issue in the next release, closed as not planned
   archives it until it escalates. Then it gets `sentry:synced`.
2. **Intake.** Every unresolved Sentry issue of the configured projects, in every environment, without an
   open ticket becomes a ticket with `sentry` and `sentry:triage`: technical data only (sentry.technical),
   linked by the hidden line `<!-- sentry:<id> -->`. An issue whose last ticket is synced and that is
   unresolved again is a regression (or archived noise that escalated): it gets a new ticket that names the
   old one. Issues first seen within the last day always come in; older ones (the backlog) at most
   `sentry.backlog_per_day` a day, most recently seen first.
3. **Digest.** In a new week, one `sentry:digest` issue lists last week's tickets archived as noise.

The triage job (`sentry-triage`, flows.py) then sorts each `sentry:triage` ticket into a defect or noise.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ticketloop import sentry
from ticketloop.config import Config, CoreConfig
from ticketloop.github import GitHub
from ticketloop.shell import log

STAMP = "sentry.stamp"
EVERY_SEC = 600
NEW_WITHIN_SEC = 24 * 3600


@dataclass
class Report:
    synced: list[int] = field(default_factory=list)
    created: list[int] = field(default_factory=list)
    digest: int | None = None
    # Unresolved Sentry issues seen, and those left for a later day by the backlog's share.
    unresolved: int = 0
    deferred: int = 0


def _when(stamp: str | None) -> float:
    if not stamp:
        return 0.0
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _due(stamp: Path, now: float) -> bool:
    try:
        return now - stamp.stat().st_mtime >= EVERY_SEC
    except FileNotFoundError:
        return True


def run(core: CoreConfig, configs: Sequence[Config], *, now: float | None = None) -> None:
    """One pass for every project with a `sentry` section and a token, when it is due."""
    now = time.time() if now is None else now
    for config in configs:
        if not (config.spec.sentry.enabled and config.sentry_token):
            continue
        stamp = config.state_dir / STAMP
        if not _due(stamp, now):
            continue
        try:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.touch()
            client = sentry.Sentry(config.spec.sentry.url, config.spec.sentry.org, config.sentry_token)
            report = sync(config, GitHub(config.repo, config.token), client, now=now)
            # Every pass logs, so a quiet pass and one that never ran can be told apart.
            log(
                f"{config.project}: sentry pass: {report.unresolved} unresolved, new tickets {report.created}, "
                f"{report.deferred} left to the backlog, synced {report.synced}, digest {report.digest}"
            )
        except Exception as error:  # noqa: BLE001 - the intake never stops the loop; the next pass tries again
            log(f"{config.project}: sentry intake failed: {error!r}")


def sync(config: Config, github: GitHub, client: sentry.Sentry, *, now: float) -> Report:
    report = Report()
    github.ensure_labels(sentry.LABELS)
    tickets = [ticket for ticket in github.labelled_issues(sentry.LABEL) if sentry.linked_id(ticket.get("body"))]
    for ticket in tickets:
        if _carry_over(client, ticket):
            github.add_labels(ticket["number"], sentry.SYNCED)
            ticket["labels"] = [*ticket.get("labels", []), {"name": sentry.SYNCED}]
            report.synced.append(ticket["number"])
    spec = config.spec.sentry
    project_ids = [client.project_id(slug) for slug in spec.projects]
    backlog_left = spec.backlog_per_day - sum(
        1 for ticket in tickets if sentry.is_backlog(ticket.get("body")) and now - _when(ticket.get("created_at")) < 24 * 3600
    )
    unresolved = client.unresolved(project_ids)
    report.unresolved = len(unresolved)
    for issue in unresolved:
        decision = _intake(issue, tickets, now=now)
        if decision is None:
            continue
        backlog, previous = decision
        if backlog and previous is None:
            if backlog_left <= 0:
                report.deferred += 1
                continue
            backlog_left -= 1
        report.created.append(_open_ticket(github, client, issue, backlog=backlog and previous is None, previous=previous))
    report.digest = _digest(github, tickets, now=now)
    return report


def _labels(ticket: dict[str, Any]) -> set[str]:
    return {label["name"] if isinstance(label, dict) else str(label) for label in ticket.get("labels") or []}


def _carry_over(client: sentry.Sentry, ticket: dict[str, Any]) -> bool:
    """Carry a closed ticket's outcome over to Sentry; True once it is (or can never be) carried over."""
    if ticket.get("state") != "closed" or sentry.SYNCED in _labels(ticket):
        return False
    issue_id = sentry.linked_id(ticket.get("body"))
    assert issue_id is not None
    try:
        # Not planned, or a duplicate of another ticket: nobody fixes it under this ticket.
        if ticket.get("state_reason") in ("not_planned", "duplicate"):
            client.archive(issue_id)
        else:
            client.resolve(issue_id)
    except sentry.SentryError as error:
        if error.status != 404:
            raise
        log(f"sentry issue {issue_id} of #{ticket['number']} is gone (deleted or merged)")
    return True


def _intake(issue: dict[str, Any], tickets: list[dict[str, Any]], *, now: float) -> tuple[bool, dict[str, Any] | None] | None:
    """Whether an unresolved Sentry issue needs a ticket: None if not, else (backlog, the earlier ticket it comes back from)."""
    linked = [ticket for ticket in tickets if sentry.linked_id(ticket.get("body")) == str(issue["id"])]
    if any(ticket.get("state") == "open" or sentry.SYNCED not in _labels(ticket) for ticket in linked):
        # In work, or its outcome not yet carried over: nothing new.
        return None
    previous = max(linked, key=lambda ticket: ticket["number"]) if linked else None
    backlog = now - _when(issue.get("firstSeen")) >= NEW_WITHIN_SEC
    return backlog, previous


def _open_ticket(github: GitHub, client: sentry.Sentry, issue: dict[str, Any], *, backlog: bool, previous: dict[str, Any] | None) -> int:
    issue_id = str(issue["id"])
    try:
        event = client.latest_event(issue_id)
    except sentry.SentryError as error:
        log(f"sentry issue {issue_id}: no event ({error}); the ticket carries the issue only")
        event = {}
    lines = [sentry.link(issue_id, backlog=backlog), ""]
    if previous is not None:
        again = (
            "escalated after it was archived as noise in" if previous.get("state_reason") == "not_planned" else "regressed after the fix of"
        )
        lines += [f"This Sentry issue {again} #{previous['number']}.", ""]
    lines += ["A Sentry issue; the triage agent sorts it into a defect or noise.", "", sentry.technical(issue, event)]
    title = sentry.redact(str(issue.get("title") or "Sentry issue"))[:120]
    return github.create_issue(title=f"Sentry: {title}", body="\n".join(lines), labels=[sentry.LABEL, sentry.TRIAGE])


def _week(moment: datetime) -> str:
    year, week, _ = moment.isocalendar()
    return f"{year}-W{week:02d}"


def _digest(github: GitHub, tickets: list[dict[str, Any]], *, now: float) -> int | None:
    """Last week's noise as one issue, once per week; None when there is none or it exists."""
    today = datetime.fromtimestamp(now, UTC)
    last_week = _week(today - timedelta(days=7))
    title = f"Sentry noise of {last_week}"
    if any(ticket.get("title") == title for ticket in github.labelled_issues(sentry.DIGEST)):
        return None
    noise = [
        ticket
        for ticket in tickets
        if sentry.NOISE in _labels(ticket)
        and ticket.get("closed_at")
        and _week(datetime.fromtimestamp(_when(ticket["closed_at"]), UTC)) == last_week
    ]
    if not noise:
        return None
    lines = [
        f"The triage agent archived these Sentry issues as noise in {last_week}: Sentry brings each back when it escalates.",
        "To have one triaged again, reopen it, say in a comment what the agent missed and set `sentry:triage`.",
        "",
        *(f"- #{ticket['number']} {ticket.get('title', '')}" for ticket in sorted(noise, key=lambda ticket: ticket["number"])),
    ]
    return github.create_issue(title=title, body="\n".join(lines), labels=[sentry.LABEL, sentry.DIGEST])
