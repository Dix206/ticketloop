"""The ticket contract: what an issue must contain for the supervisor to pick it up.

Written by the project's ticket skill; which format applies is the project's `contract`
strategy (project.yaml).

**The issue type says what a ticket is** (ADR-0015). GitHub's issue type, set per organization,
decides the ticket type; the body never names it. ISSUE_TYPES maps them:

    Epic          the container of tasks, never a ticket itself (`- branch: epic/<slug>`)
    Task          a sub-issue of an epic: `impl`, or `journey` with the label `journey`
    Feature       a small feature on its own, no epic: `impl` into the integration branch
    Bug           `fix`
    Refactor      `refactor`
    Maintenance   `security` (the core's maintenance type: upgrades and findings)

A Task needs an epic as its parent, a Feature and an Epic must not have one.

`## Agent` holds the data a type needs, and nothing else; a ticket without such data may leave it out.

`req-ids`: the ticket names scenarios of the project's spec by ID::

    ## Agent

    - reqs: REQ-FOO-001-S1, REQ-FOO-001-S2
    - e2e-reqs: REQ-FOO-002-S1   # impl only: implemented here, proven by the epic's journey
    - base: main            # optional, only a branch from `branches.hotfix_bases`
    - branch: feature/42-dark-mode   # optional, Feature only: the prepared branch the run continues on

    A `fix`, `security` or `refactor` ticket needs no REQ-IDs: maintenance work implements no requirement.
    Its `## Acceptance criteria` (at least one `- [ ]`) are the contract the reviewer judges against.
    A `fix` ticket may describe its defect instead (see the defect report below).
    An `impl` ticket without REQ-IDs is technical work the spec does not describe (an import
    endpoint, a seed); its `## Acceptance criteria` are then the contract, as in the
    `acceptance-criteria` format. A `journey` ticket always needs REQ-IDs.

    Epic body: `## Agent` with `- branch: epic/<slug>`, and `## Journeys` (the journey list).

`acceptance-criteria`: the ticket lists what must hold::

    ## Acceptance criteria

    - [ ] <criterion>
    - [ ] (live) <criterion only meaningfully provable in the running app>

    ## Agent                 # only when a field is needed

    - base: main            # optional, only a branch from `branches.hotfix_bases`
    - branch: feature/42-dark-mode   # optional, Feature only

    Epic body: the PRD, `## Live verification` (the flows to drive at the epic's end), and
    `## Agent` with `- branch: epic/<slug>`.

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
# A prepared branch of a Feature: the ticket's own number, then a slug.
_FEATURE_BRANCH = re.compile(r"^feature/(\d+)-[a-z0-9][a-z0-9-]*$")

# GitHub's issue types (per organization) and the ticket type each one is; `Epic` is no ticket.
EPIC = "Epic"
TASK = "Task"
FEATURE = "Feature"
BUG = "Bug"
REFACTOR = "Refactor"
MAINTENANCE = "Maintenance"
ISSUE_TYPES = {TASK: "impl", FEATURE: "impl", BUG: "fix", REFACTOR: "refactor", MAINTENANCE: "security"}
# Every issue type the loop needs in the repository's organization, with what it is for (bootstrap checks them).
REQUIRED_ISSUE_TYPES = {
    EPIC: "A large feature: the container of its tasks, never implemented itself",
    TASK: "A sub-issue of an epic",
    FEATURE: "A small feature in one ticket, its spec change prepared on its branch",
    BUG: "A defect, reported by a person or from Sentry",
    REFACTOR: "A restructuring that keeps the behaviour",
    MAINTENANCE: "An upgrade, maintenance work or a security finding",
}
# A Task with this label is the epic's journey ticket.
JOURNEY_LABEL = "journey"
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
    # A Feature's prepared branch (its spec change is on it); empty: the branch is derived from the title.
    branch: str = ""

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


def ticket_type(issue_type: str, labels: frozenset[str] | set[str] = frozenset()) -> str:
    """The ticket type an issue type stands for (ISSUE_TYPES); a Task with the label `journey` is the journey ticket."""
    if issue_type == EPIC:
        raise ContractError("an Epic is no ticket: its tasks are pulled, it finishes once they are closed")
    if issue_type not in ISSUE_TYPES:
        allowed = ", ".join(ISSUE_TYPES)
        if not issue_type:
            raise ContractError(f"the issue has no type; set one of {allowed}")
        raise ContractError(f"issue type must be one of {allowed}, is '{issue_type}'")
    if JOURNEY_LABEL in labels:
        if issue_type != TASK:
            raise ContractError(f"the label `{JOURNEY_LABEL}` marks the journey Task of an epic, not a {issue_type}")
        return "journey"
    return ISSUE_TYPES[issue_type]


def check_parent(issue_type: str, parent_type: str | None) -> None:
    """A Task belongs to an Epic, a Feature and an Epic stand alone; a Bug, Refactor or Maintenance ticket may do either.

    `parent_type` is the parent's issue type, None when the issue has no parent.
    """
    if parent_type is not None and parent_type != EPIC:
        raise ContractError(f"the parent of a ticket is an {EPIC}, here it is a '{parent_type or 'issue without type'}'")
    if issue_type == TASK and parent_type is None:
        raise ContractError(f"a {TASK} is a sub-issue of an {EPIC}; make it one, or use the type {FEATURE} for a ticket on its own")
    if issue_type in (FEATURE, EPIC) and parent_type is not None:
        raise ContractError(f"a {issue_type} has no parent; a ticket of an {EPIC} is a {TASK}")


def parse_ticket(
    body: str,
    contract: str = REQ_IDS,
    ticket_types: tuple[str, ...] = TICKET_TYPES,
    hotfix_bases: tuple[str, ...] = (),
    *,
    issue_type: str,
    labels: frozenset[str] | set[str] = frozenset(),
    number: int | None = None,
) -> TicketContract:
    fields = _fields(body)
    if "type" in fields or "epic" in fields:
        old = "type" if "type" in fields else "epic"
        raise ContractError(f"`- {old}:` is gone: the issue type says what the ticket is; remove the line")
    kind = ticket_type(issue_type, labels)
    if kind not in ticket_types:
        raise ContractError(f"a {issue_type} ({kind}) is not one of this project's ticket types ({', '.join(ticket_types)})")
    base = fields.get("base", "")
    if base:
        if not _BRANCH.match(base):
            raise ContractError(f"base must be a branch name, is '{base}'")
        if base not in hotfix_bases:
            allowed = ", ".join(hotfix_bases) or "none"
            raise ContractError(f"base '{base}' is not one of the project's hotfix bases ({allowed})")
    branch = fields.get("branch", "")
    if branch:
        if issue_type != FEATURE:
            raise ContractError(f"only a {FEATURE} names its branch, not a {issue_type}")
        match = _FEATURE_BRANCH.match(branch)
        if not match or (number is not None and int(match.group(1)) != number):
            raise ContractError(f"branch must have the form feature/{number or '<number>'}-<slug>, is '{branch}'")
        if base:
            raise ContractError("a Feature with a prepared branch goes into the integration branch, it names no base")
    return _parse_fields(body, fields, contract, kind, base, branch)


def _parse_fields(body: str, fields: dict[str, str], contract: str, kind: str, base: str, branch: str) -> TicketContract:
    if contract == ACCEPTANCE_CRITERIA:
        criteria = _criteria(body, kind)
        if not criteria:
            if kind == "fix":
                raise ContractError(_missing_criteria(kind))
            raise ContractError("section '## Acceptance criteria' with at least one `- [ ]` criterion is missing")
        return TicketContract(type=kind, criteria=criteria, base=base, branch=branch)
    reqs = tuple(_REQ.findall(fields.get("reqs", "")))
    e2e_reqs = tuple(_REQ.findall(fields.get("e2e-reqs", "")))
    if e2e_reqs and kind != "impl":
        raise ContractError(f"e2e-reqs only exist for type 'impl', not for '{kind}'")
    if overlap := set(reqs) & set(e2e_reqs):
        raise ContractError(f"{', '.join(sorted(overlap))} is under reqs and e2e-reqs; a scenario has exactly one proof")
    if kind == "journey" and not reqs:
        raise ContractError("a journey Task needs at least one REQ-ID under reqs")
    if kind == "impl" and not reqs + e2e_reqs:
        criteria = tuple(_CHECKBOX.findall(section(body, "Acceptance criteria")))
        if not criteria:
            raise ContractError(
                "a Task or Feature needs at least one REQ-ID under reqs, or a section '## Acceptance criteria' "
                "with at least one `- [ ]` criterion"
            )
        return TicketContract(type=kind, criteria=criteria, base=base, branch=branch)
    if kind in CRITERIA_TYPES:
        criteria = _criteria(body, kind)
        if not criteria:
            raise ContractError(_missing_criteria(kind))
        return TicketContract(type=kind, criteria=criteria, base=base, branch=branch)
    return TicketContract(type=kind, reqs=reqs, e2e_reqs=e2e_reqs, base=base, branch=branch)


def parse_epic_branch(body: str) -> str:
    branch = _fields(body).get("branch", "")
    if not _EPIC.match(branch):
        raise ContractError(f"an Epic names its branch in `## Agent` as `- branch: epic/<slug>`, is '{branch}'")
    return branch


def epic_plan(body: str, contract: str) -> str:
    """What the live verification drives at the epic's end: the journey list or the flows."""
    return section(body, "Journeys" if contract == REQ_IDS else "Live verification")


def slugify(title: str, max_len: int = 40) -> str:
    ascii_title = unicodedata.normalize("NFKD", title.replace("ß", "ss")).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "ticket"


def task_branch(number: int, title: str, ticket_type: str, epic_branch: str | None, prepared: str = "") -> str:
    # `task/` marks a branch into an epic; a standalone ticket against the integration branch
    # keeps `fix/` or `feature/`, as Gitflow names them. A Feature's prepared branch is its own.
    if prepared and not epic_branch:
        return prepared
    if epic_branch:
        prefix = "task"
    else:
        prefix = "fix" if ticket_type in ("fix", "security") else "feature"
    return f"{prefix}/{number}-{slugify(title)}"


_TASK_BRANCH = re.compile(r"^(?:task|feature|fix)/(\d+)-")


def issue_number_of_branch(branch: str) -> int | None:
    match = _TASK_BRANCH.match(branch)
    return int(match.group(1)) if match else None
