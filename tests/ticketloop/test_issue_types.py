from __future__ import annotations

import unittest
from unittest import mock

from ticketloop import contract, issue_types


def raw(number: int, body: str, issue_type: str | None = None) -> dict:
    return {"number": number, "title": f"T{number}", "body": body, "type": {"name": issue_type} if issue_type else None}


class Missing(unittest.TestCase):
    def test_names_every_type_the_organization_lacks(self):
        github = mock.Mock()
        github.issue_types.return_value = ["Task", "Bug", "Feature"]
        self.assertEqual(issue_types.missing(github), ["Epic", "Refactor", "Maintenance"])
        github.issue_types.return_value = list(contract.REQUIRED_ISSUE_TYPES)
        self.assertEqual(issue_types.missing(github), [])


class Plan(unittest.TestCase):
    def test_each_old_type_becomes_its_issue_type_and_the_line_goes(self):
        cases = (
            ("impl", True, "Task", None),
            ("impl", False, "Feature", None),
            ("journey", True, "Task", "journey"),
            ("fix", False, "Bug", None),
            ("security", False, "Maintenance", None),
            ("refactor", False, "Refactor", None),
        )
        for old, has_parent, wanted, label in cases:
            with self.subTest(old=old, has_parent=has_parent):
                change = issue_types.plan(raw(1, f"Text\n\n## Agent\n\n- type: {old}\n- reqs: REQ-A-001-S1\n"), has_parent)
                self.assertEqual((change.issue_type, change.label, change.problem), (wanted, label, ""))
                self.assertEqual(change.body, "Text\n\n## Agent\n\n- reqs: REQ-A-001-S1\n")

    def test_an_agent_section_left_empty_is_dropped(self):
        change = issue_types.plan(raw(1, "## Observed\n\nx\n\n## Expected\n\ny\n\n## Agent\n\n- type: fix\n"), False)
        self.assertEqual(change.body, "## Observed\n\nx\n\n## Expected\n\ny\n")

    def test_an_epic_names_its_branch_instead(self):
        change = issue_types.plan(raw(1, "PRD\n\n## Agent\n\n- epic: epic/x\n"), False)
        self.assertEqual((change.issue_type, change.body), ("Epic", "PRD\n\n## Agent\n\n- branch: epic/x\n"))
        self.assertEqual(contract.parse_epic_branch(change.body), "epic/x")

    def test_an_issue_without_type_or_epic_line_is_left_alone(self):
        self.assertIsNone(issue_types.plan(raw(1, "Dependency Dashboard"), False))
        self.assertIsNone(issue_types.plan(raw(1, "## Agent\n\n- reqs: REQ-A-001-S1\n"), False))

    def test_a_different_issue_type_a_human_set_is_kept(self):
        change = issue_types.plan(raw(1, "## Agent\n\n- type: fix\n", issue_type="Feature"), False)
        self.assertIn("left as it is", change.problem)

    def test_an_unknown_old_type_is_reported(self):
        self.assertIn("unknown", issue_types.plan(raw(1, "## Agent\n\n- type: chore\n"), False).problem)


class Migrate(unittest.TestCase):
    def test_apply_sets_the_type_the_body_and_the_label_and_a_dry_run_changes_nothing(self):
        github = mock.Mock()
        github.open_issues.return_value = [raw(3, "## Agent\n\n- type: journey\n- reqs: REQ-A-001-S1\n"), raw(4, "plain")]
        github.parent.return_value = {"number": 1}
        changes = issue_types.migrate(github, apply=False)
        self.assertEqual([change.number for change in changes], [3])
        github.set_issue_type.assert_not_called()
        issue_types.migrate(github, apply=True)
        github.set_issue_type.assert_called_once_with(3, "Task")
        github.edit_issue.assert_called_once_with(3, body="## Agent\n\n- reqs: REQ-A-001-S1\n")
        github.add_labels.assert_called_once_with(3, "journey")


if __name__ == "__main__":
    unittest.main()
