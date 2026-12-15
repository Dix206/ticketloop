"""GitHub's issue types as the loop needs them: the check in `bootstrap` and the one-off migration.

The issue type says what a ticket is (contract.py, ADR-0015). The types belong to the repository's
organization, and only an organization owner can create them: the loop checks, it never creates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ticketloop import contract
from ticketloop.github import GitHub

HOW_TO = "an organization owner creates them: organization Settings → Planning → Issue types → Create new type (docs/setup.md)"

# The ticket type a body named with `- type:` before ADR-0015, and the issue type it becomes.
_OLD_TYPES = {
    "fix": contract.BUG,
    "security": contract.MAINTENANCE,
    "refactor": contract.REFACTOR,
    "journey": contract.TASK,
}
_TYPE_LINE = re.compile(r"^[ \t]*[-*][ \t]*type[ \t]*:[ \t]*([a-z-]+).*\n?", re.MULTILINE)
_EPIC_LINE = re.compile(r"^([ \t]*[-*][ \t]*)epic([ \t]*:)", re.MULTILINE)


def missing(github: GitHub) -> list[str]:
    """The issue types the loop needs that the repository's organization does not offer."""
    offered = set(github.issue_types())
    return [name for name in contract.REQUIRED_ISSUE_TYPES if name not in offered]


@dataclass(frozen=True)
class Change:
    number: int
    title: str
    issue_type: str
    body: str | None = None
    label: str | None = None
    problem: str = ""


def _without_empty_agent(body: str) -> str:
    """Drop a `## Agent` heading that has nothing left under it."""
    if contract.section(body, "Agent"):
        return body
    return re.sub(r"\n*^##\s+Agent\s*$\n*", "\n", body, flags=re.MULTILINE | re.IGNORECASE).rstrip() + "\n"


def plan(raw: dict[str, Any], has_parent: bool) -> Change | None:
    """What the migration does to one open issue; None when it has no `- type:` or `- epic:` to carry over."""
    body = raw.get("body") or ""
    agent = contract.section(body, "Agent")
    number, title = int(raw["number"]), str(raw.get("title") or "")
    current = (raw.get("type") or {}).get("name") if isinstance(raw.get("type"), dict) else None
    if re.search(r"^\s*[-*]\s*epic\s*:", agent, re.MULTILINE):
        wanted, label = contract.EPIC, None
        new_body = _EPIC_LINE.sub(r"\1branch\2", body, count=1)
    else:
        found = _TYPE_LINE.search(agent)
        if not found:
            return None
        old = found.group(1)
        if old == "impl":
            wanted = contract.TASK if has_parent else contract.FEATURE
        elif old in _OLD_TYPES:
            wanted = _OLD_TYPES[old]
        else:
            return Change(number, title, "", problem=f"unknown `- type: {old}`")
        label = contract.JOURNEY_LABEL if old == "journey" else None
        new_body = _without_empty_agent(_TYPE_LINE.sub("", body, count=1))
    if current and current != wanted:
        return Change(number, title, wanted, problem=f"has the issue type {current}, the body says {wanted}: left as it is")
    return Change(number, title, wanted, body=new_body, label=label)


def migrate(github: GitHub, *, apply: bool) -> list[Change]:
    """Carry `- type:` and `- epic:` of every open issue over to its issue type; with apply=False only report."""
    changes: list[Change] = []
    for raw in github.open_issues():
        change = plan(raw, has_parent=github.parent(int(raw["number"])) is not None)
        if change is None:
            continue
        changes.append(change)
        if not apply or change.problem:
            continue
        github.set_issue_type(change.number, change.issue_type)
        if change.body is not None:
            github.edit_issue(change.number, body=change.body)
        if change.label:
            github.add_labels(change.number, change.label)
    return changes
