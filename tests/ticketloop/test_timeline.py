from __future__ import annotations

import unittest
from unittest import mock

from ticketloop import marker, timeline

GATE = {
    "agent_sec": 600,
    "gate": {
        "rounds": [
            {
                "round": 0,
                "check_sec": 252,
                "red": 3,
                "flaky": 1,
                "steps": [{"step": "static-backend", "sec": 40}, {"step": "tests-backend", "sec": 212}],
            },
            {"round": 1, "fix_sec": 570, "check_sec": 125, "red": 0, "flaky": 0, "steps": [{"step": "tests-backend", "sec": 125}]},
        ],
        "flaky": [],
    },
}


def implement_entry() -> dict:
    run = timeline.run_record(step="implement", seconds=1500.4, ok=True, kind="", extra=GATE)
    return timeline.entry(kind="implement", started=1_760_000_000, ended=1_760_001_520, result="✅ Gate grün, PR #9", runs=[run])


class RunRecord(unittest.TestCase):
    def test_keeps_rounds_steps_and_agent_time(self):
        run = timeline.run_record(step="implement", seconds=1500.4, ok=True, kind="", extra=GATE)
        self.assertEqual(run["sec"], 1500)
        self.assertEqual(run["agent_sec"], 600)
        self.assertEqual(run["rounds"][0]["steps"], [{"step": "static-backend", "sec": 40}, {"step": "tests-backend", "sec": 212}])

    def test_untrusted_shapes_are_dropped(self):
        for extra in ({}, {"gate": "x"}, {"gate": {"rounds": ["x", 3]}}, {"agent_sec": "1"}):
            with self.subTest(extra=extra):
                run = timeline.run_record(step="review", seconds=5, ok=True, kind="", extra=extra)
                self.assertNotIn("rounds", run)
                self.assertNotIn("agent_sec", run)

    def test_container_timing_is_kept(self):
        extra = {"agent_sec": 600, "prepare_sec": {"clone": 4.4, "install": 95}}
        run = timeline.run_record(step="implement", seconds=900, ok=True, kind="", extra=extra, ready_sec=2.6, container="warm")
        self.assertEqual((run["ready_sec"], run["container"]), (3, "warm"))
        self.assertEqual(run["prepare_sec"], {"clone": 4, "install": 95})

    def test_untrusted_prepare_times_are_dropped(self):
        for prepare in ("x", {"clone": "4"}, {"other": 3}):
            with self.subTest(prepare=prepare):
                run = timeline.run_record(step="review", seconds=5, ok=True, kind="", extra={"prepare_sec": prepare})
                self.assertNotIn("prepare_sec", run)
                self.assertNotIn("ready_sec", run)
                self.assertNotIn("container", run)


class Render(unittest.TestCase):
    def test_ticket_table_with_gate_details(self):
        text = timeline.render_ticket(7, [implement_entry()])
        self.assertTrue(text.startswith(timeline.TAG))
        self.assertIn("| 1 | Implementierung |", text)
        self.assertIn("| 25:20 | ✅ Gate grün, PR #9 |", text)
        self.assertIn("**Gesamt: 25:20**", text)
        self.assertIn("`implement` 25:00, davon Agent 10:00", text)
        self.assertIn("| 0 (Prüfdurchgang) | – | 4:12 | 3 | 1 | static-backend 0:40 · tests-backend 3:32 |", text)
        self.assertIn("| 1 | 9:30 | 2:05 | 0 | 0 | tests-backend 2:05 |", text)

    def test_wait_before_a_job_is_the_gap_to_the_one_before(self):
        review = timeline.entry(kind="review", started=1_760_001_820, ended=1_760_002_000, result="✅", runs=[])
        text = timeline.render_ticket(7, [implement_entry(), review])
        self.assertIn("| – | 25:20 | ✅ Gate grün, PR #9 |", text)
        self.assertIn("| 5:00 | 3:00 | ✅ |", text)
        # Waiting never counts towards the total.
        self.assertIn("**Gesamt: 28:20**", text)

    def test_container_times_per_run(self):
        cold = timeline.run_record(
            step="implement",
            seconds=900,
            ok=True,
            kind="",
            extra={"agent_sec": 600, "prepare_sec": {"clone": 4, "install": 95}},
            ready_sec=190,
            container="kalt",
        )
        warm = timeline.run_record(
            step="review", seconds=300, ok=True, kind="", extra={"prepare_sec": {"clone": 3}}, ready_sec=2, container="warm"
        )
        sync = timeline.run_record(step="sync", seconds=20, ok=True, kind="", extra={}, ready_sec=190, container="kalt")
        inherited = timeline.run_record(step="implement", seconds=900, ok=True, kind="", extra={}, container="geerbt")
        entries = [
            timeline.entry(kind="implement", started=0, ended=900, result="✅", runs=[cold]),
            timeline.entry(kind="implement", started=2000, ended=3000, result="✅", runs=[sync, inherited]),
            timeline.entry(kind="review", started=1000, ended=1300, result="✅", runs=[warm]),
        ]
        text = timeline.render_ticket(7, entries)
        self.assertIn("<summary>Container-Zeiten je Lauf</summary>", text)
        self.assertIn("| 1 | `implement` | kalt | 3:10 | 0:04 | 1:35 | 10:00 | 15:00 |", text)
        self.assertIn("| 2 | `sync` | kalt | 3:10 | – | – | – | 0:20 |", text)
        self.assertIn("| 2 | `implement` | geerbt | – | – | – | – | 15:00 |", text)
        self.assertIn("| 3 | `review` | warm | 0:02 | 0:03 | – | – | 5:00 |", text)

    def test_no_container_block_for_runs_recorded_before_it_existed(self):
        self.assertNotIn("Container-Zeiten", timeline.render_ticket(7, [implement_entry()]))

    def test_pipes_in_results_do_not_break_the_table(self):
        item = timeline.entry(kind="review", started=0, ended=10, result="a | b", runs=[])
        self.assertIn("a \\| b", timeline.render_ticket(1, [item]))

    def test_epic_sums_sub_tickets_and_lists_its_own_jobs(self):
        subs = [
            {"number": 2, "title": "A", "state": "closed", "timeline": [implement_entry()]},
            {"number": 3, "title": "B", "state": "open", "timeline": []},
        ]
        live = timeline.entry(kind="live-verify", started=0, ended=3600, result="✅ `PASS`", runs=[])
        text = timeline.render_epic(1, subs, [live])
        self.assertIn("| #2 | A | 1 | 1 | 25:20 | ✅ erledigt |", text)
        self.assertIn("| #3 | B | 0 | 0 | – | offen |", text)
        self.assertIn("| 1 | Live-Verifikation |", text)
        self.assertIn("**Gesamt: 1:25:20** (Sub-Tickets 25:20, Epic-Abschluss 1:00:00", text)

    def test_default_result(self):
        self.assertEqual(timeline.default_result([], crashed=True), "💥 abgestürzt")
        self.assertEqual(timeline.default_result([{"ok": False, "kind": "timeout"}], crashed=False), "❌ `timeout`")
        self.assertEqual(timeline.default_result([{"ok": True}], crashed=False), "✅")


class Record(unittest.TestCase):
    def github(self, *, head="task/7-x", parent=None):
        github = mock.Mock()
        github.pull_request.return_value = {"head": {"ref": head}}
        github.read_marker.return_value = (None, {"timeline": []})
        github.parent.return_value = parent
        github.sub_issues.return_value = []
        return github

    def test_pr_jobs_belong_to_the_ticket_and_refresh_its_epic(self):
        github = self.github(parent={"number": 1})
        timeline.record(github, kind="review", target=20, item={"job": "review"})
        github.update_marker.assert_called_once_with(7, timeline=[{"job": "review"}])
        owners = [c.args[0] for c in github.upsert_tagged_comment.call_args_list]
        self.assertEqual(owners, [7, 1])

    def test_a_pr_without_ticket_keeps_its_own_entries(self):
        github = self.github(head="hotfix")
        timeline.record(github, kind="pr-fix", target=20, item={"job": "pr-fix"})
        github.update_marker.assert_called_once_with(20, timeline=[{"job": "pr-fix"}])

    def test_epic_jobs_go_to_the_epic(self):
        github = self.github()
        timeline.record(github, kind="live-verify", target=1, item={"job": "live-verify"})
        github.update_marker.assert_called_once_with(1, timeline=[{"job": "live-verify"}])
        self.assertEqual([c.args[0] for c in github.upsert_tagged_comment.call_args_list], [1])

    def test_a_failing_report_never_fails_the_job(self):
        github = self.github()
        github.read_marker.side_effect = RuntimeError("api down")
        with mock.patch.object(timeline, "log"):
            timeline.record(github, kind="implement", target=7, item={})


class MarkerSummary(unittest.TestCase):
    def test_the_timeline_is_counted_not_repeated(self):
        text = marker.summarize({"timeline": [implement_entry(), implement_entry()], "restarts": 1})
        self.assertIn("- `timeline`: 2 Einträge", text)
        self.assertNotIn("Implementierung", text)


if __name__ == "__main__":
    unittest.main()
