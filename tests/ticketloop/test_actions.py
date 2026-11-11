"""What the tick does itself, without a job: the handlers behind the actions of the workflows."""

from __future__ import annotations

import dataclasses
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.fixtures import CONFIG, epic, pr, snap, ticket
from ticketloop import tick, workspace
from ticketloop.model import NEEDS_HUMAN, READY, READY_FOR_MERGE, RUNNING, Action
from ticketloop.shell import CommandError


def run(action: Action, snapshot=None, config=CONFIG) -> mock.Mock:
    github = mock.Mock()
    github.read_marker.return_value = (None, {})
    tick.execute(action, github, config, snapshot or snap())
    return github


class Closing(unittest.TestCase):
    def test_a_merged_task_closes_its_issue(self) -> None:
        github = run(Action("close-issue", 7))
        github.remove_label.assert_any_call(7, RUNNING)
        github.remove_label.assert_any_call(7, READY)
        self.assertIn("PR merged", github.close_issue.call_args.args[1])
        github.update_marker.assert_not_called()

    def test_a_merged_epic_pr_closes_the_epic_and_remembers_it(self) -> None:
        github = run(Action("close-issue", 1), snap(epics=[epic(pr_merged=True)]))
        github.update_marker.assert_called_once_with(1, merged=True)
        self.assertIn("Epic PR merged into `develop`", github.close_issue.call_args.args[1])


class ReadyForMerge(unittest.TestCase):
    def test_marking_labels_the_pr_and_remembers_the_head(self) -> None:
        github = run(Action("mark-ready", 7, extra={"sha": "abcdef1234"}))
        github.add_labels.assert_called_once_with(7, READY_FOR_MERGE)
        github.update_marker.assert_called_once_with(7, ready_sha="abcdef1234")
        self.assertIn("abcdef12", github.comment.call_args.args[1])

    def test_unmarking_takes_the_label_and_the_head_away(self) -> None:
        github = run(Action("unmark-ready", 7))
        github.remove_label.assert_called_once_with(7, READY_FOR_MERGE)
        github.update_marker.assert_called_once_with(7, ready_sha=None)


class NeedsHuman(unittest.TestCase):
    def test_a_task_pr_parks_its_issue_too(self) -> None:
        github = run(Action("needs-human", 7, detail="why"), snap(prs=[pr(7)]))
        self.assertEqual([call.args for call in github.add_labels.call_args_list], [(7, NEEDS_HUMAN), (7, NEEDS_HUMAN)])
        self.assertIn("why", github.comment.call_args.args[1])

    def test_the_epic_pr_parks_its_epic(self) -> None:
        github = run(Action("needs-human", 9), snap(prs=[pr(9, epic=True, epic_number=1)]))
        self.assertEqual([call.args[0] for call in github.add_labels.call_args_list], [9, 1])

    def test_an_epic_parks_its_pr(self) -> None:
        github = run(Action("needs-human", 1), snap(epics=[epic(pr=pr(9, epic=True, epic_number=1))]))
        self.assertEqual([call.args[0] for call in github.add_labels.call_args_list], [1, 9])

    def test_a_ticket_with_a_broken_contract_is_rejected_with_the_reason_and_how_to_go_on(self) -> None:
        github = run(Action("reject-contract", 10, detail="type missing"))
        github.remove_label.assert_called_once_with(10, READY)
        github.add_labels.assert_called_once_with(10, NEEDS_HUMAN)
        comment = github.comment.call_args.args[1]
        self.assertIn("type missing", comment)
        self.assertIn(f"remove `{NEEDS_HUMAN}` and set `{READY}`", comment)


class Recovering(unittest.TestCase):
    def test_a_crashed_ticket_loses_its_branch_and_is_ready_again(self) -> None:
        github = run(Action("recover-crashed", 10), snap(tickets=[ticket(10, RUNNING)]))
        github.delete_branch.assert_called_once()
        github.remove_label.assert_called_once_with(10, RUNNING)
        github.add_labels.assert_called_once_with(10, READY)

    def test_a_ticket_with_a_pr_keeps_its_branch(self) -> None:
        github = run(Action("recover-crashed", 10), snap(tickets=[ticket(10, RUNNING, has_open_pr=True)]))
        github.delete_branch.assert_not_called()

    def test_a_discarded_pr_sends_its_ticket_back_for_a_restart(self) -> None:
        item = pr(7, into_develop=True, marker={"restarts": 0})
        github = run(Action("discard", 7, detail="resolver failed twice"), snap(prs=[item]))
        github.close_pull_request.assert_called_once()
        github.delete_branch.assert_called_once_with(item.head)
        github.write_marker.assert_called_once_with(7, {"restarts": 1})
        github.remove_label.assert_any_call(7, NEEDS_HUMAN)
        github.add_labels.assert_called_once_with(7, READY)


class AdoptedPrs(unittest.TestCase):
    def test_requesting_a_rebase_sets_the_label_and_one_comment(self) -> None:
        github = run(Action("request-rebase", 7, detail="set `rebase`"))
        github.add_labels.assert_called_once_with(7, CONFIG.adopt_rebase_label)
        github.upsert_tagged_comment.assert_called_once()
        self.assertIn("Rebase", github.upsert_tagged_comment.call_args.args[1])

    def test_a_stale_adopted_pr_is_closed_with_a_comment(self) -> None:
        github = run(Action("close-adopted-stale", 7, detail="older than 7 days"))
        github.close_pull_request.assert_called_once()
        self.assertIn("recreates", github.close_pull_request.call_args.args[1])


class Updating(unittest.TestCase):
    def test_a_task_branch_is_updated_by_github(self) -> None:
        github = run(Action("update-branch", 7), snap(prs=[pr(7, into_develop=True, head_sha="abc")]))
        github.update_branch.assert_called_once_with(7, head_sha="abc")

    def test_the_protected_epic_branch_is_merged_by_the_supervisor(self) -> None:
        github = mock.Mock()
        with mock.patch.object(tick.workspace, "merge_into_protected") as merge:
            tick.execute(Action("update-branch", 9), github, CONFIG, snap(prs=[pr(9, epic=True, epic_number=1)]))
        merge.assert_called_once_with(CONFIG, github, branch="epic/x", base="develop")
        github.update_branch.assert_not_called()

    def test_a_failed_update_is_left_to_the_next_tick(self) -> None:
        github = mock.Mock()
        github.update_branch.side_effect = CommandError(["gh"], 1, "conflict")
        tick.execute(Action("update-branch", 7), github, CONFIG, snap(prs=[pr(7, into_develop=True)]))

    def test_the_sub_pr_is_merged_with_its_head_as_a_guard(self) -> None:
        github = run(Action("merge-sub-pr", 7, extra={"sha": "abc"}))
        github.merge_head.assert_called_once_with(7, sha="abc", method="squash")

    def test_the_workflow_chart_is_proposed_and_never_stops_the_loop(self) -> None:
        with mock.patch.object(tick.picture, "propose", side_effect=CommandError(["git"], 1, "no")) as propose:
            tick.execute(Action("update-workflow-chart", 0), mock.Mock(), CONFIG, snap())
        propose.assert_called_once()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class MergeIntoProtected(unittest.TestCase):
    """workspace.merge_into_protected against real repositories: an origin, and the trusted clone."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.origin, self.work, self.clone = root / "origin.git", root / "work", root / "clone"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "develop", str(self.origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "develop", str(self.work)], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@example.org")):
            _git(self.work, "config", key, value)
        _git(self.work, "remote", "add", "origin", str(self.origin))
        (self.work / "a.txt").write_text("one\ntwo\nthree\n")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "base")
        _git(self.work, "push", "-q", "origin", "develop")
        _git(self.work, "push", "-q", "origin", "develop:refs/heads/epic/x")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        self.config = dataclasses.replace(CONFIG, repo_dir=self.clone, git_name="bot", git_email="bot@example.org")
        self.github = mock.Mock()

    def commit_on(self, branch: str, text: str, message: str) -> None:
        _git(self.work, "checkout", "-q", branch if branch == "develop" else "epic/x")
        (self.work / "a.txt").write_text(text)
        _git(self.work, "commit", "-q", "-am", message)
        _git(self.work, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")

    def origin_rev(self, branch: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.origin), "rev-parse", branch], check=True, capture_output=True, text=True
        ).stdout.strip()

    def test_the_integration_branch_is_merged_into_the_epic_and_pushed(self) -> None:
        _git(self.work, "checkout", "-q", "-b", "epic/x", "origin/epic/x")
        _git(self.work, "checkout", "-q", "develop")
        self.commit_on("develop", "one\ntwo\nthree\nfour\n", "develop moves on")
        before = self.origin_rev("epic/x")
        self.assertTrue(workspace.merge_into_protected(self.config, self.github, branch="epic/x", base="develop"))
        after = self.origin_rev("epic/x")
        self.assertNotEqual(before, after)
        parents = subprocess.run(
            ["git", "-C", str(self.origin), "rev-list", "--parents", "-n1", after], check=True, capture_output=True, text=True
        ).stdout.split()
        self.assertEqual(sorted(parents[1:]), sorted([before, self.origin_rev("develop")]))
        self.github.set_status.assert_called_once()

    def test_an_epic_that_already_has_the_integration_branch_is_left_alone(self) -> None:
        before = self.origin_rev("epic/x")
        self.assertTrue(workspace.merge_into_protected(self.config, self.github, branch="epic/x", base="develop"))
        self.assertEqual(self.origin_rev("epic/x"), before)
        self.github.set_status.assert_not_called()

    def test_a_conflict_pushes_nothing_and_says_so(self) -> None:
        _git(self.work, "checkout", "-q", "-b", "epic/x", "origin/epic/x")
        self.commit_on("epic/x", "ONE\ntwo\nthree\n", "epic edits line one")
        self.commit_on("develop", "uno\ntwo\nthree\n", "develop edits line one")
        before = self.origin_rev("epic/x")
        self.assertFalse(workspace.merge_into_protected(self.config, self.github, branch="epic/x", base="develop"))
        self.assertEqual(self.origin_rev("epic/x"), before)
        self.github.set_status.assert_not_called()


if __name__ == "__main__":
    unittest.main()
