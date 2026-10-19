from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from tests.ticketloop.test_decide import CONFIG
from ticketloop import jobs, tick
from ticketloop.model import Action


class FollowUp(unittest.TestCase):
    def test_starts_a_tick_unit_that_knows_the_finished_job(self):
        with mock.patch.object(jobs, "run") as run:
            run.return_value.returncode = 0
            jobs.follow_up("review.pr12")
        self.assertEqual(run.call_args_list[0].args[0][-1], jobs.TIMER_UNIT)
        cmd = run.call_args.args[0]
        self.assertIn("--unit=veridu-tick-after-review.pr12", cmd)
        self.assertEqual(cmd[-3:], ["tick", "--finished", "review.pr12"])
        # Not a job unit: live_jobs() must not count it, and it gets no job runtime limit.
        self.assertFalse(any(part.startswith(f"--unit={jobs.UNIT_PREFIX}") for part in cmd))
        self.assertFalse(any("RuntimeMaxSec" in part for part in cmd))

    def test_a_paused_loop_stays_paused(self):
        with mock.patch.object(jobs, "run") as run, mock.patch.object(jobs, "log"):
            run.return_value.returncode = 3
            jobs.follow_up("review.pr12")
        run.assert_called_once()

    def test_never_fails_the_job(self):
        with mock.patch.object(jobs, "run", side_effect=FileNotFoundError("systemd-run")), mock.patch.object(jobs, "log") as log:
            jobs.follow_up("review.pr12")
        self.assertIn("follow-up tick not started", log.call_args.args[0])


class WaitUntilGone(unittest.TestCase):
    def test_returns_once_the_unit_has_ended(self):
        with (
            mock.patch.object(jobs, "live_jobs", side_effect=[frozenset({"review.pr12"}), frozenset({"review.pr12"}), frozenset()]),
            mock.patch.object(jobs.time, "sleep") as sleep,
        ):
            self.assertTrue(jobs.wait_until_gone("review.pr12"))
        self.assertEqual(sleep.call_count, 2)

    def test_gives_up_after_the_timeout(self):
        with (
            mock.patch.object(jobs, "live_jobs", return_value=frozenset({"review.pr12"})),
            mock.patch.object(jobs.time, "sleep"),
        ):
            self.assertFalse(jobs.wait_until_gone("review.pr12", timeout_sec=0))


class FinishedJob(unittest.TestCase):
    def run_tick(self, *, finished, gone=True):
        seen = {}

        def build(github, config, live):
            seen["live"] = live
            return mock.Mock()

        with tempfile.TemporaryDirectory() as tmp:
            config = dataclasses.replace(CONFIG, state_dir=Path(tmp))
            with (
                mock.patch.dict(tick.coordination.os.environ, {"AGENT_LOOP_DIR": str(Path(tmp) / "pool")}),
                mock.patch.object(tick, "GitHub"),
                mock.patch.object(tick.jobs, "live_jobs", return_value=frozenset({"review.pr12", "implement.issue3"})),
                mock.patch.object(tick.sandbox, "remove_orphans"),
                mock.patch.object(tick.sandbox, "prewarm"),
                mock.patch.object(tick.deploy, "step", return_value=False),
                mock.patch.object(tick.snapshot, "build", side_effect=build),
                mock.patch.object(tick, "decide", return_value=[]),
                mock.patch.object(tick, "in_flight_jobs", return_value=[]),
                mock.patch.object(tick.jobs, "wait_until_gone", return_value=gone) as wait,
            ):
                tick.tick(config, finished=finished)
        seen["waited"] = [c.args[0] for c in wait.call_args_list]
        return seen

    def test_a_follow_up_waits_for_the_finished_unit_then_reads_live_jobs_as_they_are(self):
        seen = self.run_tick(finished="review.pr12")
        self.assertEqual(seen["waited"], ["review.pr12"])
        # No subtraction: once the unit is gone, live_jobs() no longer lists it by itself.
        self.assertEqual(seen["live"], frozenset({"review.pr12", "implement.issue3"}))

    def test_a_timer_tick_waits_for_nothing(self):
        seen = self.run_tick(finished=None)
        self.assertEqual(seen["waited"], [])
        self.assertEqual(seen["live"], frozenset({"review.pr12", "implement.issue3"}))

    def test_a_follow_up_waits_for_a_running_tick_instead_of_skipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = dataclasses.replace(CONFIG, state_dir=Path(tmp))
            with mock.patch.object(tick.fcntl, "flock") as flock:
                with tick.tick_lock(config, wait=True):
                    pass
                with tick.tick_lock(config):
                    pass
        waiting, skipping = (c.args[1] for c in flock.call_args_list)
        self.assertFalse(waiting & tick.fcntl.LOCK_NB)
        self.assertTrue(skipping & tick.fcntl.LOCK_NB)



class SlotPool(unittest.TestCase):
    def run_tick(self, pool_dir: Path, *, actions, in_flight, hold=False):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        config = dataclasses.replace(CONFIG, state_dir=Path(state.name))
        with (
            mock.patch.dict(tick.coordination.os.environ, {"AGENT_LOOP_DIR": str(pool_dir)}),
            mock.patch.object(tick, "GitHub"),
            mock.patch.object(tick.jobs, "live_jobs", return_value=frozenset()),
            mock.patch.object(tick.sandbox, "remove_orphans"),
            mock.patch.object(tick.sandbox, "prewarm"),
            mock.patch.object(tick.deploy, "step", return_value=hold),
            mock.patch.object(tick.snapshot, "build"),
            mock.patch.object(tick, "decide", return_value=actions) as decide,
            mock.patch.object(tick, "in_flight_jobs", return_value=in_flight),
            mock.patch.object(tick, "execute") as execute,
            mock.patch.object(tick.time, "time", return_value=1000.0),
        ):
            tick.tick(config)
        return decide, execute

    def demand(self, pool_dir: Path) -> dict:
        return json.loads((pool_dir / "demand" / tick.jobs.PROJECT).read_text())

    def test_decides_with_the_pool_and_records_what_it_could_not_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            pool_dir.mkdir()
            (pool_dir / "shared.env").write_text("AGENT_GLOBAL_SLOTS=1\n")
            review, fix = Action("review", 20), Action("pr-fix", 21)
            decide, execute = self.run_tick(pool_dir, actions=[review], in_flight=[review, fix])
            self.assertEqual(decide.call_args.args[2].slots, 1)
            execute.assert_called_once()
            self.assertEqual(self.demand(pool_dir), {"v": 1, "written": 1000.0, "in_flight": 1, "since": 1000.0})

    def test_held_for_deploy_it_claims_no_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            review = Action("review", 20)
            _, execute = self.run_tick(pool_dir, actions=[review], in_flight=[review], hold=True)
            execute.assert_not_called()
            self.assertEqual(self.demand(pool_dir)["in_flight"], 0)

    def test_skips_when_another_project_keeps_the_pool_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = dataclasses.replace(CONFIG, state_dir=Path(tmp))

            @contextmanager
            def busy(_base):
                yield False

            with (
                mock.patch.object(tick.coordination, "lock", busy),
                mock.patch.object(tick.snapshot, "build") as build,
            ):
                self.assertEqual(tick.tick(config), [])
            build.assert_not_called()

    def test_without_a_usable_pool_directory_it_ticks_on_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("")
            review = Action("review", 20)
            decide, execute = self.run_tick(blocker / "pool", actions=[review], in_flight=[review])
            self.assertEqual(decide.call_args.args[2].slots, 1)
            execute.assert_called_once()


if __name__ == "__main__":
    unittest.main()
