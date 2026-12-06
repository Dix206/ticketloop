from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.fixtures import CONFIG
from ticketloop import flows, sandbox


def _config(tmp: Path, **overrides):
    return dataclasses.replace(
        CONFIG,
        repo_dir=Path("/opt/ticketloop/projects/shop/repo"),
        state_dir=tmp,
        run_env_file=tmp / "run.env",
        run_opencode_auth=tmp / "auth.json",
        **overrides,
    )


class RunArgs(unittest.TestCase):
    def test_container_is_isolated_and_limited(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = sandbox.run_args(_config(Path(tmp)), name="ticketloop-shop-run-implement.issue1", job_id="implement.issue1", slot=2)
        joined = " ".join(args)
        self.assertEqual(args[:3], ["docker", "run", "--detach"])
        self.assertIn("--runtime=sysbox-runc", args)
        self.assertIn("--network=ticketloop-runs", args)
        self.assertIn("--memory=5g", args)
        self.assertIn("--memory-swap=5g", args)
        self.assertIn("--cpus=3", args)
        self.assertIn("--pids-limit=4096", args)
        self.assertEqual(args[args.index("--dns") + 1], "1.1.1.1")
        self.assertIn("/opt/ticketloop/projects/shop/repo:/mirror:ro", args)
        self.assertIn("ticketloop-shop-run-docker-2:/var/lib/docker", args)
        # The container's own volume for the pnpm store and workspace, removed with it.
        self.assertEqual(args[args.index("ticketloop-shop-run-docker-2:/var/lib/docker") + 2], "/vol")
        self.assertEqual(args[-1], "ticketloop-shop:test")
        self.assertEqual(args[args.index("--label") + 1], "ticketloop.project=shop")
        # The only host paths a run sees: the trusted clone (read-only). No socket, no home, no privileges.
        for forbidden in ("docker.sock", "--privileged", "/home/", "deployment", "--cap-add"):
            self.assertNotIn(forbidden, joined)
        self.assertNotIn("--env-file", args)  # no run.env present

    def test_env_file_is_passed_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(Path(tmp))
            config.run_env_file.write_text("CLAUDE_CODE_OAUTH_TOKEN=x\n")
            args = sandbox.run_args(config, name="n", job_id="j", slot=1)
        self.assertEqual(args[args.index("--env-file") + 1], str(config.run_env_file))

    def test_container_names_follow_the_job(self):
        self.assertEqual(sandbox.container_name(CONFIG, "implement.issue7"), "ticketloop-shop-run-implement.issue7")
        self.assertEqual(sandbox.container_name(CONFIG, "implement.issue7", "sync"), "ticketloop-shop-run-implement.issue7-sync")

    def test_projects_never_share_a_container_or_slot_volume(self):
        other = dataclasses.replace(CONFIG, project="news")
        self.assertNotEqual(sandbox.warm_name(CONFIG), sandbox.warm_name(other))
        self.assertNotEqual(sandbox.slot_volume(CONFIG, 1), sandbox.slot_volume(other, 1))


class Ownership(unittest.TestCase):
    def test_owner_is_read_from_the_name(self):
        live = frozenset({"implement.issue7", "review.pr4"})
        self.assertEqual(sandbox.owner(CONFIG, "ticketloop-shop-run-implement.issue7", live), "implement.issue7")
        self.assertEqual(sandbox.owner(CONFIG, "ticketloop-shop-run-implement.issue7-sync", live), "implement.issue7")
        self.assertEqual(sandbox.owner(CONFIG, "ticketloop-shop-run-review.pr4", live), "review.pr4")
        # A prefix of another job's id is not ownership.
        self.assertIsNone(sandbox.owner(CONFIG, "ticketloop-shop-run-review.pr46", live))
        self.assertIsNone(sandbox.owner(CONFIG, "ticketloop-shop-run-implement.issue8", live))

    def test_warm_container_is_never_an_orphan(self):
        removed = []
        with (
            mock.patch.object(sandbox, "live_containers", return_value=[sandbox.warm_name(CONFIG), "ticketloop-shop-run-review.pr9"]),
            mock.patch.object(sandbox, "remove", side_effect=removed.append),
        ):
            sandbox.remove_orphans(CONFIG, frozenset())
        self.assertEqual(removed, ["ticketloop-shop-run-review.pr9"])


class Container(unittest.TestCase):
    def open(self, tmp: Path, *, adopted_slot):
        with (
            mock.patch.object(sandbox, "remove"),
            mock.patch.object(sandbox, "_adopt", return_value=adopted_slot),
            mock.patch.object(sandbox, "_next_slot", return_value=2),
            mock.patch.object(sandbox, "run") as run,
            mock.patch.object(sandbox, "_wait_ready"),
            mock.patch.object(sandbox, "exec_"),
            mock.patch.object(sandbox, "trim_slot"),
            mock.patch.object(sandbox.time, "monotonic", side_effect=[100.0, 290.0]),
            mock.patch.object(sandbox, "prewarm") as prewarm,
        ):
            with sandbox.container(_config(tmp), "implement.issue7") as box:
                return box, run, prewarm

    def test_a_cold_start_is_timed(self):
        with tempfile.TemporaryDirectory() as tmp:
            box, run, prewarm = self.open(Path(tmp), adopted_slot=None)
        self.assertEqual((box.warm, box.slot, box.ready_sec), (False, 2, 190.0))
        run.assert_called_once()
        # Nothing was taken: the warm container (if any) is still there.
        prewarm.assert_not_called()

    def test_an_adopted_container_is_marked_warm_and_replaced_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            box, run, prewarm = self.open(Path(tmp), adopted_slot=1)
        self.assertEqual((box.warm, box.slot), (True, 1))
        run.assert_not_called()
        prewarm.assert_called_once()

    def test_a_failing_refill_never_fails_the_job(self):
        with (
            mock.patch.object(sandbox, "prewarm", side_effect=sandbox.CommandError(["docker"], 1, "boom")),
            mock.patch.object(sandbox, "log") as log,
        ):
            sandbox._refill(CONFIG)
        self.assertIn("prewarm after adoption skipped", log.call_args.args[0])


class TrimSlot(unittest.TestCase):
    BOX = sandbox.Box(name="ticketloop-shop-run-implement.issue7", job_id="implement.issue7", slot=1)

    def trim(self, df: str, limit: int = 10):
        calls = []

        def fake(box, cmd, *, check=True):
            calls.append(cmd[1:4])
            return mock.Mock(stdout=df if cmd[1] == "system" else "")

        with mock.patch.object(sandbox, "exec_", side_effect=fake), mock.patch.object(sandbox, "log"):
            sandbox.trim_slot(dataclasses.replace(CONFIG, slot_images_max_gb=limit), self.BOX)
        return calls

    def test_the_size_of_the_images_is_read_from_df(self):
        df = "Images\t9.085GB\nContainers\t176.7MB\nLocal Volumes\t1.132GB\nBuild Cache\t0B"
        self.assertEqual(sandbox.images_bytes(df), 9_085_000_000)
        self.assertEqual(sandbox.images_bytes("Images\t512kB"), 512_000)
        self.assertIsNone(sandbox.images_bytes("Containers\t1GB"))
        self.assertIsNone(sandbox.images_bytes("Images\tn/a"))

    def test_leftovers_always_go_the_tagged_images_stay_below_the_limit(self):
        calls = self.trim("Images\t9.9GB")
        self.assertEqual(calls, [["container", "prune", "--force"], ["image", "prune", "--force"], ["system", "df", "--format"]])

    def test_above_the_limit_the_images_and_the_build_cache_go(self):
        calls = self.trim("Images\t12.4GB")
        self.assertIn(["image", "prune", "--all"], calls)
        self.assertIn(["builder", "prune", "--all"], calls)

    def test_a_limit_of_zero_never_clears_the_images(self):
        self.assertNotIn(["image", "prune", "--all"], self.trim("Images\t80GB", limit=0))

    def test_a_failing_docker_never_fails_the_job(self):
        with (
            mock.patch.object(sandbox, "exec_", side_effect=sandbox.CommandError(["docker"], 1, "boom")),
            mock.patch.object(sandbox, "log") as log,
        ):
            sandbox.trim_slot(CONFIG, self.BOX)
        self.assertIn("skipped", log.call_args.args[0])


class Fingerprint(unittest.TestCase):
    def test_changes_with_image_run_arguments_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(Path(tmp))
            base = sandbox.fingerprint(config, "sha256:a")
            self.assertEqual(base, sandbox.fingerprint(config, "sha256:a"))
            self.assertNotEqual(base, sandbox.fingerprint(config, "sha256:b"))
            self.assertNotEqual(base, sandbox.fingerprint(dataclasses.replace(config, run_memory="8g"), "sha256:a"))
            config.run_env_file.write_text("CLAUDE_CODE_OAUTH_TOKEN=new\n")
            self.assertNotEqual(base, sandbox.fingerprint(config, "sha256:a"))


class EnvFile(unittest.TestCase):
    def test_github_credentials_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.env"
            path.write_text("# models\nCLAUDE_CODE_OAUTH_TOKEN=a\nexport GH_TOKEN=b\n")
            problems = sandbox.env_file_problems(path)
            self.assertEqual(len(problems), 1)
            self.assertIn("GH_TOKEN", problems[0])
            path.write_text("CLAUDE_CODE_OAUTH_TOKEN=a\n")
            self.assertEqual(sandbox.env_file_problems(path), [])

    def test_missing_env_file_is_fine(self):
        self.assertEqual(sandbox.env_file_problems(Path("/nonexistent/run.env")), [])


class Normalise(unittest.TestCase):
    def test_missing_result_is_infra(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "job.log"
            log.write_text("boom")
            outcome = flows.normalise(None, exit_code=137, log_path=log, job_dir=Path(tmp))
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.kind, "infra")
        self.assertIn("137", outcome.detail)

    def test_container_output_is_coerced_to_safe_types(self):
        raw = json.loads('{"ok": "yes", "kind": 5, "commits": "3", "verdict": "pass", "gate_ok": 0}')
        outcome = flows.normalise(raw, exit_code=0, log_path=Path("/x"), job_dir=Path("/y"))
        self.assertFalse(outcome.ok)  # only a literal true counts
        self.assertEqual(outcome.kind, "5")
        self.assertEqual(outcome.commits, 0)
        self.assertIsNone(outcome.verdict)
        self.assertTrue(outcome.gate_ok)  # only a literal false means a red gate

    def test_review_line_numbers_are_sanitised(self):
        self.assertEqual(flows._line("12"), 12)
        self.assertEqual(flows._line(None), 1)
        self.assertEqual(flows._line("x"), 1)
        self.assertEqual(flows._line(-3), 1)


if __name__ == "__main__":
    unittest.main()


class EnvFilesInTheTrustedClone(unittest.TestCase):
    def test_a_credential_shaped_value_is_a_problem_test_values_and_examples_are_not(self):
        from ticketloop.project import AppSpec, Models, ProjectSpec

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            app = repo / "apps" / "backend"
            app.mkdir(parents=True)
            (app / ".env.e2e").write_text("DATABASE_PASSWORD=postgres\nPORT=3000\n")
            (app / ".env.example").write_text("STRIPE_KEY=sk-live-" + "x" * 30 + "\n")
            (app / ".env.live").write_text("# local\nMAIL_TOKEN=ghp_" + "a" * 36 + "\n")
            spec = ProjectSpec(apps=(AppSpec(name="backend", dir="apps/backend"),), models=Models("a", "b", "c", "d"))
            problems = sandbox.env_files_with_credentials(dataclasses.replace(CONFIG, repo_dir=repo, spec=spec))
        self.assertEqual(len(problems), 1)
        self.assertIn("apps/backend/.env.live:2 (MAIL_TOKEN) looks like a real credential", problems[0])
