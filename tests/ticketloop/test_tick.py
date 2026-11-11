from __future__ import annotations

import dataclasses
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.fixtures import CONFIG
from ticketloop import jobs, pool, tick
from ticketloop.config import CoreConfig
from ticketloop.model import Action
from ticketloop.project import Models, ProjectSpec


def core_config(root: Path, *, slots: int = 1) -> CoreConfig:
    return CoreConfig(
        root=root,
        slots=slots,
        run_runtime="sysbox-runc",
        run_network="ticketloop-runs",
        run_dns=("1.1.1.1",),
        run_env_file=root / "run.env",
        run_opencode_auth=root / "auth.json",
        grafana_url="",
        prewarm=True,
        auto_deploy=True,
        rate_limit_pause_sec=600,
        image_build_args=(),
    )


SPEC = ProjectSpec(apps=(), models=Models(implementer="impl-model", reviewer="review-model", resolver="resolve-model", fixer="fix-model"))


def project_config(name: str) -> object:
    return dataclasses.replace(CONFIG, project=name, repo=f"o/{name}", spec=SPEC)


class FollowUp(unittest.TestCase):
    def test_starts_a_tick_unit_that_knows_the_finished_job(self):
        with mock.patch.object(jobs, "run") as run:
            run.return_value.returncode = 0
            jobs.follow_up("shop", "review.pr12")
        self.assertEqual(run.call_args_list[0].args[0][-1], jobs.TIMER_UNIT)
        cmd = run.call_args.args[0]
        self.assertIn("--unit=ticketloop-tick-after-shop-review.pr12", cmd)
        self.assertEqual(cmd[-3:], ["tick", "--finished", "shop:review.pr12"])
        # Not a job unit: live_jobs() must not count it, and it gets no job runtime limit.
        self.assertFalse(any(part.startswith(f"--unit={jobs.JOB_PREFIX}") for part in cmd))
        self.assertFalse(any("RuntimeMaxSec" in part for part in cmd))

    def test_a_paused_loop_stays_paused(self):
        with mock.patch.object(jobs, "run") as run, mock.patch.object(jobs, "log"):
            run.return_value.returncode = 3
            jobs.follow_up("shop", "review.pr12")
        run.assert_called_once()

    def test_never_fails_the_job(self):
        with mock.patch.object(jobs, "run", side_effect=FileNotFoundError("systemd-run")), mock.patch.object(jobs, "log") as log:
            jobs.follow_up("shop", "review.pr12")
        self.assertIn("follow-up tick not started", log.call_args.args[0])


class BackMerge(unittest.TestCase):
    def run_back_merge(self, *, open_pr: int | None = None):
        github = mock.Mock()
        github.find_pull_request.return_value = open_pr
        github.create_pull_request.return_value = 40
        config = dataclasses.replace(CONFIG, hotfix_bases=("main",))
        with (
            mock.patch.object(tick.workspace, "fetch"),
            mock.patch.object(tick.workspace, "rev", return_value="m" * 40),
            mock.patch.object(tick, "log"),
        ):
            tick._back_merge(Action("back-merge", 7, extra={"base": "main", "pr": 20}), github, config, mock.Mock())
        return github, github.force_branch

    def test_the_hotfix_base_goes_into_the_integration_branch_from_the_supervisors_own_branch(self):
        github, force = self.run_back_merge()
        force.assert_called_once_with("backmerge/main-20", "m" * 40)
        github.create_pull_request.assert_called_once()
        self.assertEqual(github.create_pull_request.call_args.kwargs["base"], "develop")
        self.assertEqual(github.create_pull_request.call_args.kwargs["head"], "backmerge/main-20")
        github.comment.assert_called_with(7, mock.ANY)
        github.close_issue.assert_called_once()

    def test_an_open_back_merge_pr_is_not_opened_again(self):
        github, force = self.run_back_merge(open_pr=40)
        force.assert_not_called()
        github.create_pull_request.assert_not_called()
        github.close_issue.assert_called_once()


class Units(unittest.TestCase):
    def test_a_job_unit_names_its_project(self):
        config = project_config("shop")
        with mock.patch.object(jobs, "run") as run, mock.patch.object(jobs, "log"):
            jobs.launch(Action("review", 12), config)
        cmd = run.call_args.args[0]
        self.assertIn("--unit=ticketloop-job-shop-review.pr12", cmd)
        self.assertEqual(cmd[cmd.index("job") : cmd.index("job") + 5], ["job", "--project", "shop", "review", "12"])

    def test_live_jobs_are_those_of_one_project(self):
        listing = "ticketloop-job-shop-review.pr12.service loaded active running x\nticketloop-job-shopping-implement.issue3.service loaded active running y\n"
        with mock.patch.object(jobs, "run") as run:
            run.return_value.stdout = listing
            self.assertEqual(jobs.live_jobs("shop"), frozenset({"review.pr12"}))


class WaitUntilGone(unittest.TestCase):
    def test_returns_once_the_unit_has_ended(self):
        with (
            mock.patch.object(jobs, "live_jobs", side_effect=[frozenset({"review.pr12"}), frozenset({"review.pr12"}), frozenset()]),
            mock.patch.object(jobs.time, "sleep") as sleep,
        ):
            self.assertTrue(jobs.wait_until_gone("shop", "review.pr12"))
        self.assertEqual(sleep.call_count, 2)

    def test_gives_up_after_the_timeout(self):
        with (
            mock.patch.object(jobs, "live_jobs", return_value=frozenset({"review.pr12"})),
            mock.patch.object(jobs.time, "sleep"),
        ):
            self.assertFalse(jobs.wait_until_gone("shop", "review.pr12", timeout_sec=0))


class Harness:
    """run_tick with GitHub, systemd, Docker and deploy faked; `wants` per project: (actions, in_flight, new)."""

    def __init__(self, test: unittest.TestCase, *, slots: int = 1, live=None, held=frozenset(), paused=()):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.core = core_config(Path(tmp.name), slots=slots)
        if paused:
            pool.pause(self.core.state_dir, paused, seconds=600)
        self.live = live or {}
        self.held = held
        self.test = test

    def run(self, wants: dict[str, tuple[list[Action], list[Action], list[Action]]], *, dry_run=False):
        configs = [project_config(name) for name in wants]

        def candidates(snap, config):
            return [list(part) for part in wants[config.project]]

        with (
            mock.patch.object(tick, "GitHub"),
            mock.patch.object(tick.jobs, "live_jobs", side_effect=lambda name: frozenset(self.live.get(name, ()))),
            mock.patch.object(tick.sandbox, "remove_orphans"),
            mock.patch.object(tick.sandbox, "prewarm") as prewarm,
            mock.patch.object(tick.sandbox, "discard_warm") as discard,
            mock.patch.object(tick.deploy, "step", return_value=self.held),
            mock.patch.object(tick.snapshot, "build"),
            mock.patch.object(tick, "candidates", side_effect=candidates),
            mock.patch.object(tick, "execute") as execute,
            mock.patch.object(tick, "log"),
        ):
            done = tick.run_tick(self.core, configs, dry_run=dry_run)
        self.executed = [(call.args[2].project, call.args[0].kind, call.args[0].target) for call in execute.call_args_list]
        self.prewarmed = sorted(call.args[0].project for call in prewarm.call_args_list)
        self.discarded = sorted(call.args[0].project for call in discard.call_args_list)
        return done


class RunTick(unittest.TestCase):
    def test_in_flight_work_of_any_project_comes_before_new_tickets(self):
        harness = Harness(self, slots=1)
        harness.run({"a": ([], [], [Action("implement-issue", 1)]), "b": ([], [Action("review", 20)], [])})
        self.assertEqual(harness.executed, [("b", "review", 20)])

    def test_jobs_of_every_project_take_from_the_same_slots(self):
        harness = Harness(self, slots=2, live={"a": {"review.pr5"}})
        harness.run({"a": ([], [], [Action("implement-issue", 1)]), "b": ([], [], [Action("implement-issue", 2)])})
        self.assertEqual(len(harness.executed), 1)

    def test_new_tickets_go_round_robin(self):
        harness = Harness(self, slots=1)
        wants = {"a": ([], [], [Action("implement-issue", 1)]), "b": ([], [], [Action("implement-issue", 2)])}
        harness.run(wants)
        first = harness.executed
        harness.run(wants)
        self.assertNotEqual(first, harness.executed)

    def test_non_job_actions_run_without_a_slot(self):
        harness = Harness(self, slots=0)
        harness.run({"a": ([Action("close-issue", 4)], [], [Action("implement-issue", 1)])})
        self.assertEqual(harness.executed, [("a", "close-issue", 4)])

    def test_a_project_held_for_deploy_starts_no_job_but_does_the_rest(self):
        harness = Harness(self, slots=2, held=frozenset({"a"}))
        harness.run({"a": ([Action("close-issue", 4)], [Action("review", 20)], []), "b": ([], [], [Action("implement-issue", 2)])})
        self.assertEqual(harness.executed, [("a", "close-issue", 4), ("b", "implement-issue", 2)])

    def test_a_job_that_needs_a_paused_model_waits(self):
        harness = Harness(self, slots=2, paused=("impl-model",))
        harness.run({"a": ([], [Action("review", 20)], [Action("implement-issue", 1)])})
        self.assertEqual(harness.executed, [("a", "review", 20)])

    def test_a_project_without_work_keeps_no_warm_container(self):
        harness = Harness(self, slots=1)
        harness.run({"a": ([], [], [Action("implement-issue", 1)]), "b": ([], [], [])})
        self.assertEqual(harness.prewarmed, ["a"])
        self.assertEqual(harness.discarded, ["b"])

    def test_dry_run_changes_nothing(self):
        harness = Harness(self, slots=1)
        done = harness.run({"a": ([], [], [Action("implement-issue", 1)])}, dry_run=True)
        self.assertEqual(harness.executed, [])
        self.assertEqual([action.kind for action in done["a"]], ["implement-issue"])
        self.assertFalse((harness.core.state_dir / pool.POOL_FILE).exists())


class FinishedJob(unittest.TestCase):
    def run_tick(self, *, finished, gone=True):
        with tempfile.TemporaryDirectory() as tmp:
            core = core_config(Path(tmp))
            with (
                mock.patch.object(tick.projects, "load_all", return_value=([], [])),
                mock.patch.object(tick, "run_tick", return_value={}) as run_tick,
                mock.patch.object(tick.jobs, "wait_until_gone", return_value=gone) as wait,
                mock.patch.object(tick, "log"),
            ):
                tick.tick(core, finished=finished)
        return [c.args for c in wait.call_args_list], run_tick

    def test_a_follow_up_waits_for_the_finished_unit_of_its_project(self):
        waited, run_tick = self.run_tick(finished="shop:review.pr12")
        self.assertEqual(waited, [("shop", "review.pr12")])
        run_tick.assert_called_once()

    def test_a_timer_tick_waits_for_nothing(self):
        waited, _ = self.run_tick(finished=None)
        self.assertEqual(waited, [])

    def test_a_follow_up_waits_for_a_running_tick_instead_of_skipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(tick.fcntl, "flock") as flock:
                with tick.tick_lock(Path(tmp), wait=True):
                    pass
                with tick.tick_lock(Path(tmp)):
                    pass
        waiting, skipping = (c.args[1] for c in flock.call_args_list)
        self.assertFalse(waiting & tick.fcntl.LOCK_NB)
        self.assertTrue(skipping & tick.fcntl.LOCK_NB)

    def test_a_project_that_does_not_load_is_paused_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            core = core_config(Path(tmp))
            good = project_config("a")
            problem = tick.projects.Problem("b", "apps: at least one app")
            with (
                mock.patch.object(tick.projects, "load_all", return_value=([good], [problem])),
                mock.patch.object(tick, "run_tick", return_value={}) as run_tick,
                mock.patch.object(tick, "log") as log,
            ):
                tick.tick(core)
        self.assertEqual(run_tick.call_args.args[1], [good])
        self.assertIn("project b paused", log.call_args_list[0].args[0])


if __name__ == "__main__":
    unittest.main()
