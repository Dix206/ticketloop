"""The prompt texts that depend on the project's ticket contract (project.yaml `contract`).

`req-ids`: tickets name scenarios of the project's spec by ID; an epic may end in a journey
ticket that proves scenarios end to end. `acceptance-criteria`: tickets list criteria; a
`(live)` one is proven by the live verification at the epic's end.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Texts:
    read_step: str
    review_read_step: str
    judged_by: str
    finding_example: str
    # Appended to the "do not weaken tests…" rule of the fixer and the CI fix.
    contract_rule: str
    type_instructions: dict[str, str] = field(default_factory=dict)
    review_criteria: dict[str, str] = field(default_factory=dict)
    # Live verification and PR description.
    deliverables_intro: str = ""
    plan_intro: str = ""
    unit: str = ""
    step_key: str = ""
    step_example: str = ""
    deliverables_note: str = ""


REQ_IDS = Texts(
    read_step="Read every REQ-ID above in `specs/**/spec.md` (Requirement + Scenarios). They are the source of truth; the issue body is context.",
    review_read_step="Read every REQ-ID above in `specs/**/spec.md`.",
    judged_by="the REQ-IDs",
    finding_example="REQ-…-S2 is not asserted: the test only checks …",
    contract_rule=", do not remove `// Covers:` annotations",
    type_instructions={
        "impl": (
            "Implement exactly these scenarios, test each one at the level `AGENTS.md` and the app guide prescribe, "
            "and put a `// Covers: REQ-…` line on the test that proves it. Scenarios listed as proven by the epic's "
            "journey are implemented here too, but need no test of their own."
        ),
        "journey": (
            "Use the `journey` skill: write the epic's journeys exactly as the journey list says and implement the "
            "page objects and seed helpers they call, until they pass. No production code."
        ),
        "fix": "Reproduce the defect with a failing test first, then fix it. Cover the affected scenarios.",
    },
    # Every scenario has exactly one proof: a unit or integration test in its impl ticket, or
    # the epic's journey (an impl ticket's `e2e-reqs`). The journey ticket is the epic's last
    # and the only one that runs the end-to-end tests.
    review_criteria={
        "impl": (
            "This ticket implements the REQ-IDs. For each scenario: is it implemented, and is there a unit or "
            "integration test that asserts the scenario's GIVEN/WHEN/THEN (not the implementation shape), with a "
            "`// Covers:` annotation on it? Scenarios named as proven by the epic's journey are judged only on being "
            "implemented: the journey ticket proves them after the last implementation ticket, so a missing test for "
            "them is not a finding. End-to-end journeys do not run in this ticket and are no proof here."
        ),
        "journey": (
            "This ticket writes the epic's end-to-end journeys and implements the page objects and seed helpers they "
            "call; every implementation ticket is merged and the journeys ran green in the gate. The REQ-IDs are the "
            "scenarios the journeys prove end to end. Every other scenario of the epic is proven by a unit or "
            "integration test in its own ticket and is never a finding here, however detailed its THEN lines are. "
            "Judge against the epic's journey list (below the issue text) and `specs/**`, not against the app. "
            "Findings: (1) a journey of the list missing, or its steps not following the list; (2) a step or "
            "assertion that neither the list nor a REQ-ID asks for, in particular layout, styling, sizes or positions; "
            "(3) a THEN line of a REQ-ID not asserted, or asserted against something else. A THEN line about "
            "appearance (order, placement such as 'below' or 'directly above', style, button or link) counts as "
            "asserted once the journey finds the named element by its visible text and sees it; never demand its "
            "role, position or style, a component test owns those; (4) a page-object or seed "
            "method that does not do what its name says: it skips the UI, asserts nothing, returns a constant, or "
            "checks more or less than its name promises; (5) a `TODO [journey]` stub left, or production code changed "
            "outside the end-to-end app. Do not demand unit tests for page objects."
        ),
        "fix": (
            "This ticket fixes a defect. Is there a test that reproduces the defect and now passes, and are the named "
            "scenarios still asserted (`// Covers:`)?"
        ),
    },
    deliverables_intro="Scenarios to prove (read each in `specs/**/spec.md`):",
    plan_intro="Journeys from the {subject} issue:",
    unit="scenario",
    step_key="req",
    step_example="REQ-…-S1",
    deliverables_note=" (scenario IDs; read each in `specs/**/spec.md`)",
)

ACCEPTANCE_CRITERIA = Texts(
    read_step=(
        "Read the acceptance criteria in the issue body. They are the contract this ticket is judged by; the rest of "
        "the issue and the epic's PRD are context."
    ),
    review_read_step="Read the acceptance criteria in the issue body.",
    judged_by="the acceptance criteria",
    finding_example="Criterion 2 is not asserted: the test only checks …",
    contract_rule="",
    type_instructions={
        "impl": (
            "Implement every acceptance criterion of the ticket. Prove each one with a unit or integration test that "
            "asserts the behaviour the criterion describes, at the level `AGENTS.md` and the app guide prescribe. A "
            "criterion marked `(live)` is only meaningfully provable in the running app: implement it, a test of its "
            "own is not required (the live verification at the end of the epic drives it)."
        ),
        "fix": (
            "Reproduce the defect with a failing test first, then fix it. Every acceptance criterion of the ticket "
            "holds afterwards and is asserted by a test."
        ),
    },
    review_criteria={
        "impl": (
            "This ticket implements its acceptance criteria. For each criterion: is it implemented, and is there a "
            "unit or integration test that asserts the behaviour the criterion describes (not the implementation "
            "shape)? A criterion marked `(live)` is judged only on being implemented: the live verification at the "
            "end of the epic drives it in the running app, so a missing test for it is not a finding."
        ),
        "fix": (
            "This ticket fixes a defect. Is there a test that reproduces the defect and now passes, and is every "
            "acceptance criterion implemented and asserted by a test (`(live)` criteria: implemented)?"
        ),
    },
    deliverables_intro="Acceptance criteria of the work, for what each flow has to show:",
    plan_intro="Flows to prove (the `## Live verification` section of {subject}):",
    unit="flow",
    step_key="criterion",
    step_example="the flow or acceptance criterion this step proves",
    deliverables_note=" (the acceptance criteria of the issue, and for an epic of its tickets)",
)

_BY_NAME = {"req-ids": REQ_IDS, "acceptance-criteria": ACCEPTANCE_CRITERIA}


def texts(contract: str) -> Texts:
    return _BY_NAME.get(contract, ACCEPTANCE_CRITERIA)


def type_instruction(contract: str, ticket_type: str) -> str:
    table = texts(contract).type_instructions
    return table.get(ticket_type, table["impl"])


def review_criteria(contract: str, ticket_type: str) -> str:
    table = texts(contract).review_criteria
    return table.get(ticket_type, table["impl"])
