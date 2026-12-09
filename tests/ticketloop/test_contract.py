from __future__ import annotations

import unittest

from ticketloop import contract, marker
from ticketloop.github import _decode_pages

TICKET = """## What to build

Teachers see the new dashboard.

## Agent

- type: impl
- reqs: REQ-DASH-001-S1, REQ-DASH-001-S2

## Acceptance criteria

- [ ] works
"""


class TicketContract(unittest.TestCase):
    def test_parses_type_and_reqs(self):
        parsed = contract.parse_ticket(TICKET)
        self.assertEqual(parsed.type, "impl")
        self.assertEqual(parsed.reqs, ("REQ-DASH-001-S1", "REQ-DASH-001-S2"))

    def test_missing_section_is_rejected(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## What to build\n\nstuff")

    def test_impl_without_reqs_or_criteria_is_rejected(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: impl\n")

    def test_impl_without_reqs_falls_back_to_acceptance_criteria(self):
        parsed = contract.parse_ticket(
            "## Acceptance criteria\n\n- [ ] Import is all or nothing\n- [ ] A repeated batch creates nothing\n\n## Agent\n\n- type: impl\n"
        )
        self.assertEqual(parsed.type, "impl")
        self.assertEqual(parsed.scenarios, ())
        self.assertEqual(parsed.criteria, ("Import is all or nothing", "A repeated batch creates nothing"))
        self.assertEqual(parsed.deliverables, parsed.criteria)

    def test_impl_with_reqs_ignores_acceptance_criteria(self):
        parsed = contract.parse_ticket("## Acceptance criteria\n\n- [ ] Something\n\n## Agent\n\n- type: impl\n- reqs: REQ-A-001-S1\n")
        self.assertEqual((parsed.reqs, parsed.criteria), (("REQ-A-001-S1",), ()))

    def test_journey_needs_reqs(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: journey\n")
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Acceptance criteria\n\n- [ ] Something\n\n## Agent\n\n- type: journey\n")
        self.assertEqual(contract.parse_ticket("## Agent\n\n- type: journey\n- reqs: REQ-A-001-S1\n").reqs, ("REQ-A-001-S1",))

    def test_old_journey_types_are_rejected(self):
        for old in ("journey-write", "journey-finalize"):
            with self.subTest(type=old), self.assertRaises(contract.ContractError):
                contract.parse_ticket(f"## Agent\n\n- type: {old}\n- reqs: REQ-A-001-S1\n")

    def test_impl_parses_e2e_reqs_apart(self):
        parsed = contract.parse_ticket("## Agent\n\n- type: impl\n- reqs: REQ-A-001-S1\n- e2e-reqs: REQ-A-002-S1\n")
        self.assertEqual((parsed.reqs, parsed.e2e_reqs), (("REQ-A-001-S1",), ("REQ-A-002-S1",)))
        self.assertEqual(parsed.scenarios, ("REQ-A-001-S1", "REQ-A-002-S1"))

    def test_impl_with_only_e2e_reqs_is_valid(self):
        parsed = contract.parse_ticket("## Agent\n\n- type: impl\n- e2e-reqs: REQ-A-002-S1\n")
        self.assertEqual(parsed.scenarios, ("REQ-A-002-S1",))

    def test_a_refactor_ticket_needs_no_req_ids_and_is_spec_free(self):
        self.assertEqual(contract.parse_ticket("## Acceptance criteria\n\n- [ ] holds\n\n## Agent\n\n- type: refactor\n").type, "refactor")
        self.assertIn("refactor", contract.SPEC_FREE_TYPES)
        self.assertEqual(contract.task_branch(12, "Button widths", "refactor", None), "feature/12-button-widths")

    def test_a_hotfix_base_is_read_from_the_agent_section(self):
        parsed = contract.parse_ticket(
            "## Acceptance criteria\n\n- [ ] holds\n\n## Agent\n\n- type: security\n- base: main\n", hotfix_bases=("main",)
        )
        self.assertEqual(parsed.base, "main")
        self.assertEqual(contract.parse_ticket("## Acceptance criteria\n\n- [ ] holds\n\n## Agent\n\n- type: security\n").base, "")

    def test_a_base_the_project_does_not_list_is_rejected_with_the_reason(self):
        with self.assertRaises(contract.ContractError) as raised:
            contract.parse_ticket("## Agent\n\n- type: security\n- base: main\n")
        self.assertIn("is not one of the project's hotfix bases (none)", str(raised.exception))
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: security\n- base: release/1.x\n", hotfix_bases=("main",))

    def test_a_base_that_is_no_branch_name_is_rejected(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: security\n- base: main ..evil\n", hotfix_bases=("main",))

    def test_acceptance_criteria_tickets_read_a_base_too(self):
        parsed = contract.parse_ticket(
            "## Acceptance criteria\n\n- [ ] holds\n\n## Agent\n\n- type: fix\n- base: main\n",
            contract.ACCEPTANCE_CRITERIA,
            ("impl", "fix"),
            ("main",),
        )
        self.assertEqual((parsed.type, parsed.base), ("fix", "main"))

    def test_a_scenario_has_one_proof(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: impl\n- reqs: REQ-A-001-S1\n- e2e-reqs: REQ-A-001-S1\n")

    def test_e2e_reqs_only_on_impl(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: journey\n- reqs: REQ-A-001-S1\n- e2e-reqs: REQ-A-002-S1\n")

    def test_security_needs_no_reqs(self):
        parsed = contract.parse_ticket("## Acceptance criteria\n\n- [ ] holds\n\n## Agent\n\n- type: security\n")
        self.assertEqual((parsed.type, parsed.reqs, parsed.e2e_reqs, parsed.criteria), ("security", (), (), ("holds",)))

    def test_fix_security_and_refactor_need_acceptance_criteria(self):
        for ticket_type in ("fix", "security", "refactor"):
            with self.subTest(type=ticket_type), self.assertRaises(contract.ContractError) as raised:
                contract.parse_ticket(f"## Agent\n\n- type: {ticket_type}\n")
            self.assertIn("Acceptance criteria", str(raised.exception))

    def test_a_fix_ticket_may_describe_its_defect_instead_of_criteria(self):
        body = "## Observed\n\nThe list is empty.\n\n## Expected\n\nThe list shows the classes.\n\n## Agent\n\n- type: fix\n"
        for contract_ in (contract.REQ_IDS, contract.ACCEPTANCE_CRITERIA):
            with self.subTest(contract=contract_):
                parsed = contract.parse_ticket(body, contract_)
                self.assertEqual((parsed.type, parsed.criteria), ("fix", contract.DEFECT_CRITERIA))
                self.assertEqual(parsed.deliverables, contract.DEFECT_CRITERIA)

    def test_a_fix_tickets_own_criteria_come_before_its_defect(self):
        body = "## Observed\n\nx\n\n## Expected\n\ny\n\n## Acceptance criteria\n\n- [ ] z holds\n\n## Agent\n\n- type: fix\n"
        self.assertEqual(contract.parse_ticket(body).criteria, ("z holds",))

    def test_a_defect_needs_both_what_happens_and_what_should(self):
        with self.assertRaises(contract.ContractError) as raised:
            contract.parse_ticket("## Observed\n\nThe list is empty.\n\n## Agent\n\n- type: fix\n")
        self.assertIn("## Expected", str(raised.exception))

    def test_only_a_fix_ticket_may_describe_a_defect(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Observed\n\nx\n\n## Expected\n\ny\n\n## Agent\n\n- type: security\n")

    def test_security_takes_no_e2e_reqs(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: security\n- e2e-reqs: REQ-A-002-S1\n")

    def test_epic_branch(self):
        self.assertEqual(contract.parse_epic_branch("## Agent\n\n- epic: epic/live-checks\n"), "epic/live-checks")
        with self.assertRaises(contract.ContractError):
            contract.parse_epic_branch("## Agent\n\n- epic: feature/x\n")

    def test_task_branch_round_trips_issue_number(self):
        branch = contract.task_branch(871, "Schüler sehen Übungen", "impl", "epic/x")
        self.assertEqual(branch, "task/871-schuler-sehen-ubungen")
        self.assertEqual(contract.issue_number_of_branch(branch), 871)
        self.assertIsNone(contract.issue_number_of_branch("epic/x"))

    def test_task_branch_prefix_follows_the_base(self):
        self.assertEqual(contract.task_branch(5, "Bug", "fix", "epic/x"), "task/5-bug")
        self.assertEqual(contract.task_branch(5, "Bug", "fix", None), "fix/5-bug")
        self.assertEqual(contract.task_branch(6, "Neu", "impl", None), "feature/6-neu")
        self.assertEqual(contract.task_branch(7, "Bump undici", "security", None), "fix/7-bump-undici")
        self.assertEqual(contract.issue_number_of_branch("fix/5-bug"), 5)
        self.assertEqual(contract.issue_number_of_branch("feature/6-neu"), 6)


class AcceptanceCriteria(unittest.TestCase):
    BODY = "Context.\n\n## Acceptance criteria\n\n- [ ] A user sees X\n- [x] (live) Y happens in the app\n\n## Agent\n\n- type: impl\n"

    def parse(self, body: str):
        return contract.parse_ticket(body, contract.ACCEPTANCE_CRITERIA, ("impl", "fix", "security"))

    def test_criteria_are_read_from_their_checkboxes(self):
        parsed = self.parse(self.BODY)
        self.assertEqual(parsed.criteria, ("A user sees X", "(live) Y happens in the app"))
        self.assertEqual(parsed.deliverables, parsed.criteria)
        self.assertEqual(parsed.reqs, ())

    def test_security_needs_criteria_but_no_reqs(self):
        parsed = self.parse(self.BODY.replace("type: impl", "type: security"))
        self.assertEqual((parsed.type, parsed.reqs), ("security", ()))
        self.assertEqual(parsed.criteria, ("A user sees X", "(live) Y happens in the app"))

    def test_a_ticket_without_criteria_breaks_the_contract(self):
        with self.assertRaises(contract.ContractError):
            self.parse("## Agent\n\n- type: impl\n")

    def test_journey_is_no_type_of_this_contract(self):
        with self.assertRaises(contract.ContractError):
            self.parse(self.BODY.replace("type: impl", "type: journey"))

    def test_the_epic_plan_follows_the_contract(self):
        body = "PRD.\n\n## Journeys\n\nJ1\n\n## Live verification\n\nF1\n\n## Agent\n\n- epic: epic/x\n"
        self.assertEqual(contract.epic_plan(body, contract.REQ_IDS), "J1")
        self.assertEqual(contract.epic_plan(body, contract.ACCEPTANCE_CRITERIA), "F1")


class Marker(unittest.TestCase):
    def test_round_trip_inside_a_comment(self):
        state = {"review_rounds": 1, "live": {"abc": "pass"}}
        body = marker.render(state, marker.summarize(state))
        self.assertEqual(marker.parse(body), state)
        self.assertIsNone(marker.parse("plain comment"))


class Parsing(unittest.TestCase):
    def test_paginated_arrays_are_flattened(self):
        self.assertEqual(_decode_pages('[{"a":1}]\n[{"a":2}]'), [{"a": 1}, {"a": 2}])
        self.assertEqual(_decode_pages('{"x": 1}'), {"x": 1})


if __name__ == "__main__":
    unittest.main()
