from __future__ import annotations

import dataclasses
import json
import unittest
from unittest import mock

from tests.ticketloop.fixtures import CONFIG, epic, pr, snap, ticket
from ticketloop import snapshot
from ticketloop.engine import candidates
from ticketloop.model import LIVE_CONTEXT, NEEDS_HUMAN, READY, REVIEW_CONTEXT, RUNNING, HotfixMerge

RAW_PR = {
    "number": 20,
    "head": {"ref": "fix/7-x", "sha": "abc"},
    "base": {"ref": "develop"},
    "labels": [{"name": "x"}],
    "auto_merge": None,
    "mergeable_state": "clean",
}
EPIC_PR = {"number": 30, "head": {"ref": "epic/x", "sha": "sha1"}, "base": {"ref": "develop"}, "labels": []}
EPIC = {"number": 1, "title": "Epic", "type": {"name": "Epic"}, "body": "## Agent\n\n- branch: epic/x\n", "labels": []}
SUB = {"number": 2, "title": "Sub", "body": "", "labels": [{"name": READY}]}


def github() -> mock.Mock:
    gh = mock.Mock()
    gh.open_issues.return_value = [EPIC]
    gh.open_pull_requests.return_value = [RAW_PR, EPIC_PR]
    gh.pull_request.side_effect = lambda number: {20: RAW_PR, 30: EPIC_PR}[number]
    gh.issue.return_value = EPIC
    gh.find_pull_request.return_value = 30
    gh.read_marker.side_effect = lambda number: (None, {"described": True} if number == 1 else {"review": "pass"})
    gh.statuses.return_value = {REVIEW_CONTEXT: "failure", LIVE_CONTEXT: "success"}
    gh.status_of.return_value = "failure"
    gh.open_thread_count.return_value = 2
    gh.behind_by.return_value = 0
    gh.pr_checks.return_value = {"Quality": "success"}
    gh.sub_issues.return_value = [{"number": 2, "state": "closed"}]
    gh.recently_closed.return_value = []
    gh.parent.return_value = None
    gh.blocked_by.return_value = []
    return gh


class OneTarget(unittest.TestCase):
    """next_step reads one PR afresh: it must see it exactly as a tick's snapshot does."""

    def test_a_pull_request_reads_as_in_the_full_snapshot(self):
        full = snapshot.build(github(), CONFIG, frozenset())
        self.assertEqual(snapshot.pull_request(github(), CONFIG, 20), full.pull_requests[0])

    def test_the_epics_own_pr_reads_as_a_pull_request_that_knows_its_epic(self):
        full = snapshot.build(github(), CONFIG, frozenset())
        epic_pr = next(item for item in full.pull_requests if item.number == 30)
        self.assertEqual((epic_pr.kind, epic_pr.epic_number), ("epic", 1))
        self.assertEqual(full.epics[0].pr, epic_pr)
        # Read on its own, the PR cannot tell which epic it belongs to: the PR workflow does not need it.
        self.assertEqual(snapshot.pull_request(github(), CONFIG, 30), dataclasses.replace(epic_pr, epic_number=None))


class CarriedOverVerdicts(unittest.TestCase):
    """The loop's own merge of develop into a PR head must not throw a green review away."""

    def read(self, *, earlier, blobs, now=None, statuses=None):
        gh = github()
        gh.statuses.side_effect = lambda sha: {"abc": statuses or {}, "old": earlier}[sha]
        gh.merged_base_parent.return_value = "old"
        gh.pull_request_blobs.side_effect = lambda base, head: {"old": blobs, "abc": now or blobs}[head]
        return gh, snapshot.pull_request(gh, CONFIG, 20)

    def test_a_merge_that_leaves_the_pr_files_alone_keeps_review_and_live_review(self):
        gh, read = self.read(earlier={REVIEW_CONTEXT: "success", LIVE_CONTEXT: "success"}, blobs={"a.py": "1"})
        self.assertEqual((read.review_state, read.live_state), ("success", "success"))
        self.assertEqual({call.kwargs["context"] for call in gh.set_status.call_args_list}, {REVIEW_CONTEXT, LIVE_CONTEXT})

    def test_a_changed_pr_file_asks_for_a_new_review(self):
        gh, read = self.read(earlier={REVIEW_CONTEXT: "success"}, blobs={"a.py": "1"}, now={"a.py": "2"})
        self.assertIsNone(read.review_state)
        gh.set_status.assert_not_called()

    def test_a_red_verdict_is_never_carried_over(self):
        gh, read = self.read(earlier={REVIEW_CONTEXT: "failure"}, blobs={"a.py": "1"})
        self.assertIsNone(read.review_state)
        gh.set_status.assert_not_called()

    def test_a_list_that_may_be_cut_is_not_trusted(self):
        gh, read = self.read(earlier={REVIEW_CONTEXT: "success"}, blobs=None)
        self.assertIsNone(read.review_state)
        gh.set_status.assert_not_called()

    def test_a_head_that_has_its_verdicts_is_not_looked_at_again(self):
        gh = github()
        snapshot.pull_request(gh, CONFIG, 20)
        gh.merged_base_parent.assert_not_called()


class WhatIsRead(unittest.TestCase):
    def test_every_pull_request_reads_its_checks_threads_and_statuses(self):
        full = snapshot.build(github(), CONFIG, frozenset())
        task = full.pull_requests[0]
        self.assertEqual(task.checks, {"Quality": "success"})
        self.assertEqual((task.open_threads, task.review_state, task.live_state), (2, "failure", "success"))

    def test_a_task_pr_into_an_epic_reads_its_checks_too(self):
        gh = github()
        into_epic = {**RAW_PR, "number": 21, "base": {"ref": "epic/x"}}
        gh.open_pull_requests.return_value = [into_epic]
        gh.pull_request.side_effect = lambda number: into_epic
        read = snapshot.build(gh, CONFIG, frozenset()).pull_requests[0]
        self.assertEqual((read.kind, read.checks), ("sub", {"Quality": "success"}))

    def test_a_bot_pr_of_a_configured_author_is_adopted(self):
        gh = github()
        adopted = {
            **RAW_PR,
            "number": 25,
            "head": {"ref": "renovate/lodash-4.x", "sha": "b"},
            "user": {"login": "renovate[bot]"},
            "created_at": "2026-01-01T00:00:00Z",
        }
        gh.open_pull_requests.return_value = [adopted]
        gh.pull_request.side_effect = lambda number: adopted
        config = dataclasses.replace(CONFIG, adopt_authors=frozenset({"renovate[bot]"}))
        [read] = snapshot.build(gh, config, frozenset()).pull_requests
        self.assertEqual((read.adopted, read.author, read.issue_number), (True, "renovate[bot]", None))
        self.assertGreater(read.created_at, 0)

    def test_a_bot_pr_of_an_unconfigured_author_is_left_alone(self):
        gh = github()
        adopted = {**RAW_PR, "number": 25, "head": {"ref": "renovate/lodash-4.x", "sha": "b"}, "user": {"login": "renovate[bot]"}}
        gh.open_pull_requests.return_value = [adopted]
        gh.pull_request.side_effect = lambda number: adopted
        self.assertEqual(snapshot.build(gh, CONFIG, frozenset()).pull_requests, ())

    def test_an_epic_pr_without_its_epic_is_not_a_pr_of_the_loop(self):
        gh = github()
        gh.open_issues.return_value = []
        self.assertEqual(snapshot.build(gh, CONFIG, frozenset()).pull_requests[0].number, 20)
        self.assertEqual(len(snapshot.build(gh, CONFIG, frozenset()).pull_requests), 1)

    def test_an_epic_reads_its_open_blockers(self):
        gh = github()
        gh.blocked_by.return_value = [{"number": 9, "state": "open"}, {"number": 8, "state": "closed"}]
        self.assertEqual(snapshot.build(gh, CONFIG, frozenset()).epics[0].open_blockers, (9,))

    def test_a_subissue_knows_when_its_epic_needs_a_human(self):
        gh = github()
        parked = {**EPIC, "labels": [{"name": NEEDS_HUMAN}]}
        gh.open_issues.return_value = [parked, SUB]
        gh.parent.side_effect = lambda number: parked if number == 2 else None
        gh.open_pull_requests.return_value = []
        [read] = snapshot.build(gh, CONFIG, frozenset()).tickets
        self.assertEqual((read.number, read.epic_number, read.epic_branch, read.epic_needs_human), (2, 1, "epic/x", True))

    def test_a_ticket_reads_its_type_from_the_issue_type_and_its_place_from_the_parent(self):
        gh = github()
        task = {**SUB, "type": {"name": "Task"}, "body": "## Agent\n\n- reqs: REQ-A-001-S1\n"}
        journey = {**task, "number": 3, "labels": [{"name": READY}, {"name": "journey"}]}
        lost = {**task, "number": 4}
        feature = {**task, "number": 5, "type": {"name": "Feature"}, "body": "## Agent\n\n- reqs: REQ-A-001-S1\n- branch: feature/5-x\n"}
        gh.open_issues.return_value = [EPIC, task, journey, lost, feature]
        gh.parent.side_effect = lambda number: EPIC if number in (2, 3) else None
        gh.open_pull_requests.return_value = []
        read = {t.number: t for t in snapshot.build(gh, CONFIG, frozenset()).tickets}
        self.assertEqual((read[2].contract.type, read[2].branch), ("impl", "task/2-sub"))
        self.assertEqual(read[3].contract.type, "journey")
        self.assertIsNone(read[4].contract)
        self.assertIn("sub-issue of an Epic", read[4].contract_error)
        self.assertEqual((read[5].contract.type, read[5].branch, read[5].epic_branch), ("impl", "feature/5-x", None))

    def test_an_issue_type_survives_the_recording(self):
        gh = github()
        gh.open_issues.return_value = [EPIC]
        gh.open_pull_requests.return_value = []
        again = snapshot.from_json(snapshot.to_json(snapshot.build(gh, CONFIG, frozenset())))
        self.assertTrue(again.epics[0].issue.is_epic)

    def test_an_epic_is_never_a_ticket_even_when_labelled_ready(self):
        gh = github()
        gh.open_issues.return_value = [{**EPIC, "labels": [{"name": READY}]}]
        gh.open_pull_requests.return_value = []
        self.assertEqual(snapshot.build(gh, CONFIG, frozenset()).tickets, ())

    def test_a_pr_of_a_priority_ticket_is_priority(self):
        gh = github()
        gh.open_issues.return_value = [{**EPIC, "number": 7, "type": None, "body": "", "labels": [{"name": "security"}]}]
        config = dataclasses.replace(CONFIG, priority_labels=frozenset({"security"}))
        [read] = snapshot.build(gh, config, frozenset()).pull_requests
        self.assertTrue(read.priority)
        self.assertFalse(snapshot.build(gh, CONFIG, frozenset()).pull_requests[0].priority)


class Hotfixes(unittest.TestCase):
    def test_a_pr_into_a_hotfix_base_is_a_pr_of_the_loop(self):
        gh = github()
        hotfix = {**RAW_PR, "base": {"ref": "main"}}
        gh.open_pull_requests.return_value = [hotfix]
        gh.pull_request.side_effect = lambda number: hotfix
        config = dataclasses.replace(CONFIG, hotfix_bases=("main",))
        [read] = snapshot.build(gh, config, frozenset()).pull_requests
        self.assertEqual((read.number, read.base, read.issue_number), (20, "main", 7))

    def test_a_merged_hotfix_awaits_its_back_merge_while_the_issue_is_open(self):
        gh = github()
        gh.open_issues.return_value = [{**EPIC, "number": 7, "type": None, "body": ""}]
        gh.open_pull_requests.return_value = []
        gh.recently_closed.return_value = [
            {"number": 20, "head": {"ref": "fix/7-x"}, "base": {"ref": "main"}, "merged_at": "2026-01-01T00:00:00Z"}
        ]
        config = dataclasses.replace(CONFIG, hotfix_bases=("main",))
        read = snapshot.build(gh, config, frozenset())
        self.assertEqual(read.merged_hotfixes, (HotfixMerge(issue=7, base="main", pull_request=20),))
        self.assertEqual(read.merged_open_issues, ())

    def test_a_hotfix_a_back_merge_pr_already_carries_is_done(self):
        gh = github()
        gh.open_issues.return_value = []
        gh.open_pull_requests.return_value = []
        gh.recently_closed.return_value = [
            {"number": 20, "head": {"ref": "fix/7-x"}, "base": {"ref": "main"}, "merged_at": "2026-01-01T00:00:00Z"},
            {"number": 40, "head": {"ref": "backmerge/main-20"}, "base": {"ref": "develop"}, "merged_at": "2026-01-02T00:00:00Z"},
        ]
        config = dataclasses.replace(CONFIG, hotfix_bases=("main",))
        self.assertEqual(snapshot.build(gh, config, frozenset()).merged_hotfixes, ())

    def test_a_merged_pr_into_develop_is_no_hotfix(self):
        gh = github()
        gh.open_issues.return_value = [{**EPIC, "number": 7, "type": None, "body": ""}]
        gh.open_pull_requests.return_value = []
        gh.recently_closed.return_value = [
            {"number": 20, "head": {"ref": "fix/7-x"}, "base": {"ref": "develop"}, "merged_at": "2026-01-01T00:00:00Z"}
        ]
        config = dataclasses.replace(CONFIG, hotfix_bases=("main",))
        read = snapshot.build(gh, config, frozenset())
        self.assertEqual(read.merged_hotfixes, ())
        self.assertEqual(read.merged_open_issues, (7,))

    def _merged_into_develop(self, body: str, *, in_main: bool):
        gh = github()
        gh.open_issues.return_value = [{**EPIC, "number": 7, "type": {"name": "Maintenance"}, "body": body}]
        gh.open_pull_requests.return_value = []
        gh.recently_closed.return_value = [
            {
                "number": 20,
                "head": {"ref": "fix/7-x"},
                "base": {"ref": "develop"},
                "merged_at": "2026-01-01T00:00:00Z",
                "merge_commit_sha": "abc",
            }
        ]
        gh.behind_by.side_effect = lambda base, head: 0 if in_main else 3
        config = dataclasses.replace(CONFIG, hotfix_bases=("main",))
        return snapshot.build(gh, config, frozenset()).merged_open_issues

    URGENT = "## Acceptance criteria\n\n- [ ] x\n\n## Agent\n\n- base: main\n"

    def test_an_urgent_ticket_whose_pr_is_not_in_its_base_stays_open(self):
        self.assertEqual(self._merged_into_develop(self.URGENT, in_main=False), ())

    def test_an_urgent_ticket_whose_pr_is_in_its_base_is_closed(self):
        self.assertEqual(self._merged_into_develop(self.URGENT, in_main=True), (7,))

    def test_a_ticket_without_a_base_is_closed_as_before(self):
        self.assertEqual(self._merged_into_develop("", in_main=False), (7,))

    def test_a_back_merge_pr_is_a_pr_of_the_loop(self):
        gh = github()
        backmerge = {"number": 40, "head": {"ref": "backmerge/main-20", "sha": "c"}, "base": {"ref": "develop"}}
        gh.open_pull_requests.return_value = [backmerge]
        gh.pull_request.side_effect = lambda number: backmerge
        [read] = snapshot.build(gh, CONFIG, frozenset()).pull_requests
        self.assertEqual((read.number, read.head, read.issue_number), (40, "backmerge/main-20", None))


class Recording(unittest.TestCase):
    def test_a_snapshot_survives_json_and_decides_the_same(self):
        original = snap(
            [ticket(10, READY), ticket(11, RUNNING, epic_needs_human=True)],
            prs=[
                pr(20, review_state="failure", open_threads=3, live_state="failure"),
                pr(21, into_develop=True, checks={"CI": "failure"}, marker={"fix_attempts": {"CI": 1}}),
                pr(22, epic=True, epic_number=1),
            ],
            epics=[epic(open_blockers=(4,))],
            merged=[7],
            hotfixes=[HotfixMerge(issue=8, base="main", pull_request=24)],
            jobs=["review.pr5"],
            flows_outdated=True,
        )
        restored = snapshot.from_json(json.loads(json.dumps(snapshot.to_json(original))))
        self.assertEqual(restored, original)
        self.assertEqual(candidates(restored, CONFIG), candidates(original, CONFIG))

    def test_an_old_recording_without_the_new_fields_still_loads(self):
        old = snapshot.to_json(snap([ticket(10, READY)], prs=[pr(20)], epics=[epic()]))
        del old["flows_outdated"]
        del old["tickets"][0]["epic_needs_human"]
        del old["epics"][0]["open_blockers"]
        del old["pull_requests"][0]["priority"]
        loaded = snapshot.from_json(old)
        self.assertEqual((loaded.flows_outdated, loaded.tickets[0].epic_needs_human, loaded.epics[0].open_blockers), (False, False, ()))
        self.assertFalse(loaded.pull_requests[0].priority)


if __name__ == "__main__":
    unittest.main()
