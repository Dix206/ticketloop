"""How the prompts name what a ticket delivers, per ticket contract (project.yaml `contract`).

`req-ids`: tickets name scenarios of the project's spec by ID; an epic may end in a journey
ticket that proves scenarios end to end. `acceptance-criteria`: tickets list criteria; a
`(live)` one is proven by the live verification at the epic's end.

Only the names of what the supervisor hands over and reads back are the core's. How a ticket is
implemented and judged, and where its scenarios are written down, is the project's: its
`implement` and `review` skills (ADR-0012).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Texts:
    # Live verification and PR description: the deliverables the supervisor lists, and the key of a
    # verdict step that names the deliverable it proves (ticketloop/flows.py reads it back).
    deliverables_intro: str
    plan_intro: str
    unit: str
    step_key: str
    step_example: str
    deliverables_note: str


REQ_IDS = Texts(
    deliverables_intro="Scenarios to prove (by ID; the skill says where they are written down):",
    plan_intro="Journeys from the {subject} issue:",
    unit="scenario",
    step_key="req",
    step_example="REQ-…-S1",
    deliverables_note=" (scenario IDs)",
)

ACCEPTANCE_CRITERIA = Texts(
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
