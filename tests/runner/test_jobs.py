from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner import ci, jobs
from runner import findings as F
from runner.agents import AgentResult, hit_rate_limit, last_json_block


class Context(unittest.TestCase):
    def test_load_and_result_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = Path(tmp) / "context.json"
            context.write_text(
                json.dumps(
                    {"kind": "sync", "run_id": "r1", "repo": "o/r", "develop": "develop", "settings": {}, "inputs": {"branch": "epic/x"}}
                )
            )
            job = jobs.load(context)
            self.assertEqual((job.kind, job.inputs["branch"]), ("sync", "epic/x"))

            out = Path(tmp) / "result.json"
            jobs.write_result(jobs.Result(ok=False, kind="conflict"), out)
            self.assertEqual(json.loads(out.read_text())["kind"], "conflict")

    def test_every_supervisor_job_kind_has_a_handler(self):
        # The supervisor launches these kinds (supervisor/flows.py): epic-sync runs as `sync`,
        # epic-finish and pr-finish as `branch-review`, epic-fix as `pr-fix`.
        self.assertEqual(
            set(jobs.HANDLERS),
            {"implement", "review", "review-fix", "resolve", "sync", "branch-review", "pr-fix", "live-verify", "pr-describe"},
        )

    def test_prepare_times_clone_and_install(self):
        job = jobs.Job(kind="implement", run_id="r1", repo="o/r", develop="develop", settings={}, inputs={})
        with (
            mock.patch.dict(jobs.PREPARE_SEC, clear=True),
            mock.patch.object(jobs, "run"),
            mock.patch.object(jobs, "git"),
            mock.patch.object(jobs, "_copy_env_files"),
            mock.patch.object(jobs, "install_dependencies"),
            mock.patch.object(jobs.time, "monotonic", side_effect=[0.0, 5.0, 5.0, 65.0, 70.0, 72.0]),
        ):
            jobs.prepare(job, branch="task/1-x", start="origin/develop")
            jobs.prepare(job, branch=None, start="abc", install=False)
            self.assertEqual(jobs.PREPARE_SEC, {"clone": 7.0, "install": 60.0})

    def test_execute_reports_prepare_times_also_on_infra(self):
        job = jobs.Job(kind="sync", run_id="r1", repo="o/r", develop="develop", settings={}, inputs={})

        def broken(_job):
            raise jobs.CommandError(["pnpm", "install"], 1, "boom")

        with (
            mock.patch.dict(jobs.PREPARE_SEC, {"clone": 4.4}, clear=True),
            mock.patch.dict(jobs.HANDLERS, {"sync": broken}),
            mock.patch.dict(jobs.os.environ, {}),
        ):
            result = jobs.execute(job)
        self.assertEqual((result.kind, result.extra), ("infra", {"prepare_sec": {"clone": 4}}))

    def test_pr_fix_stops_before_the_checkout_when_two_rounds_left_the_same_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            ci_dir = Path(tmp) / "ci"
            (ci_dir / "logs").mkdir(parents=True)
            (ci_dir / "logs" / "1.log").write_text("Backend Quality Checks\tRun ESLint\terror\n")
            (ci_dir / "checks.json").write_text(json.dumps([{"name": "Backend Quality Checks", "log": "logs/1.log"}]))
            digest = F.digest(ci.findings(ci_dir))
            job = jobs.Job(
                kind="pr-fix",
                run_id="r",
                repo="o/r",
                develop="develop",
                settings={},
                inputs={"branch": "epic/x", "pr": 1, "round": 3, "red": ["Backend Quality Checks"], "history": [digest, digest]},
                job_dir=Path(tmp),
            )
            with mock.patch.object(jobs, "prepare") as prepare:
                result = jobs.pr_fix(job)
        prepare.assert_not_called()
        self.assertEqual((result.ok, result.kind, result.extra["digest"]), (False, "no-progress", digest))

    def _branch_review(self, agent: AgentResult):
        with tempfile.TemporaryDirectory() as tmp:
            job = jobs.Job(
                kind="branch-review",
                run_id="r",
                repo="o/r",
                develop="develop",
                settings={},
                inputs={"branch": "epic/x", "subject": "epic #1", "slug": "x"},
                job_dir=Path(tmp),
            )
            agents = mock.Mock()
            agents.claude.return_value = agent
            with (
                mock.patch.object(jobs.Job, "agents", agents),
                mock.patch.object(jobs, "prepare"),
                mock.patch.object(jobs, "merge", return_value=True),
                mock.patch.object(jobs, "commit_all") as commit_all,
                mock.patch.object(jobs, "commits_ahead", return_value=0),
            ):
                result = jobs.branch_review(job)
        return result, commit_all

    def test_branch_review_fails_when_the_agent_never_ran(self):
        result, commit_all = self._branch_review(
            AgentResult(exit_code=1, output="Failed to authenticate. API Error: 401 Invalid bearer token")
        )
        self.assertEqual((result.ok, result.kind), (False, "infra"))
        self.assertIn("401", result.detail)
        commit_all.assert_not_called()

    def test_branch_review_reports_a_quota_stop_as_rate_limit(self):
        result, _ = self._branch_review(AgentResult(exit_code=1, output="Claude usage limit reached"))
        self.assertEqual((result.ok, result.kind), (False, "rate-limit"))

    def test_branch_review_commits_after_a_successful_agent_run(self):
        result, commit_all = self._branch_review(AgentResult(exit_code=0, output="done"))
        self.assertTrue(result.ok)
        commit_all.assert_called_once()

    def test_last_valid_json_block_wins(self):
        text = 'thinking\n```json\n{"verdict": "fail"}\n```\nmore\n```json\n{"verdict": "pass"}\n```\n'
        self.assertEqual(last_json_block(text), {"verdict": "pass"})
        self.assertIsNone(last_json_block("no verdict"))

    def test_rate_limit_is_recognised_only_on_a_failed_run(self):
        self.assertTrue(hit_rate_limit(AgentResult(1, "Error: 429 Too Many Requests")))
        self.assertTrue(hit_rate_limit(AgentResult(1, "Claude usage limit reached. Resets at 5pm")))
        self.assertFalse(hit_rate_limit(AgentResult(0, "fixed the rate limiter middleware")))
        self.assertFalse(hit_rate_limit(AgentResult(1, "TypeError: x is undefined")))

    def test_section_reads_one_markdown_section(self):
        body = "## Agent\ntype: impl\n\n## Journeys\n- a.spec.ts\n\n## Other\nx"
        self.assertEqual(jobs._section(body, "Journeys"), "- a.spec.ts")


if __name__ == "__main__":
    unittest.main()
