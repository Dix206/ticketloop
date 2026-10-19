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

    def test_impl_without_reqs_is_rejected(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: impl\n")

    def test_journey_needs_reqs(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: journey\n")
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

    def test_a_scenario_has_one_proof(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: impl\n- reqs: REQ-A-001-S1\n- e2e-reqs: REQ-A-001-S1\n")

    def test_e2e_reqs_only_on_impl(self):
        with self.assertRaises(contract.ContractError):
            contract.parse_ticket("## Agent\n\n- type: journey\n- reqs: REQ-A-001-S1\n- e2e-reqs: REQ-A-002-S1\n")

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
        self.assertEqual(contract.issue_number_of_branch("fix/5-bug"), 5)
        self.assertEqual(contract.issue_number_of_branch("feature/6-neu"), 6)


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
