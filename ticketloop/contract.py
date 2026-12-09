"""The ticket contract: what an issue must contain for the supervisor to pick it up.

Written by the project's ticket skill; which format applies is the project's `contract`
strategy (project.yaml). Both formats share the `## Agent` section with the ticket type.

`req-ids`: the ticket names scenarios of the project's spec by ID::

    ## Agent

    - type: impl            # impl | journey | fix | security | refactor
    - reqs: REQ-FOO-001-S1, REQ-FOO-001-S2
    - e2e-reqs: REQ-FOO-002-S1   # impl only: implemented here, proven by the epic's journey
    - base: main            # optional, only a branch from `branches.hotfix_bases`

    A `fix`, `security` or `refactor` ticket needs no REQ-IDs: maintenance work implements no requirement.
    Its `## Acceptance criteria` (at least one `- [ ]`) are the contract the reviewer judges against.
    A `fix` ticket may describe its defect instead (see the defect report below).
    An `impl` ticket without REQ-IDs is technical work the spec does not describe (an import
    endpoint, a seed); its `## Acceptance criteria` are then the contract, as in the
    `acceptance-criteria` format. A `journey` ticket always needs REQ-IDs.

    Epic body: `## Agent` with `- epic: epic/<slug>`, and `## Journeys` (the journey list).

`acceptance-criteria`: the ticket lists what must hold::

    ## Acceptance criteria

    - [ ] <criterion>
    - [ ] (live) <criterion only meaningfully provable in the running app>

    ## Agent

    - type: impl            # impl | fix | security | refactor
    - base: main            # optional, only a branch from `branches.hotfix_bases`

    Epic body: the PRD, `## Live verification` (the flows to drive at the epic's end), and
    `## Agent` with `- epic: epic/<slug>`.

Defect report, in both formats: a `fix` ticket without acceptance criteria describes its defect::

    ## Observed

    <what happens>

    ## Expected

    <what should happen>

    ## Steps to reproduce        # optional

    Its contract is then the defect itself (DEFECT_CRITERIA): the implementer reproduces it, proves
    the fix with a test that was red before, and names the criteria it derived in its diagnosis.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

REQ_IDS = "req-ids"
ACCEPTANCE_CRITERIA = "acceptance-criteria"
TICKET_TYPES = ("impl", "journey", "fix", "security", "refactor")
# Types that are maintenance work rather than spec work: no specs coverage in the gate.
SPEC_FREE_TYPES = ("security", "refactor")
# Types without scenarios: their acceptance criteria are the contract, so they must have some.
CRITERIA_TYPES = ("fix", "security", "refactor")
# The contract of a `fix` ticket that describes its defect (`## Observed`, `## Expected`) instead of listing criteria.
DEFECT_CRITERIA = (
    "The behaviour described under `## Observed` no longer occurs.",
    "The behaviour described under `## Expected` holds.",
)
_FIELD = re.compile(r"^\s*[-*]\s*([a-z0-9-]+)\s*:\s*(.+?)\s*$", re.MULTILINE)
_REQ = re.compile(r"REQ-[A-Z0-9-]+")
_CHECKBOX = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*(.+?)\s*$", re.MULTILINE)
_EPIC = re.compile(r"^epic/[a-z0-9][a-z0-9-]*$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class ContractError(ValueError):
    pass


@dataclass(frozen=True)
class TicketContract:
    type: str
    reqs: tuple[str, ...] = ()
    # Scenarios an impl ticket implements without proving them: the epic's journey ticket
    # proves them end to end.
    e2e_reqs: tuple[str, ...] = ()
    # The acceptance criteria, as written; a `(live)` one is proven by the live verification.
    criteria: tuple[str, ...] = ()
    # The branch the ticket's PR goes into instead of the integration branch (an urgent fix
    # against a `branches.hotfix_bases` branch); empty: the usual base.
    base: str = ""

    @property
    def scenarios(self) -> tuple[str, ...]:
        """Every scenario the ticket is answerable for, proven here or by the journey."""
        return self.reqs + self.e2e_reqs

    @property
    def deliverables(self) -> tuple[str, ...]:
        """What the ticket must deliver, whatever the format: its scenarios or its criteria."""
        return self.scenarios or self.criteria


def section(body: str, heading: str) -> str:
    """The text under `## <heading>` up to the next `## `, stripped; "" when there is none."""
    match = re.search(rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)", body or "", re.MULTILINE | re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else ""


def _fields(body: str) -> dict[str, str]:
    if not re.search(r"^##\s+Agent\s*$", body or "", re.MULTILINE | re.IGNORECASE):
        raise ContractError("section '## Agent' is missing")
    fields: dict[str, str] = {}
    for key, value in _FIELD.findall(section(body, "Agent")):
        fields[key.lower()] = value.split("#", 1)[0].strip()
    return fields


def _criteria(body: str, ticket_type: str) -> tuple[str, ...]:
    """The ticket's acceptance criteria; a `fix` ticket without any that describes its defect gets DEFECT_CRITERIA."""
    criteria = tuple(_CHECKBOX.findall(section(body, "Acceptance criteria")))
    if criteria or ticket_type != "fix":
        return criteria
    return DEFECT_CRITERIA if section(body, "Observed") and section(body, "Expected") else ()


def _missing_criteria(ticket_type: str) -> str:
    if ticket_type == "fix":
        return (
            "type 'fix' needs a section '## Acceptance criteria' with at least one `- [ ]` criterion, "
            "or the sections '## Observed' and '## Expected' that describe the defect"
        )
    return f"type '{ticket_type}' needs a section '## Acceptance criteria' with at least one `- [ ]` criterion"


def parse_ticket(
    body: str, contract: str = REQ_IDS, ticket_types: tuple[str, ...] = TICKET_TYPES, hotfix_bases: tuple[str, ...] = ()
) -> TicketContract:
    fields = _fields(body)
    ticket_type = fields.get("type", "")
    if ticket_type not in ticket_types:
        raise ContractError(f"type must be one of {', '.join(ticket_types)}, is '{ticket_type}'")
    base = fields.get("base", "")
    if base:
        if not _BRANCH.match(base):
            raise ContractError(f"base must be a branch name, is '{base}'")
        if base not in hotfix_bases:
            allowed = ", ".join(hotfix_bases) or "none"
            raise ContractError(f"base '{base}' is not one of the project's hotfix bases ({allowed})")
    if contract == ACCEPTANCE_CRITERIA:
        criteria = _criteria(body, ticket_type)
        if not criteria:
            if ticket_type == "fix":
                raise ContractError(_missing_criteria(ticket_type))
            raise ContractError("section '## Acceptance criteria' with at least one `- [ ]` criterion is missing")
        return TicketContract(type=ticket_type, criteria=criteria, base=base)
    reqs = tuple(_REQ.findall(fields.get("reqs", "")))
    e2e_reqs = tuple(_REQ.findall(fields.get("e2e-reqs", "")))
    if e2e_reqs and ticket_type != "impl":
        raise ContractError(f"e2e-reqs only exist for type 'impl', not for '{ticket_type}'")
    if overlap := set(reqs) & set(e2e_reqs):
        raise ContractError(f"{', '.join(sorted(overlap))} is under reqs and e2e-reqs; a scenario has exactly one proof")
    if ticket_type == "journey" and not reqs:
        raise ContractError("type 'journey' needs at least one REQ-ID under reqs")
    if ticket_type == "impl" and not reqs + e2e_reqs:
        criteria = tuple(_CHECKBOX.findall(section(body, "Acceptance criteria")))
        if not criteria:
            raise ContractError(
                "type 'impl' needs at least one REQ-ID under reqs, or a section '## Acceptance criteria' "
                "with at least one `- [ ]` criterion"
            )
        return TicketContract(type=ticket_type, criteria=criteria, base=base)
    if ticket_type in CRITERIA_TYPES:
        criteria = _criteria(body, ticket_type)
        if not criteria:
            raise ContractError(_missing_criteria(ticket_type))
        return TicketContract(type=ticket_type, criteria=criteria, base=base)
    return TicketContract(type=ticket_type, reqs=reqs, e2e_reqs=e2e_reqs, base=base)


def parse_epic_branch(body: str) -> str:
    branch = _fields(body).get("epic", "")
    if not _EPIC.match(branch):
        raise ContractError(f"epic must have the form epic/<slug>, is '{branch}'")
    return branch


def epic_plan(body: str, contract: str) -> str:
    """What the live verification drives at the epic's end: the journey list or the flows."""
    return section(body, "Journeys" if contract == REQ_IDS else "Live verification")


def slugify(title: str, max_len: int = 40) -> str:
    ascii_title = unicodedata.normalize("NFKD", title.replace("ß", "ss")).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "ticket"


def task_branch(number: int, title: str, ticket_type: str, epic_branch: str | None) -> str:
    # `task/` marks a branch into an epic; a standalone ticket against the integration branch
    # keeps `fix/` or `feature/`, as Gitflow names them.
    if epic_branch:
        prefix = "task"
    else:
        prefix = "fix" if ticket_type in ("fix", "security") else "feature"
    return f"{prefix}/{number}-{slugify(title)}"


_TASK_BRANCH = re.compile(r"^(?:task|feature|fix)/(\d+)-")


def issue_number_of_branch(branch: str) -> int | None:
    match = _TASK_BRANCH.match(branch)
    return int(match.group(1)) if match else None
