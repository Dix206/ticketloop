from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ticketloop import metrics, observe
from ticketloop.model import NEEDS_HUMAN, Issue, PullRequest, Snapshot, Ticket


def ticket(number: int, *labels: str) -> Ticket:
    return Ticket(
        issue=Issue(number=number, title="t", body="", labels=frozenset(labels)),
        contract=None,
        contract_error=None,
        epic_number=None,
        epic_branch=None,
        open_blockers=(),
        has_open_pr=False,
    )


def pull_request(number: int, *labels: str) -> PullRequest:
    return PullRequest(
        number=number,
        head="h",
        base="develop",
        head_sha="abc",
        mergeable_state="clean",
        labels=frozenset(labels),
        auto_merge=False,
        review_state=None,
        issue_number=None,
    )


class MetricsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict("os.environ", {"TICKETLOOP_ROOT": str(self.root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        metrics._current = None

    def enable(self) -> Path:
        directory = self.root / "metrics"
        directory.mkdir()
        return directory


class JobFile(MetricsTest):
    def test_without_the_directory_nothing_is_written(self) -> None:
        observe.emit("job.started", "shop", kind="review", target=7, run_id="r1", job_id="review.pr7", runtime_max_sec=60)
        self.assertFalse((self.root / "metrics").exists())

    def test_follows_the_job_from_start_through_nested_steps_to_its_end(self) -> None:
        directory = self.enable()
        file = directory / "job__shop__implement.issue3.prom"
        observe.emit("job.started", "shop", kind="implement", target=3, run_id="r1", job_id="implement.issue3", runtime_max_sec=5400)
        self.assertIn('ticketloop_job_running{project="shop",kind="implement",target="3",run_id="r1"} 1', file.read_text())
        self.assertIn("ticketloop_job_runtime_max_seconds", file.read_text())

        log_path = self.root / "projects" / "shop" / "logs" / "issue3.r1.log"
        observe.emit("step.started", "shop", path=("implement",), log_path=log_path)
        observe.emit("step.started", "shop", path=("implement", "gate"), log_path=log_path)
        observe.emit("step.started", "shop", path=("implement", "gate", "fix"), log_path=log_path)
        self.assertIn('step="implement › gate › fix",log_key="issue3"', file.read_text())

        observe.emit("step.ended", "shop", path=("implement", "gate", "fix"), outcome="changed", seconds=3, log_path=log_path)
        self.assertIn('step="implement › gate",', file.read_text())

        observe.emit("job.ended", "shop", kind="implement", target=3, run_id="r1", result="green", crashed=False, seconds=9)
        self.assertFalse(file.exists())

    def test_timestamps_keep_every_digit(self) -> None:
        self.assertEqual(metrics.sample("m", {}, 1792510862), "m 1792510862")
        self.assertEqual(metrics.sample("m", {}, 0.25), "m 0.25")

    def test_labels_are_escaped(self) -> None:
        self.assertEqual(metrics.sample("m", {"a": 'x"y\\z\nw'}, 1), 'm{a="x\\"y\\\\z\\nw"} 1')


class TickFile(MetricsTest):
    def test_writes_slots_pauses_and_items_waiting_for_a_human(self) -> None:
        directory = self.enable()
        snap = Snapshot(
            tickets=(ticket(4, NEEDS_HUMAN), ticket(5)),
            pull_requests=(pull_request(9, NEEDS_HUMAN),),
            epics=(),
            merged_open_issues=(),
            live_jobs=frozenset(),
        )
        with mock.patch.object(metrics, "firewall_active", return_value=True):
            metrics.write_tick(
                projects=[metrics.ProjectState("shop", "o/shop", snapshot=snap), metrics.ProjectState("blog", "", paused=True)],
                slots=3,
                live={"shop": frozenset({"review.pr9"})},
                pauses={"opus": 2000.0},
                now=1000.0,
            )
        text = (directory / "tick.prom").read_text()
        self.assertIn("ticketloop_tick_last_success_timestamp_seconds 1000", text)
        self.assertIn("ticketloop_slots_total 3", text)
        self.assertIn("ticketloop_slots_used 1", text)
        self.assertIn('ticketloop_needs_human{project="shop",repo="o/shop",kind="ticket",item="4"} 1', text)
        self.assertIn('ticketloop_needs_human{project="shop",repo="o/shop",kind="pr",item="9"} 1', text)
        self.assertNotIn('item="5"', text)
        self.assertIn('ticketloop_project_info{project="blog",repo="",paused="1"} 1', text)
        self.assertIn('ticketloop_model_paused_until_timestamp_seconds{model="opus"} 2000', text)
        self.assertIn("ticketloop_runs_firewall_active 1", text)

    def test_removes_the_files_of_jobs_that_are_no_longer_live(self) -> None:
        directory = self.enable()
        for name in ("job__shop__review.pr9.prom", "job__shop__implement.issue3.prom", "job__my__shop__x.pr1.prom"):
            (directory / name).write_text("")
        metrics.remove_stale_jobs(directory, {"shop": frozenset({"review.pr9"})})
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["job__shop__review.pr9.prom"])


if __name__ == "__main__":
    unittest.main()
