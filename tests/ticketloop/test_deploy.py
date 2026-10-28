from __future__ import annotations

import dataclasses
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.fixtures import CONFIG
from tests.ticketloop.test_tick import SPEC, core_config
from ticketloop import deploy

OLD, NEW, OTHER = "a" * 40, "b" * 40, "c" * 40
P_OLD, P_NEW = "d" * 40, "e" * 40
BASE, BASE_NEXT = f"{deploy.BASE_IMAGE}:latest", f"{deploy.BASE_IMAGE}:next"


class Server:
    """Answers the commands deploy.step runs; records every one.

    `images`: image → {label: commit}. `core_changed`: (from, to) core commit pairs whose
    BASE_PATHS differ. `project_changed`: (from, to) project commit pairs whose image inputs differ.
    """

    def __init__(
        self,
        *,
        head=OLD,
        target=NEW,
        images=None,
        core_changed=(),
        project_changed=(),
        branch=False,
        dirty="",
        unit_active=False,
        bootstrap=0,
        uv=0,
    ):
        self.head, self.target = head, target
        self.images = images or {}
        self.core_changed, self.project_changed = set(core_changed), set(project_changed)
        self.branch, self.dirty, self.unit_active, self.bootstrap = branch, dirty, unit_active, bootstrap
        self.uv = uv
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        code, out = 0, ""
        if cmd[:2] == ["systemctl", "--user"] and cmd[2] == "is-active":
            code = 0 if self.unit_active else 3
        elif cmd[0] == "git" and cmd[2] == str(deploy.CHECKOUT_DIR):
            args = cmd[3:]
            if args[0] == "symbolic-ref":
                code = 0 if self.branch else 1
            elif args[0] == "status":
                out = self.dirty
            elif args[:1] == ["rev-parse"]:
                out = self.head if args[1] == "HEAD" else self.target
            elif args[0] == "diff":
                code = 1 if (args[2], args[3]) in self.core_changed else 0
        elif cmd[0] == "git":
            if cmd[3] == "diff":
                code = 1 if (cmd[5], cmd[6]) in self.project_changed else 0
        elif cmd[:3] == ["docker", "image", "inspect"]:
            label = re.search(r'Labels "([^"]+)"', cmd[4]).group(1)
            value = self.images.get(cmd[-1], {}).get(label)
            code, out = (0, value) if value else (1, "")
        elif cmd[1:4] == ["-m", "ticketloop", "bootstrap"]:
            code = self.bootstrap
        elif cmd[0] == "uv":
            code = self.uv
        return subprocess.CompletedProcess(cmd, code, out, "")

    def ran(self, *prefix: str) -> bool:
        return any(call[: len(prefix)] == list(prefix) for call in self.calls)

    def ran_git(self, *args: str) -> bool:
        return any(
            call[0] == "git" and call[2] == str(deploy.CHECKOUT_DIR) and call[3 : 3 + len(args)] == list(args) for call in self.calls
        )

    def build_args(self) -> list[str]:
        call = next(call for call in self.calls if call[0] == "systemd-run")
        self.unit = next(part for part in call if part.startswith("--unit="))
        return call[call.index("build-image") :]


def current_images(core=OLD, project=P_OLD) -> dict:
    return {
        BASE: {deploy.CORE_LABEL: core},
        deploy.project_image("shop"): {deploy.CORE_LABEL: core, deploy.PROJECT_LABEL: project},
    }


class DeployStep(unittest.TestCase):
    def step(self, server: Server, *, live=None, failed: str | None = None, project_target=P_OLD, auto_deploy=True):
        with tempfile.TemporaryDirectory() as tmp:
            core = dataclasses.replace(core_config(Path(tmp)), auto_deploy=auto_deploy)
            core.state_dir.mkdir(parents=True)
            config = dataclasses.replace(CONFIG, project="shop", repo_dir=Path(tmp) / "repo", spec=SPEC)
            if failed:
                (core.state_dir / deploy.FAILED_FILE).write_text(failed)
            with (
                mock.patch.object(deploy, "run", side_effect=server),
                mock.patch.object(deploy.workspace, "rev", return_value=project_target),
                mock.patch.object(deploy, "log"),
            ):
                return deploy.step(core, [config], live or {})

    def test_nothing_to_do_when_nothing_moved(self):
        server = Server(head=NEW, target=NEW, images=current_images(core=NEW))
        self.assertEqual(self.step(server), frozenset())
        self.assertFalse(server.ran("systemd-run"))
        self.assertFalse(server.ran_git("checkout"))

    def test_a_core_change_outside_the_base_image_only_moves_the_checkout(self):
        server = Server(images=current_images())
        self.assertEqual(self.step(server), frozenset({"shop"}))
        self.assertFalse(server.ran("systemd-run"))
        self.assertTrue(server.ran_git("checkout", "--quiet", "--detach", NEW))
        self.assertFalse(server.ran("docker", "tag"))

    def test_a_base_change_builds_the_base_and_every_project_image_in_one_unit(self):
        server = Server(images=current_images(), core_changed={(OLD, NEW)})
        self.assertEqual(self.step(server), frozenset())
        self.assertEqual(server.build_args(), ["build-image", "--deploy-core", NEW, "--with-base", f"--deploy-project=shop={P_OLD}"])
        self.assertEqual(server.unit, f"--unit={deploy.UNIT}")
        self.assertFalse(server.ran_git("checkout"))

    def test_a_project_change_builds_only_that_project(self):
        server = Server(head=NEW, target=NEW, images=current_images(core=NEW), project_changed={(P_OLD, P_NEW)})
        self.step(server, project_target=P_NEW)
        self.assertEqual(server.build_args(), ["build-image", "--deploy-core", NEW, f"--deploy-project=shop={P_NEW}"])

    def test_does_not_retry_a_failed_build_of_the_same_plan(self):
        server = Server(images=current_images(), core_changed={(OLD, NEW)})
        plan = deploy.Plan(core=NEW, base=True, projects={"shop": P_OLD})
        self.step(server, failed=plan.key())
        self.assertFalse(server.ran("systemd-run"))

    def test_waits_while_the_build_runs(self):
        server = Server(images=current_images(), core_changed={(OLD, NEW)}, unit_active=True)
        self.assertEqual(self.step(server), frozenset())
        self.assertFalse(server.ran("git"))

    def staged(self) -> dict:
        return {
            **current_images(),
            BASE_NEXT: {deploy.CORE_LABEL: NEW},
            deploy.project_image("shop", "next"): {deploy.CORE_LABEL: NEW, deploy.PROJECT_LABEL: P_OLD},
        }

    def test_holds_new_jobs_once_the_images_stand_and_jobs_are_live(self):
        server = Server(images=self.staged(), core_changed={(OLD, NEW)})
        self.assertEqual(self.step(server, live={"shop": frozenset({"review.pr12"})}), frozenset({"shop"}))
        self.assertFalse(server.ran_git("checkout"))
        self.assertFalse(server.ran("docker", "tag"))

    def test_switches_checkout_and_images_together_when_no_job_is_live(self):
        server = Server(images=self.staged(), core_changed={(OLD, NEW)})
        self.step(server)
        self.assertTrue(server.ran_git("checkout", "--quiet", "--detach", NEW))
        self.assertTrue(server.ran("docker", "tag", BASE_NEXT, BASE))
        self.assertTrue(server.ran("docker", "tag", deploy.project_image("shop", "next"), deploy.project_image("shop")))
        checkout = next(i for i, c in enumerate(server.calls) if c[0] == "git" and c[3] == "checkout")
        tag = next(i for i, c in enumerate(server.calls) if c[:2] == ["docker", "tag"])
        self.assertLess(checkout, tag)
        self.assertFalse(server.ran("systemctl", "--user", "stop"))

    def test_a_project_image_switches_without_moving_the_core(self):
        images = {**current_images(core=NEW), deploy.project_image("shop", "next"): {deploy.CORE_LABEL: NEW, deploy.PROJECT_LABEL: P_NEW}}
        server = Server(head=NEW, target=NEW, images=images, project_changed={(P_OLD, P_NEW)})
        self.assertEqual(self.step(server, project_target=P_NEW), frozenset({"shop"}))
        self.assertFalse(server.ran_git("checkout"))
        self.assertTrue(server.ran("docker", "tag", deploy.project_image("shop", "next"), deploy.project_image("shop")))
        self.assertFalse(server.ran(deploy.jobs.sys.executable, "-m", "ticketloop", "bootstrap"))

    def test_a_stale_staged_image_is_rebuilt(self):
        server = Server(target=OTHER, images=self.staged(), core_changed={(OLD, OTHER), (NEW, OTHER)})
        self.step(server)
        self.assertTrue(server.ran("systemd-run"))
        self.assertFalse(server.ran_git("checkout"))

    def test_a_red_bootstrap_pauses_the_loop(self):
        server = Server(images=self.staged(), core_changed={(OLD, NEW)}, bootstrap=1)
        self.step(server)
        self.assertTrue(server.ran("systemctl", "--user", "stop", deploy.jobs.TIMER_UNIT))

    def test_a_failed_dependency_sync_pauses_the_loop_before_bootstrap(self):
        server = Server(images=self.staged(), core_changed={(OLD, NEW)}, uv=1)
        self.step(server)
        self.assertTrue(server.ran("systemctl", "--user", "stop", deploy.jobs.TIMER_UNIT))
        self.assertFalse(server.ran(deploy.jobs.sys.executable, "-m", "ticketloop", "bootstrap"))

    def test_never_moves_a_checkout_on_a_branch(self):
        server = Server(images=self.staged(), core_changed={(OLD, NEW)}, branch=True)
        self.assertEqual(self.step(server), frozenset())
        self.assertFalse(server.ran_git("fetch"))

    def test_never_moves_a_checkout_with_local_changes(self):
        server = Server(images=self.staged(), core_changed={(OLD, NEW)}, dirty=" M ticketloop/tick.py")
        self.assertEqual(self.step(server), frozenset())
        self.assertFalse(server.ran_git("checkout"))

    def test_off_switch(self):
        server = Server(core_changed={(OLD, NEW)})
        self.assertEqual(self.step(server, auto_deploy=False), frozenset())
        self.assertEqual(server.calls, [])


class PlanArgs(unittest.TestCase):
    def test_round_trips_through_the_command_line(self):
        plan = deploy.Plan(core=NEW, base=True, projects={"b": P_NEW, "a": P_OLD})
        self.assertEqual(
            plan.args(), ["build-image", "--deploy-core", NEW, "--with-base", f"--deploy-project=a={P_OLD}", f"--deploy-project=b={P_NEW}"]
        )


class Prune(unittest.TestCase):
    def test_a_build_leaves_neither_untagged_images_nor_old_build_cache_behind(self):
        with mock.patch.object(deploy, "run") as run:
            deploy._prune()
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(
            commands,
            [
                ["docker", "image", "prune", "--force", "--filter", "dangling=true"],
                ["docker", "builder", "prune", "--force", "--filter", "until=48h"],
            ],
        )
        # A failed prune must never fail the deploy.
        self.assertTrue(all(call.kwargs.get("check") is False for call in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
