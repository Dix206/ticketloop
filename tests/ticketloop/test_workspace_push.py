"""A push GitHub refuses for the missing `workflow` scope is told apart from every other push failure."""

from __future__ import annotations

import unittest
from unittest import mock

from tests.ticketloop.fixtures import CONFIG
from ticketloop import workspace
from ticketloop.shell import CommandError

SHA = "a" * 40
REFUSED = (
    f" ! [remote rejected] {SHA} -> task/7-x (refusing to allow a Personal Access Token to create or update "
    "workflow `.github/workflows/a.yml` without `workflow` scope)\nerror: failed to push some refs\n"
)


def _fails(output: str):
    def git(*args, config, check=True):
        raise CommandError(["git", "-C", "/r", *args], 1, output)

    return git


class Push(unittest.TestCase):
    def test_the_refusal_names_the_files_the_commit_and_the_branch(self) -> None:
        with mock.patch.object(workspace, "git", side_effect=_fails(REFUSED)), self.assertRaises(workspace.WorkflowScopeRejected) as raised:
            workspace.push(CONFIG, SHA, "task/7-x", force=True)
        self.assertEqual(
            (raised.exception.files, raised.exception.sha, raised.exception.branch), ([".github/workflows/a.yml"], SHA, "task/7-x")
        )
        self.assertIsInstance(raised.exception, CommandError)

    def test_two_files_are_both_named_once(self) -> None:
        two = REFUSED + REFUSED.replace("a.yml", "b.yml") + REFUSED
        with mock.patch.object(workspace, "git", side_effect=_fails(two)), self.assertRaises(workspace.WorkflowScopeRejected) as raised:
            workspace.push(CONFIG, SHA, "task/7-x")
        self.assertEqual(raised.exception.files, [".github/workflows/a.yml", ".github/workflows/b.yml"])

    def test_any_other_failure_stays_what_it_was(self) -> None:
        with (
            mock.patch.object(workspace, "git", side_effect=_fails("! [rejected] (non-fast-forward)")),
            self.assertRaises(CommandError) as raised,
        ):
            workspace.push(CONFIG, SHA, "task/7-x")
        self.assertNotIsInstance(raised.exception, workspace.WorkflowScopeRejected)

    def test_a_protected_push_refused_still_removes_its_staging_branch(self) -> None:
        calls = []

        def git(*args, config, check=True):
            calls.append(args)
            if len(calls) == 2:
                raise CommandError(["git", *args], 1, REFUSED)
            return ""

        github = mock.Mock()
        with mock.patch.object(workspace, "git", side_effect=git), self.assertRaises(workspace.WorkflowScopeRejected):
            workspace.push_protected(CONFIG, SHA, "epic/x", github, "reason")
        github.delete_branch.assert_called_once_with("supervisor-staging/epic-x")


if __name__ == "__main__":
    unittest.main()
