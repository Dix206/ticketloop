"""The ticket contract: what an issue must contain for the supervisor to pick it up.

Written by /to-tickets, specified in docs/engeneering/agent-workflow.md ("Ticket-Vertrag").

Ticket body::

    ## Agent

    - type: impl            # impl | journey | fix
    - reqs: REQ-FOO-001-S1, REQ-FOO-001-S2
    - e2e-reqs: REQ-FOO-002-S1   # impl only: implemented here, proven by the epic's journey

Epic body::

    ## Agent

    - epic: epic/<slug>
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

TICKET_TYPES = ("impl", "journey", "fix")
_SECTION = re.compile(r"^##\s+Agent\s*$(.*?)(?=^##\s|\Z)", re.MULTILINE | re.DOTALL)
_FIELD = re.compile(r"^\s*[-*]\s*([a-z0-9-]+)\s*:\s*(.+?)\s*$", re.MULTILINE)
_REQ = re.compile(r"REQ-[A-Z0-9-]+")
_EPIC = re.compile(r"^epic/[a-z0-9][a-z0-9-]*$")


class ContractError(ValueError):
    pass


@dataclass(frozen=True)
class TicketContract:
    type: str
    reqs: tuple[str, ...]
    # Scenarios an impl ticket implements without proving them: the epic's journey ticket
    # proves them end to end (ADR-0045).
    e2e_reqs: tuple[str, ...] = ()

    @property
    def scenarios(self) -> tuple[str, ...]:
        """Every scenario the ticket is answerable for, proven here or by the journey."""
        return self.reqs + self.e2e_reqs


def _fields(body: str) -> dict[str, str]:
    match = _SECTION.search(body or "")
    if match is None:
        raise ContractError("Abschnitt '## Agent' fehlt")
    fields: dict[str, str] = {}
    for key, value in _FIELD.findall(match.group(1)):
        fields[key.lower()] = value.split("#", 1)[0].strip()
    return fields


def parse_ticket(body: str) -> TicketContract:
    fields = _fields(body)
    ticket_type = fields.get("type", "")
    if ticket_type not in TICKET_TYPES:
        raise ContractError(f"type muss eines von {', '.join(TICKET_TYPES)} sein, ist '{ticket_type}'")
    reqs = tuple(_REQ.findall(fields.get("reqs", "")))
    e2e_reqs = tuple(_REQ.findall(fields.get("e2e-reqs", "")))
    if e2e_reqs and ticket_type != "impl":
        raise ContractError(f"e2e-reqs gibt es nur bei type 'impl', nicht bei '{ticket_type}'")
    if overlap := set(reqs) & set(e2e_reqs):
        raise ContractError(f"{', '.join(sorted(overlap))} steht unter reqs und e2e-reqs; ein Szenario hat genau einen Beleg")
    if ticket_type in ("impl", "journey") and not reqs + e2e_reqs:
        raise ContractError(f"type '{ticket_type}' braucht mindestens eine REQ-ID unter reqs")
    return TicketContract(type=ticket_type, reqs=reqs, e2e_reqs=e2e_reqs)


def parse_epic_branch(body: str) -> str:
    branch = _fields(body).get("epic", "")
    if not _EPIC.match(branch):
        raise ContractError(f"epic muss die Form epic/<slug> haben, ist '{branch}'")
    return branch


def slugify(title: str, max_len: int = 40) -> str:
    ascii_title = (
        unicodedata.normalize("NFKD", title.replace("ß", "ss")).encode("ascii", "ignore").decode()
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "ticket"


def task_branch(number: int, title: str, ticket_type: str, epic_branch: str | None) -> str:
    # `task/` marks a branch into an epic: CI skips the specs-coverage check there, since the
    # epic's scenarios are only all covered once its last ticket is in. A standalone ticket
    # against develop keeps `fix/` or `feature/`.
    if epic_branch:
        prefix = "task"
    else:
        prefix = "fix" if ticket_type == "fix" else "feature"
    return f"{prefix}/{number}-{slugify(title)}"


_TASK_BRANCH = re.compile(r"^(?:task|feature|fix)/(\d+)-")


def issue_number_of_branch(branch: str) -> int | None:
    match = _TASK_BRANCH.match(branch)
    return int(match.group(1)) if match else None
