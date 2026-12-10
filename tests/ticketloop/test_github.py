from __future__ import annotations

import subprocess
import unittest
from typing import Any
from unittest import mock

from ticketloop.github import GitHub
from ticketloop.shell import CommandError

SHA = "a" * 40


class FakeApi(GitHub):
    def __init__(self, responses: dict[str, Any]) -> None:
        super().__init__("o/r")
        self.responses = responses
        self.paths: list[str] = []

    def api(self, path: str, *, method: str = "GET", body: Any = None, paginate: bool = False) -> Any:
        self.paths.append(path)
        return self.responses[path.split("?")[0].replace("repos/{repo}/", "")]


def _run(run_id: int, name: str, created: str, **extra: Any) -> dict[str, Any]:
    return {"id": run_id, "name": name, "created_at": created, "html_url": f"https://x/runs/{run_id}", **extra}


def _job(run_id: int, job_id: int, name: str, status: str, conclusion: str | None) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}/job/{job_id}",
    }


class CiState(unittest.TestCase):
    def test_jobs_and_statuses_without_the_checks_api(self):
        github = FakeApi(
            {
                "actions/runs": {"workflow_runs": [_run(1, "Quality Checks", "2026-01-01T10:00:00Z")]},
                "actions/runs/1/jobs": {
                    "jobs": [
                        _job(1, 11, "Backend / test", "completed", "success"),
                        _job(1, 12, "Web / test", "completed", "failure"),
                        _job(1, 13, "E2E", "in_progress", None),
                        _job(1, 14, "Docs", "completed", "skipped"),
                    ]
                },
                f"commits/{SHA}/status": {
                    "statuses": [
                        {"context": "agent-review", "state": "success"},
                        {"context": "legacy", "state": "error"},
                        {"context": "live-verification", "state": "failure"},
                    ]
                },
            }
        )
        self.assertEqual(
            github.pr_checks(7, SHA),
            {
                "Backend / test": "success",
                "Web / test": "failure",
                "E2E": "pending",
                "Docs": "skipped",
                "agent-review": "success",
                "legacy": "failure",
            },
        )
        self.assertFalse(any("check-runs" in path or "statusCheckRollup" in path for path in github.paths))

    def test_links_point_at_the_job_and_are_empty_for_statuses(self):
        github = FakeApi(
            {
                "actions/runs": {"workflow_runs": [_run(5, "CI", "2026-01-01T10:00:00Z")]},
                "actions/runs/5/jobs": {"jobs": [_job(5, 55, "Web / test", "completed", "failure")]},
                f"commits/{SHA}/status": {"statuses": [{"context": "agent-review", "state": "success"}]},
            }
        )
        self.assertEqual(
            github.check_links(7, SHA),
            {"Web / test": "https://github.com/o/r/actions/runs/5/job/55", "agent-review": ""},
        )

    def test_newest_run_wins_for_a_repeated_job(self):
        github = FakeApi(
            {
                "actions/runs": {"workflow_runs": [_run(2, "CI", "2026-01-01T11:00:00Z"), _run(1, "CI", "2026-01-01T10:00:00Z")]},
                "actions/runs/1/jobs": {"jobs": [_job(1, 11, "test", "completed", "failure")]},
                "actions/runs/2/jobs": {"jobs": [_job(2, 22, "test", "completed", "success")]},
                f"commits/{SHA}/status": {"statuses": []},
            }
        )
        self.assertEqual(github.pr_checks(7, SHA), {"test": "success"})

    def test_a_run_without_jobs_stands_in_for_them(self):
        github = FakeApi(
            {
                "actions/runs": {
                    "workflow_runs": [
                        _run(1, "Broken", "2026-01-01T10:00:00Z", status="completed", conclusion="startup_failure"),
                        _run(2, "Queued", "2026-01-01T10:01:00Z", status="queued", conclusion=None),
                    ]
                },
                "actions/runs/1/jobs": {"jobs": []},
                "actions/runs/2/jobs": {"jobs": []},
                f"commits/{SHA}/status": {"statuses": []},
            }
        )
        self.assertEqual(github.pr_checks(7, SHA), {"Broken": "startup_failure", "Queued": "pending"})

    def test_pages_are_merged(self):
        github = FakeApi(
            {
                "actions/runs": [
                    {"workflow_runs": [_run(1, "A", "2026-01-01T10:00:00Z")]},
                    {"workflow_runs": [_run(2, "B", "2026-01-01T10:01:00Z")]},
                ],
                "actions/runs/1/jobs": {"jobs": [_job(1, 11, "a", "completed", "success")]},
                "actions/runs/2/jobs": {"jobs": [_job(2, 22, "b", "completed", "success")]},
                f"commits/{SHA}/status": {"statuses": []},
            }
        )
        self.assertEqual(github.pr_checks(7, SHA), {"a": "success", "b": "success"})

    def test_head_sha_is_looked_up_when_not_given(self):
        github = FakeApi(
            {
                "pulls/7": {"head": {"sha": SHA}},
                "actions/runs": {"workflow_runs": []},
                f"commits/{SHA}/status": {"statuses": []},
            }
        )
        self.assertEqual(github.pr_checks(7), {})
        self.assertIn(f"repos/{{repo}}/actions/runs?head_sha={SHA}&per_page=100", github.paths)


class NeverRan(unittest.TestCase):
    PAGES = {
        "pulls/12": {"head": {"sha": SHA}},
        "actions/runs": {
            "workflow_runs": [
                _run(1, "Quality Checks", "2026-01-01T10:00:00Z"),
                _run(
                    2,
                    "Deploy",
                    "2026-01-01T10:01:00Z",
                    status="completed",
                    conclusion="startup_failure",
                    html_url="https://github.com/o/r/actions/runs/2",
                ),
            ]
        },
        "actions/runs/1/jobs": {
            "jobs": [
                _job(1, 11, "Detect Changes", "completed", "failure"),
                _job(1, 12, "Web / test", "completed", "failure"),
                _job(1, 13, "Docs", "completed", "skipped"),
            ]
        },
        "actions/runs/2/jobs": {"jobs": []},
        "actions/runs/2": {"conclusion": "startup_failure"},
        "actions/jobs/11": {"status": "completed", "conclusion": "failure", "steps": []},
        "actions/jobs/12": {"status": "completed", "conclusion": "failure", "steps": [{"name": "Run tests", "conclusion": "failure"}]},
        "actions/jobs/13": {"status": "completed", "conclusion": "skipped", "steps": []},
        f"commits/{SHA}/status": {"statuses": [{"context": "agent-review", "state": "failure"}]},
    }

    def test_only_a_failed_job_without_a_single_step_never_ran(self):
        github = FakeApi(self.PAGES)
        red = ["Detect Changes", "Web / test", "Docs", "agent-review"]
        self.assertEqual(github.checks_that_never_ran(12, red), ["Detect Changes"])

    def test_a_run_that_could_not_start_counts_too(self):
        self.assertEqual(FakeApi(self.PAGES).checks_that_never_ran(12, ["Deploy"]), ["Deploy"])

    def test_a_job_that_cannot_be_read_counts_as_having_run(self):
        github = FakeApi({**self.PAGES, "actions/jobs/11": None})
        self.assertEqual(github.checks_that_never_ran(12, ["Detect Changes"]), [])


if __name__ == "__main__":
    unittest.main()


class FailedLog(unittest.TestCase):
    JOB = {
        "name": "Backend / Code Quality",
        "steps": [
            {"name": "Install", "conclusion": "success", "started_at": "2026-01-01T10:00:00Z", "completed_at": "2026-01-01T10:00:05Z"},
            {"name": "Run ESLint", "conclusion": "failure", "started_at": "2026-01-01T10:00:05Z", "completed_at": "2026-01-01T10:00:09Z"},
            {"name": "Type check", "conclusion": "skipped", "started_at": "2026-01-01T10:00:09Z", "completed_at": "2026-01-01T10:00:09Z"},
        ],
    }
    RAW = (
        "﻿2026-01-01T10:00:02.1000000Z installing\n"
        "2026-01-01T10:00:06.2000000Z ##[error]  5:8  error  sonarjs/x\n"
        "2026-01-01T10:00:09.5000000Z ##[error]Process completed with exit code 1.\n"
    )

    def _github(self, view_stdout: str) -> GitHub:
        class Fake(GitHub):
            def __init__(self) -> None:
                super().__init__("o/r")

            def _run(self, cmd, **kwargs):
                class Result:
                    stdout = view_stdout if cmd[:3] == ["gh", "run", "view"] else FailedLog.RAW
                    stderr = ""

                return Result()

            def api(self, path, **kwargs):
                return FailedLog.JOB

        return Fake()

    def test_empty_log_failed_falls_back_to_the_job_log(self):
        text = self._github("").failed_log("1", "2")
        self.assertEqual(
            text.splitlines(),
            [
                "Backend / Code Quality\tRun ESLint\t2026-01-01T10:00:06.2000000Z ##[error]  5:8  error  sonarjs/x",
                "Backend / Code Quality\tRun ESLint\t2026-01-01T10:00:09.5000000Z ##[error]Process completed with exit code 1.",
            ],
        )

    def test_log_failed_output_is_kept_when_present(self):
        self.assertEqual(self._github("job\tstep\tboom\n").failed_log("1", "2"), "job\tstep\tboom\n")


class Outage(unittest.TestCase):
    """GitHub's own 5xx is retried, so one hiccup does not crash a job into needs-human."""

    def _github(self, *outputs: str) -> tuple[GitHub, list[list[str]]]:
        calls: list[list[str]] = []
        replies = list(outputs)

        def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            reply = replies.pop(0)
            if reply.startswith("ERR "):
                raise CommandError(cmd, 1, reply[4:])
            return subprocess.CompletedProcess(cmd, 0, reply, "")

        patcher = mock.patch("ticketloop.github.run", side_effect=fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = mock.patch("ticketloop.github.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        return GitHub("o/r"), calls

    def test_a_503_is_retried_until_github_answers(self):
        github, calls = self._github("ERR gh: No server is currently available (HTTP 503)", '{"number": 1}')
        self.assertEqual(github.issue(1), {"number": 1})
        self.assertEqual(len(calls), 2)

    def test_a_write_is_retried_on_503_but_not_on_a_gateway_error(self):
        github, calls = self._github("ERR (HTTP 503)", "{}")
        github.api("repos/{repo}/issues/1/comments", method="POST", body={"body": "x"})
        self.assertEqual(len(calls), 2)
        github, calls = self._github("ERR (HTTP 502)")
        with self.assertRaises(CommandError):
            github.api("repos/{repo}/issues/1/comments", method="POST", body={"body": "x"})
        self.assertEqual(len(calls), 1)

    def test_a_read_is_retried_on_a_gateway_error(self):
        github, calls = self._github("ERR (HTTP 504)", "ERR (HTTP 502)", "[]")
        self.assertEqual(github.api("repos/{repo}/issues"), [])
        self.assertEqual(len(calls), 3)

    def test_it_gives_up_after_the_last_attempt(self):
        github, calls = self._github(*["ERR (HTTP 503)"] * 3)
        with self.assertRaises(CommandError):
            github.issue(1)
        self.assertEqual(len(calls), 3)

    def test_a_client_error_is_not_retried(self):
        github, calls = self._github("ERR gh: Not Found (HTTP 404)")
        with self.assertRaises(CommandError):
            github.issue(1)
        self.assertEqual(len(calls), 1)
