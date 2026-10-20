from __future__ import annotations

import dataclasses
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.test_decide import CONFIG, snap
from ticketloop import graph, picture, snapshot, tick
from ticketloop.decide import candidates
from ticketloop.lifecycles import FLOWS_NOT_APPLICABLE
from ticketloop.model import FLOWS_BRANCH, FLOWS_FILE, LIVE_CONTEXT, NEEDS_HUMAN, Action, FlowsPullRequest

FLOWS_RAW = {"number": 40, "head": {"ref": FLOWS_BRANCH, "sha": "f1"}, "base": {"ref": "develop"}, "labels": []}


def flows_pr(*, files=(FLOWS_FILE,), live=None, labels=()) -> FlowsPullRequest:
    return FlowsPullRequest(number=40, head_sha="f1", labels=frozenset(labels), files=tuple(files), live_state=live)


def with_flows(*prs: FlowsPullRequest):  # type: ignore[no-untyped-def]
    return dataclasses.replace(snap([]), flows_pull_requests=prs)


class Lifecycle(unittest.TestCase):
    def test_a_flows_pr_gets_live_verification_marked_as_not_applicable(self) -> None:
        actions, in_flight, new = candidates(with_flows(flows_pr()), CONFIG)
        self.assertEqual(actions, [Action("mark-flows-pr", 40, detail=FLOWS_NOT_APPLICABLE, extra={"sha": "f1"})])
        self.assertEqual((in_flight, new), ([], []))

    def test_a_marked_flows_pr_waits_for_a_human(self) -> None:
        self.assertEqual(candidates(with_flows(flows_pr(files=(), live="success")), CONFIG), ([], [], []))

    def test_a_flows_pr_with_other_files_goes_to_a_human(self) -> None:
        (action,) = candidates(with_flows(flows_pr(files=(FLOWS_FILE, "src/app.ts"))), CONFIG)[0]
        self.assertEqual(action.kind, "needs-human")

    def test_a_parked_flows_pr_is_left_alone(self) -> None:
        pr = flows_pr(files=(FLOWS_FILE, "src/app.ts"), labels=(NEEDS_HUMAN,))
        self.assertEqual(candidates(with_flows(pr), CONFIG), ([], [], []))


class Reading(unittest.TestCase):
    def github(self, live: str | None) -> mock.Mock:
        gh = mock.Mock()
        gh.open_issues.return_value = []
        gh.open_pull_requests.return_value = [FLOWS_RAW]
        gh.recently_merged.return_value = []
        gh.status_of.return_value = live
        gh.pull_request_files.return_value = [FLOWS_FILE]
        return gh

    def test_the_snapshot_reads_the_flows_pr_and_its_files(self) -> None:
        gh = self.github(None)
        built = snapshot.build(gh, CONFIG, frozenset())
        self.assertEqual(built.pull_requests, ())
        self.assertEqual(built.flows_pull_requests, (flows_pr(),))
        gh.status_of.assert_called_with("f1", LIVE_CONTEXT)

    def test_files_are_not_read_once_marked(self) -> None:
        gh = self.github("success")
        self.assertEqual(snapshot.build(gh, CONFIG, frozenset()).flows_pull_requests, (flows_pr(files=(), live="success"),))
        gh.pull_request_files.assert_not_called()

    def test_a_recording_keeps_the_flows_pr_and_old_recordings_still_load(self) -> None:
        original = with_flows(flows_pr(labels=("x",)))
        self.assertEqual(snapshot.from_json(json.loads(json.dumps(snapshot.to_json(original)))), original)
        old = snapshot.to_json(snap([]))
        del old["flows_pull_requests"]
        self.assertEqual(snapshot.from_json(old).flows_pull_requests, ())

    def test_marking_sets_the_status_on_the_head(self) -> None:
        gh = mock.Mock()
        tick.execute(Action("mark-flows-pr", 40, detail=FLOWS_NOT_APPLICABLE, extra={"sha": "f1"}), gh, CONFIG, snap([]))
        gh.set_status.assert_called_once_with("f1", context=LIVE_CONTEXT, state="success", description=FLOWS_NOT_APPLICABLE)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class Propose(unittest.TestCase):
    """picture.propose against a real clone whose `origin/*` refs are set by hand."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        _git(self.repo, "init", "-q", "-b", "develop")
        _git(self.repo, "config", "user.email", "t@example.org")
        _git(self.repo, "config", "user.name", "t")
        self.config = dataclasses.replace(CONFIG, repo_dir=self.repo, flows_pr=True)
        self.text = graph.render(self.config)
        self.gh = mock.Mock()
        self.gh.find_pull_request.return_value = None
        self.gh.create_pull_request.return_value = 41

    def commit(self, ref: str, flows: str | None, *, parent: str | None = None) -> str:
        if parent:
            _git(self.repo, "checkout", "-q", "--detach", parent)
        (self.repo / ".ticketloop").mkdir(exist_ok=True)
        target = self.repo / FLOWS_FILE
        if flows is None:
            target.unlink(missing_ok=True)
            (self.repo / "README.md").write_text(ref)
        else:
            target.write_text(flows)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", ref)
        sha = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "update-ref", f"refs/remotes/origin/{ref}", sha)
        return sha

    def test_a_stale_picture_is_proposed_on_the_bot_branch_with_one_pr(self) -> None:
        tip = self.commit("develop", "old picture")
        picture.propose(self.config, self.gh)
        self.gh.force_branch.assert_called_once_with(FLOWS_BRANCH, tip)
        args, kwargs = self.gh.put_file.call_args
        self.assertEqual(args, (CONFIG.repo, FLOWS_FILE, self.text.encode()))
        self.assertEqual(kwargs["branch"], FLOWS_BRANCH)
        self.assertEqual(kwargs["sha"], _git(self.repo, "rev-parse", f"{tip}:{FLOWS_FILE}"))
        self.assertEqual(kwargs["committer"], {"name": CONFIG.git_name, "email": CONFIG.git_email})
        self.gh.create_pull_request.assert_called_once()

    def test_a_project_without_the_file_gets_it_created(self) -> None:
        self.commit("develop", None)
        picture.propose(self.config, self.gh)
        self.assertEqual(self.gh.put_file.call_args.kwargs["sha"], "")

    def test_a_current_proposal_is_left_as_it_is(self) -> None:
        tip = self.commit("develop", "old picture")
        self.commit(FLOWS_BRANCH, self.text, parent=tip)
        self.gh.find_pull_request.return_value = 41
        picture.propose(self.config, self.gh)
        self.gh.force_branch.assert_not_called()
        self.gh.create_pull_request.assert_not_called()

    def test_a_proposal_whose_base_changed_the_file_is_redone(self) -> None:
        fork = self.commit("develop", "old picture")
        self.commit(FLOWS_BRANCH, self.text, parent=fork)
        tip = self.commit("develop", "edited by hand", parent=fork)
        self.gh.find_pull_request.return_value = 41
        picture.propose(self.config, self.gh)
        self.gh.force_branch.assert_called_once_with(FLOWS_BRANCH, tip)
        self.gh.create_pull_request.assert_not_called()

    def test_once_the_integration_branch_is_current_the_pr_and_branch_go(self) -> None:
        tip = self.commit("develop", self.text)
        self.commit(FLOWS_BRANCH, self.text, parent=tip)
        self.gh.find_pull_request.return_value = 41
        picture.propose(self.config, self.gh)
        self.gh.close_pull_request.assert_called_once()
        self.gh.delete_branch.assert_called_once_with(FLOWS_BRANCH)
        self.gh.put_file.assert_not_called()

    def test_nothing_happens_when_all_is_current(self) -> None:
        self.commit("develop", self.text)
        picture.propose(self.config, self.gh)
        self.assertEqual(self.gh.method_calls, [])


if __name__ == "__main__":
    unittest.main()
