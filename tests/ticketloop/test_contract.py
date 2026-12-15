from __future__ import annotations

import unittest

from ticketloop import contract, marker
from ticketloop.github import _decode_pages

TICKET = """## What to build

Teachers see the new dashboard.

## Agent

- reqs: REQ-DASH-001-S1, REQ-DASH-001-S2

## Acceptance criteria

- [ ] works
"""


# The issue type and labels each ticket type comes from (contract.ISSUE_TYPES).
KINDS = {
    "impl": ("Task", frozenset()),
    "journey": ("Task", frozenset({"journey"})),
    "fix": ("Bug", frozenset()),
    "security": ("Maintenance", frozenset()),
    "refactor": ("Refactor", frozenset()),
}


def parse(kind: str, body: str, *args, **kwargs):
    issue_type, labels = KINDS[kind]
    return contract.parse_ticket(body, *args, issue_type=issue_type, labels=labels, **kwargs)


class TicketContract(unittest.TestCase):
    def test_parses_type_and_reqs(self):
        parsed = parse("impl", TICKET)
        self.assertEqual(parsed.type, "impl")
        self.assertEqual(parsed.reqs, ("REQ-DASH-001-S1", "REQ-DASH-001-S2"))

    def test_a_task_without_reqs_or_criteria_is_rejected(self):
        with self.assertRaises(contract.ContractError):
            parse("impl", "## What to build\n\nstuff")

    def test_the_issue_type_says_what_the_ticket_is(self):
        body = "## Acceptance criteria\n\n- [ ] holds\n"
        for issue_type, kind in (
            ("Task", "impl"),
            ("Feature", "impl"),
            ("Bug", "fix"),
            ("Refactor", "refactor"),
            ("Maintenance", "security"),
        ):
            with self.subTest(issue_type=issue_type):
                self.assertEqual(contract.parse_ticket(body, issue_type=issue_type).type, kind)

    def test_a_task_with_the_journey_label_is_the_journey_ticket(self):
        parsed = contract.parse_ticket("## Agent\n\n- reqs: REQ-A-001-S1\n", issue_type="Task", labels={"journey"})
        self.assertEqual(parsed.type, "journey")
        with self.assertRaises(contract.ContractError) as raised:
            contract.parse_ticket("## Acceptance criteria\n\n- [ ] x\n", issue_type="Bug", labels={"journey"})
        self.assertIn("journey Task", str(raised.exception))

    def test_an_issue_without_a_known_type_is_no_ticket(self):
        for issue_type, message in (("", "has no type"), ("Idea", "must be one of"), ("Epic", "an Epic is no ticket")):
            with self.subTest(issue_type=issue_type), self.assertRaises(contract.ContractError) as raised:
                contract.parse_ticket("## Acceptance criteria\n\n- [ ] x\n", issue_type=issue_type)
            self.assertIn(message, str(raised.exception))

    def test_the_old_type_and_epic_lines_are_refused(self):
        for line in ("- type: fix", "- epic: epic/x"):
            with self.subTest(line=line), self.assertRaises(contract.ContractError) as raised:
                contract.parse_ticket(f"## Acceptance criteria\n\n- [ ] x\n\n## Agent\n\n{line}\n", issue_type="Bug")
            self.assertIn("is gone", str(raised.exception))

    def test_a_type_the_project_does_not_use_is_rejected(self):
        with self.assertRaises(contract.ContractError) as raised:
            contract.parse_ticket("## Acceptance criteria\n\n- [ ] x\n", ticket_types=("impl", "fix"), issue_type="Refactor")
        self.assertIn("not one of this project's ticket types", str(raised.exception))

    def test_a_feature_may_name_its_prepared_branch(self):
        body = "## Agent\n\n- reqs: REQ-A-001-S1\n- branch: feature/42-dark-mode\n"
        parsed = contract.parse_ticket(body, issue_type="Feature", number=42)
        self.assertEqual(parsed.branch, "feature/42-dark-mode")
        self.assertEqual(contract.task_branch(42, "Renamed title", "impl", None, parsed.branch), "feature/42-dark-mode")
        for wrong, issue_type, number in (
            ("feature/41-dark-mode", "Feature", 42),
            ("task/42-dark-mode", "Feature", 42),
            ("feature/42-dark-mode", "Task", 42),
        ):
            with self.subTest(branch=wrong, issue_type=issue_type), self.assertRaises(contract.ContractError):
                contract.parse_ticket(body.replace("feature/42-dark-mode", wrong), issue_type=issue_type, number=number)

    def test_a_prepared_branch_takes_no_base(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket(
                "## Agent\n\n- reqs: REQ-A-001-S1\n- branch: feature/4-x\n- base: main\n",
                hotfix_bases=("main",),
                issue_type="Feature",
                number=4,
            )

    def test_the_parent_must_fit_the_type(self):
        contract.check_parent("Task", "Epic")
        contract.check_parent("Feature", None)
        contract.check_parent("Bug", None)
        contract.check_parent("Bug", "Epic")
        for issue_type, parent, message in (
            ("Task", None, "sub-issue of an Epic"),
            ("Feature", "Epic", "has no parent"),
            ("Epic", "Epic", "has no parent"),
            ("Bug", "Feature", "the parent of a ticket is an Epic"),
            ("Task", "", "issue without type"),
        ):
            with self.subTest(issue_type=issue_type, parent=parent), self.assertRaises(contract.ContractError) as raised:
                contract.check_parent(issue_type, parent)
            self.assertIn(message, str(raised.exception))

    def test_impl_without_reqs_or_criteria_is_rejected(self):
        with self.assertRaises(contract.ContractError):
            parse("impl", "")

    def test_impl_without_reqs_falls_back_to_acceptance_criteria(self):
        parsed = parse("impl", "## Acceptance criteria\n\n- [ ] Import is all or nothing\n- [ ] A repeated batch creates nothing")
        self.assertEqual(parsed.type, "impl")
        self.assertEqual(parsed.scenarios, ())
        self.assertEqual(parsed.criteria, ("Import is all or nothing", "A repeated batch creates nothing"))
        self.assertEqual(parsed.deliverables, parsed.criteria)

    def test_impl_with_reqs_ignores_acceptance_criteria(self):
        parsed = parse("impl", "## Acceptance criteria\n\n- [ ] Something\n\n## Agent\n\n- reqs: REQ-A-001-S1\n")
        self.assertEqual((parsed.reqs, parsed.criteria), (("REQ-A-001-S1",), ()))

    def test_journey_needs_reqs(self):
        with self.assertRaises(contract.ContractError):
            parse("journey", "")
        with self.assertRaises(contract.ContractError):
            parse("journey", "## Acceptance criteria\n\n- [ ] Something")
        self.assertEqual(parse("journey", "## Agent\n\n- reqs: REQ-A-001-S1\n").reqs, ("REQ-A-001-S1",))

    def test_impl_parses_e2e_reqs_apart(self):
        parsed = parse("impl", "## Agent\n\n- reqs: REQ-A-001-S1\n- e2e-reqs: REQ-A-002-S1\n")
        self.assertEqual((parsed.reqs, parsed.e2e_reqs), (("REQ-A-001-S1",), ("REQ-A-002-S1",)))
        self.assertEqual(parsed.scenarios, ("REQ-A-001-S1", "REQ-A-002-S1"))

    def test_impl_with_only_e2e_reqs_is_valid(self):
        parsed = parse("impl", "## Agent\n\n- e2e-reqs: REQ-A-002-S1\n")
        self.assertEqual(parsed.scenarios, ("REQ-A-002-S1",))

    def test_a_refactor_ticket_needs_no_req_ids_and_is_spec_free(self):
        self.assertEqual(parse("refactor", "## Acceptance criteria\n\n- [ ] holds").type, "refactor")
        self.assertIn("refactor", contract.SPEC_FREE_TYPES)
        self.assertEqual(contract.task_branch(12, "Button widths", "refactor", None), "feature/12-button-widths")

    def test_a_hotfix_base_is_read_from_the_agent_section(self):
        parsed = parse("security", "## Acceptance criteria\n\n- [ ] holds\n\n## Agent\n\n- base: main\n", hotfix_bases=("main",))
        self.assertEqual(parsed.base, "main")
        self.assertEqual(parse("security", "## Acceptance criteria\n\n- [ ] holds").base, "")

    def test_a_base_the_project_does_not_list_is_rejected_with_the_reason(self):
        with self.assertRaises(contract.ContractError) as raised:
            parse("security", "## Agent\n\n- base: main\n")
        self.assertIn("is not one of the project's hotfix bases (none)", str(raised.exception))
        with self.assertRaises(contract.ContractError):
            parse("security", "## Agent\n\n- base: release/1.x\n", hotfix_bases=("main",))

    def test_a_base_that_is_no_branch_name_is_rejected(self):
        with self.assertRaises(contract.ContractError):
            parse("security", "## Agent\n\n- base: main ..evil\n", hotfix_bases=("main",))

    def test_acceptance_criteria_tickets_read_a_base_too(self):
        parsed = parse(
            "fix",
            "## Acceptance criteria\n\n- [ ] holds\n\n## Agent\n\n- base: main\n",
            contract.ACCEPTANCE_CRITERIA,
            ("impl", "fix"),
            ("main",),
        )
        self.assertEqual((parsed.type, parsed.base), ("fix", "main"))

    def test_a_scenario_has_one_proof(self):
        with self.assertRaises(contract.ContractError):
            parse("impl", "## Agent\n\n- reqs: REQ-A-001-S1\n- e2e-reqs: REQ-A-001-S1\n")

    def test_e2e_reqs_only_on_impl(self):
        with self.assertRaises(contract.ContractError):
            parse("journey", "## Agent\n\n- reqs: REQ-A-001-S1\n- e2e-reqs: REQ-A-002-S1\n")

    def test_security_needs_no_reqs(self):
        parsed = parse("security", "## Acceptance criteria\n\n- [ ] holds")
        self.assertEqual((parsed.type, parsed.reqs, parsed.e2e_reqs, parsed.criteria), ("security", (), (), ("holds",)))

    def test_fix_security_and_refactor_need_acceptance_criteria(self):
        for ticket_type in ("fix", "security", "refactor"):
            with self.subTest(type=ticket_type), self.assertRaises(contract.ContractError) as raised:
                parse(ticket_type, "")
            self.assertIn("Acceptance criteria", str(raised.exception))

    def test_a_fix_ticket_may_describe_its_defect_instead_of_criteria(self):
        body = "## Observed\n\nThe list is empty.\n\n## Expected\n\nThe list shows the classes.\n"
        for contract_ in (contract.REQ_IDS, contract.ACCEPTANCE_CRITERIA):
            with self.subTest(contract=contract_):
                parsed = parse("fix", body, contract_)
                self.assertEqual((parsed.type, parsed.criteria), ("fix", contract.DEFECT_CRITERIA))
                self.assertEqual(parsed.deliverables, contract.DEFECT_CRITERIA)

    def test_a_fix_tickets_own_criteria_come_before_its_defect(self):
        body = "## Observed\n\nx\n\n## Expected\n\ny\n\n## Acceptance criteria\n\n- [ ] z holds\n"
        self.assertEqual(parse("fix", body).criteria, ("z holds",))

    def test_a_defect_needs_both_what_happens_and_what_should(self):
        with self.assertRaises(contract.ContractError) as raised:
            parse("fix", "## Observed\n\nThe list is empty.")
        self.assertIn("## Expected", str(raised.exception))

    def test_only_a_fix_ticket_may_describe_a_defect(self):
        with self.assertRaises(contract.ContractError):
            parse("security", "## Observed\n\nx\n\n## Expected\n\ny")

    def test_security_takes_no_e2e_reqs(self):
        with self.assertRaises(contract.ContractError):
            parse("security", "## Agent\n\n- e2e-reqs: REQ-A-002-S1\n")

    def test_epic_branch(self):
        self.assertEqual(contract.parse_epic_branch("## Agent\n\n- branch: epic/live-checks\n"), "epic/live-checks")
        for body in ("## Agent\n\n- branch: feature/x\n", "## Agent\n\n- epic: epic/x\n", "no agent section"):
            with self.subTest(body=body), self.assertRaises(contract.ContractError):
                contract.parse_epic_branch(body)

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
    BODY = "Context.\n\n## Acceptance criteria\n\n- [ ] A user sees X\n- [x] (live) Y happens in the app\n"

    def parse(self, body: str, kind: str = "impl"):
        return parse(kind, body, contract.ACCEPTANCE_CRITERIA, ("impl", "fix", "security"))

    def test_criteria_are_read_from_their_checkboxes(self):
        parsed = self.parse(self.BODY)
        self.assertEqual(parsed.criteria, ("A user sees X", "(live) Y happens in the app"))
        self.assertEqual(parsed.deliverables, parsed.criteria)
        self.assertEqual(parsed.reqs, ())

    def test_security_needs_criteria_but_no_reqs(self):
        parsed = self.parse(self.BODY, "security")
        self.assertEqual((parsed.type, parsed.reqs), ("security", ()))
        self.assertEqual(parsed.criteria, ("A user sees X", "(live) Y happens in the app"))

    def test_a_ticket_without_criteria_breaks_the_contract(self):
        with self.assertRaises(contract.ContractError):
            self.parse("Context only.\n")

    def test_journey_is_no_type_of_this_contract(self):
        with self.assertRaises(contract.ContractError):
            self.parse(self.BODY, "journey")

    def test_the_epic_plan_follows_the_contract(self):
        body = "PRD.\n\n## Journeys\n\nJ1\n\n## Live verification\n\nF1\n\n## Agent\n\n- branch: epic/x\n"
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
