from __future__ import annotations

import dataclasses
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.test_decide import CONFIG
from ticketloop import deploy, tick

OLD, NEW, OTHER = "a" * 40, "b" * 40, "c" * 40
STAGED = "veridu-run:next"


class Server:
    """Answers the commands deploy.step runs; records every one."""

    def __init__(self, *, head=OLD, target=NEW, images=None, changed=(), branch=False, dirty="", unit_active=False, bootstrap=0):
        self.head, self.target = head, target
        self.images = {"veridu-run:test": OLD, **(images or {})}
        # Pairs (base, target) whose DEPLOY_PATHS differ.
        self.changed = set(changed)
        self.branch, self.dirty, self.unit_active, self.bootstrap = branch, dirty, unit_active, bootstrap
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        code, out = 0, ""
        if cmd[:2] == ["systemctl", "--user"] and cmd[2] == "is-active":
            code = 0 if self.unit_active else 3
        elif cmd[0] == "git":
            args = cmd[3:]
            if args[0] == "symbolic-ref":
                code = 0 if self.branch else 1
            elif args[0] == "status":
                out = self.dirty
            elif args[:1] == ["rev-parse"]:
                out = self.head if args[1] == "HEAD" else self.target
            elif args[0] == "diff":
                code = 1 if (args[2], args[3]) in self.changed else 0
        elif cmd[:3] == ["docker", "image", "inspect"]:
            image = cmd[-1]
            code, out = (0, self.images[image]) if image in self.images else (1, "")
        elif cmd[1:4] == ["-m", "ticketloop", "bootstrap"]:
            code = self.bootstrap
        return subprocess.CompletedProcess(cmd, code, out, "")

    def ran(self, *prefix: str) -> bool:
        return any(call[: len(prefix)] == list(prefix) for call in self.calls)

    def ran_git(self, *args: str) -> bool:
        return any(call[0] == "git" and call[3 : 3 + len(args)] == list(args) for call in self.calls)


class DeployStep(unittest.TestCase):
    def step(self, server: Server, *, live=frozenset(), failed: str | None = None, **overrides):
        with tempfile.TemporaryDirectory() as tmp:
            config = dataclasses.replace(CONFIG, state_dir=Path(tmp), logs_dir=Path(tmp), **overrides)
            if failed:
                (Path(tmp) / deploy.FAILED_FILE).write_text(failed)
            with mock.patch.object(deploy, "run", side_effect=server), mock.patch.object(deploy, "log"):
                return deploy.step(config, live)

    def test_nothing_to_do_when_develop_changed_nothing_the_server_runs(self):
        server = Server()
        self.assertFalse(self.step(server))
        self.assertFalse(server.ran("systemd-run"))
        self.assertFalse(server.ran_git("checkout"))

    def test_builds_the_staged_image_in_its_own_unit(self):
        server = Server(changed={(OLD, NEW)})
        self.assertFalse(self.step(server))
        build = next(call for call in server.calls if call[0] == "systemd-run")
        self.assertIn(f"--unit={deploy.UNIT}", build)
        self.assertEqual(build[-3:], ["build-image", "--deploy", NEW])
        self.assertFalse(server.ran_git("checkout"))

    def test_does_not_retry_a_failed_build_of_the_same_commit(self):
        server = Server(changed={(OLD, NEW)})
        self.step(server, failed=NEW)
        self.assertFalse(server.ran("systemd-run"))

    def test_waits_while_the_build_runs(self):
        server = Server(changed={(OLD, NEW)}, unit_active=True)
        self.assertFalse(self.step(server))
        self.assertFalse(server.ran("git"))

    def test_holds_new_jobs_once_the_image_stands_and_jobs_are_live(self):
        server = Server(images={STAGED: NEW}, changed={(OLD, NEW)})
        self.assertTrue(self.step(server, live=frozenset({"review.pr12"})))
        self.assertFalse(server.ran_git("checkout"))
        self.assertFalse(server.ran("docker", "tag"))

    def test_switches_checkout_and_image_together_when_no_job_is_live(self):
        server = Server(images={STAGED: NEW}, changed={(OLD, NEW)})
        self.assertTrue(self.step(server))
        self.assertTrue(server.ran_git("checkout", "--quiet", "--detach", NEW))
        self.assertTrue(server.ran("docker", "tag", STAGED, "veridu-run:test"))
        checkout = next(i for i, c in enumerate(server.calls) if c[0] == "git" and c[3] == "checkout")
        tag = next(i for i, c in enumerate(server.calls) if c[:2] == ["docker", "tag"])
        self.assertLess(checkout, tag)
        self.assertFalse(server.ran("systemctl", "--user", "stop"))

    def test_a_staged_image_stays_good_while_develop_only_moves_elsewhere(self):
        # NEW → OTHER touched nothing the server runs: switch to the staged NEW, no rebuild.
        server = Server(target=OTHER, images={STAGED: NEW}, changed={(OLD, OTHER)})
        self.step(server)
        self.assertFalse(server.ran("systemd-run"))
        self.assertTrue(server.ran_git("checkout", "--quiet", "--detach", NEW))

    def test_a_stale_staged_image_is_rebuilt(self):
        server = Server(target=OTHER, images={STAGED: NEW}, changed={(OLD, OTHER), (NEW, OTHER)})
        self.step(server)
        self.assertTrue(server.ran("systemd-run"))
        self.assertFalse(server.ran_git("checkout"))

    def test_only_the_checkout_follows_a_run_image_that_is_current(self):
        server = Server(images={"veridu-run:test": NEW}, changed={(OLD, NEW)})
        self.step(server)
        self.assertTrue(server.ran_git("checkout", "--quiet", "--detach", NEW))
        self.assertFalse(server.ran("docker", "tag"))

    def test_a_red_bootstrap_pauses_the_loop(self):
        server = Server(images={STAGED: NEW}, changed={(OLD, NEW)}, bootstrap=1)
        self.step(server)
        self.assertTrue(server.ran("systemctl", "--user", "stop", deploy.jobs.TIMER_UNIT))

    def test_never_moves_a_checkout_on_a_branch(self):
        server = Server(images={STAGED: NEW}, changed={(OLD, NEW)}, branch=True)
        self.assertFalse(self.step(server))
        self.assertFalse(server.ran_git("fetch"))

    def test_never_moves_a_checkout_with_local_changes(self):
        server = Server(images={STAGED: NEW}, changed={(OLD, NEW)}, dirty=" M tools/supervisor/supervisor/tick.py")
        self.assertFalse(self.step(server))
        self.assertFalse(server.ran_git("checkout"))

    def test_off_switch(self):
        server = Server(changed={(OLD, NEW)})
        self.assertFalse(self.step(server, auto_deploy=False))
        self.assertEqual(server.calls, [])


class StagedTag(unittest.TestCase):
    def test_replaces_or_adds_the_tag(self):
        self.assertEqual(deploy.staged_tag("veridu-run:latest"), "veridu-run:next")
        self.assertEqual(deploy.staged_tag("veridu-run"), "veridu-run:next")
        self.assertEqual(deploy.staged_tag("registry:5000/veridu-run"), "registry:5000/veridu-run:next")


class TickHoldsJobs(unittest.TestCase):
    def test_a_held_tick_launches_no_job_but_does_the_rest(self):
        actions = [tick.Action("implement", 3), tick.Action("close-merged", 4)]
        with tempfile.TemporaryDirectory() as tmp:
            config = dataclasses.replace(CONFIG, state_dir=Path(tmp))
            with (
                mock.patch.object(tick, "GitHub"),
                mock.patch.object(tick.jobs, "live_jobs", return_value=frozenset({"review.pr12"})),
                mock.patch.object(tick.sandbox, "remove_orphans"),
                mock.patch.object(tick.sandbox, "prewarm"),
                mock.patch.object(tick.snapshot, "build"),
                mock.patch.object(tick, "decide", return_value=actions),
                mock.patch.object(tick.deploy, "step", return_value=True),
                mock.patch.object(tick, "execute") as execute,
                mock.patch.object(tick, "log"),
            ):
                tick.tick(config)
        self.assertEqual([call.args[0].kind for call in execute.call_args_list], ["close-merged"])


if __name__ == "__main__":
    unittest.main()
