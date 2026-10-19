from __future__ import annotations

import unittest
from unittest import mock

from tests.ticketloop.test_decide import CONFIG
from ticketloop import snapshot

RAW_PR = {
    "number": 20,
    "head": {"ref": "fix/7-x", "sha": "abc"},
    "base": {"ref": "develop"},
    "labels": [{"name": "x"}],
    "auto_merge": None,
    "mergeable_state": "clean",
}
EPIC_PR = {"number": 30, "head": {"ref": "epic/x", "sha": "sha1"}, "base": {"ref": "develop"}, "labels": []}
EPIC = {"number": 1, "title": "Epic", "body": "## Agent\n\n- epic: epic/x\n", "labels": []}


def github() -> mock.Mock:
    gh = mock.Mock()
    gh.open_issues.return_value = [EPIC]
    gh.open_pull_requests.return_value = [RAW_PR, EPIC_PR]
    gh.pull_request.side_effect = lambda number: {20: RAW_PR, 30: EPIC_PR}[number]
    gh.issue.return_value = EPIC
    gh.find_pull_request.return_value = 30
    gh.read_marker.side_effect = lambda number: (None, {"described": True} if number == 1 else {"review": "pass"})
    gh.status_of.return_value = "failure"
    gh.behind_by.return_value = 0
    gh.pr_checks.return_value = {"Quality": "success"}
    gh.sub_issues.return_value = [{"number": 2, "state": "closed"}]
    gh.recently_merged.return_value = []
    gh.parent.return_value = None
    gh.blocked_by.return_value = []
    return gh


class OneTarget(unittest.TestCase):
    """next_step reads one target afresh: it must see it exactly as a tick's snapshot does."""

    def test_a_pull_request_reads_as_in_the_full_snapshot(self):
        full = snapshot.build(github(), CONFIG, frozenset())
        self.assertEqual(snapshot.pull_request(github(), CONFIG, 20), full.pull_requests[0])

    def test_an_epic_reads_as_in_the_full_snapshot(self):
        full = snapshot.build(github(), CONFIG, frozenset())
        self.assertEqual(full.epics[0].pr.number, 30)
        self.assertEqual(snapshot.epic(github(), CONFIG, 1), full.epics[0])


if __name__ == "__main__":
    unittest.main()


class Recording(unittest.TestCase):
    def test_a_snapshot_survives_json_and_decides_the_same(self):
        import json

        from tests.ticketloop.test_decide import CONFIG, epic, pr, snap, ticket
        from ticketloop.decide import candidates
        from ticketloop.model import READY, RUNNING
        from ticketloop.snapshot import from_json, to_json

        original = snap(
            [ticket(10, READY), ticket(11, RUNNING)],
            prs=[
                pr(20, review_state="failure"),
                pr(21, base="develop", checks={"CI": "failure"}, marker={"review": "pass", "finished": True}),
            ],
            epics=[epic()],
            merged=[7],
            jobs=["review.pr5"],
        )
        restored = from_json(json.loads(json.dumps(to_json(original))))
        self.assertEqual(restored, original)
        self.assertEqual(candidates(restored, CONFIG), candidates(original, CONFIG))
