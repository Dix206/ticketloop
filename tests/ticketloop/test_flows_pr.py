from __future__ import annotations

import dataclasses
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.test_decide import CONFIG, snap
from ticketloop import flows_html, graph, picture, snapshot, tick
from ticketloop.decide import candidates
from ticketloop.lifecycles import FLOWS_NOT_APPLICABLE
from ticketloop.model import (
    FLOWS_BRANCH,
    FLOWS_FILE,
    FLOWS_FILES,
    FLOWS_HTML,
    LIVE_CONTEXT,
    NEEDS_HUMAN,
    Action,
    FlowsPullRequest,
)

FLOWS_RAW = {"number": 40, "head": {"ref": FLOWS_BRANCH, "sha": "f1"}, "base": {"ref": "develop"}, "labels": []}


ALL_FLOWS_FILES = tuple(sorted(FLOWS_FILES))


def flows_pr(*, files=ALL_FLOWS_FILES, live=None, labels=()) -> FlowsPullRequest:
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

    def test_a_flows_pr_with_all_picture_files_is_marked(self) -> None:
        actions, _, _ = candidates(with_flows(flows_pr(files=tuple(FLOWS_FILES))), CONFIG)
        self.assertEqual(actions[0].kind, "mark-flows-pr")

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
        gh.pull_request_files.return_value = sorted(FLOWS_FILES)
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
        self.files = flows_html.files(self.config)
        self.gh = mock.Mock()
        self.gh.find_pull_request.return_value = None
        self.gh.create_pull_request.return_value = 41

    def commit(self, ref: str, picture_files: dict[str, bytes] | str | None, *, parent: str | None = None) -> str:
        if parent:
            _git(self.repo, "checkout", "-q", "--detach", parent)
        root = self.repo / ".ticketloop"
        root.mkdir(exist_ok=True)
        for name in ("FLOWS.md", "FLOWS.html", "mermaid.min.js"):
            (root / name).unlink(missing_ok=True)
        if picture_files is None:
            (self.repo / "README.md").write_text(ref)
        elif isinstance(picture_files, str):
            (root / "FLOWS.md").write_text(picture_files)
        else:
            for path, content in picture_files.items():
                target = self.repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", ref)
        sha = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "update-ref", f"refs/remotes/origin/{ref}", sha)
        return sha

    def test_a_stale_picture_is_proposed_on_the_bot_branch_with_one_pr(self) -> None:
        tip = self.commit("develop", "old picture")
        picture.propose(self.config, self.gh)
        self.gh.force_branch.assert_called_once_with(FLOWS_BRANCH, tip)
        self.gh.put_files.assert_called_once_with(
            CONFIG.repo,
            self.files,
            message=picture.TITLE,
            branch=FLOWS_BRANCH,
            committer={"name": CONFIG.git_name, "email": CONFIG.git_email},
        )
        self.gh.create_pull_request.assert_called_once()

    def test_a_project_without_the_file_gets_it_created(self) -> None:
        self.commit("develop", None)
        picture.propose(self.config, self.gh)
        self.gh.put_files.assert_called_once()
        self.assertEqual(set(self.gh.put_files.call_args.args[1]), FLOWS_FILES)

    def test_a_current_proposal_is_left_as_it_is(self) -> None:
        tip = self.commit("develop", "old picture")
        self.commit(FLOWS_BRANCH, self.files, parent=tip)
        self.gh.find_pull_request.return_value = 41
        picture.propose(self.config, self.gh)
        self.gh.force_branch.assert_not_called()
        self.gh.put_files.assert_not_called()
        self.gh.create_pull_request.assert_not_called()

    def test_a_proposal_whose_base_changed_the_file_is_redone(self) -> None:
        fork = self.commit("develop", "old picture")
        self.commit(FLOWS_BRANCH, self.files, parent=fork)
        tip = self.commit("develop", "edited by hand", parent=fork)
        self.gh.find_pull_request.return_value = 41
        picture.propose(self.config, self.gh)
        self.gh.force_branch.assert_called_once_with(FLOWS_BRANCH, tip)
        self.gh.put_files.assert_called_once()
        self.gh.create_pull_request.assert_not_called()

    def test_once_the_integration_branch_is_current_the_pr_and_branch_go(self) -> None:
        tip = self.commit("develop", self.files)
        self.commit(FLOWS_BRANCH, self.files, parent=tip)
        self.gh.find_pull_request.return_value = 41
        picture.propose(self.config, self.gh)
        self.gh.close_pull_request.assert_called_once()
        self.gh.delete_branch.assert_called_once_with(FLOWS_BRANCH)
        self.gh.put_files.assert_not_called()

    def test_nothing_happens_when_all_is_current(self) -> None:
        self.commit("develop", self.files)
        picture.propose(self.config, self.gh)
        self.assertEqual(self.gh.method_calls, [])


class FlowsHtml(unittest.TestCase):
    def test_render_builds_offline_html_from_the_markdown(self) -> None:
        markdown = graph.render(CONFIG)
        html = flows_html.render(CONFIG, markdown=markdown)
        self.assertIn("mermaid.min.js", html)
        self.assertIn("flows-data", html)
        self.assertIn(CONFIG.project, html)

    def test_labeled_edges_keep_their_targets_and_self_loops_use_dagre(self) -> None:
        section = """## review
```mermaid
flowchart TB
  startNode(( ))
  reviewer("reviewer")
  startNode --> reviewer
  reviewer -->|no-verdict| reviewer
```
"""
        diagram = flows_html.parse_section(section, "job")
        self.assertEqual(diagram["layout"], "dagre")
        self.assertEqual(diagram["edges"], [{"from": "reviewer", "to": "reviewer", "label": "no-verdict"}])

    def test_files_covers_the_flows_pr_paths(self) -> None:
        paths = set(flows_html.files(CONFIG))
        self.assertEqual(paths, FLOWS_FILES)
        self.assertIn(b"flowchart", flows_html.files(CONFIG)[FLOWS_FILE])
        self.assertTrue(flows_html.files(CONFIG)[FLOWS_HTML].startswith(b"<!DOCTYPE html>"))


if __name__ == "__main__":
    unittest.main()
