from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ticketloop import sandbox, segment

BOX = sandbox.Box(name="c1", job_id="implement.issue7", slot=1)


class Call(unittest.TestCase):
    def call(self, tmp: Path, *, output: str | None, code: int = 0, deadline: float | None = None):
        run = segment.Segment(box=BOX, job_dir=tmp / "job", log_path=tmp / "x.log", deadline=deadline or time.monotonic() + 600)
        with (
            mock.patch.object(segment.sandbox, "put_file") as put,
            mock.patch.object(segment.sandbox, "run_primitive", return_value=code) as primitive,
            mock.patch.object(segment.sandbox, "read_file", return_value=output),
        ):
            result = run.call("commit", message="m", base="origin/x")
        return result, put, primitive

    def test_input_and_output_go_through_files_under_job_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, put, primitive = self.call(Path(tmp), output='{"committed": true, "ahead": 1}')
            self.assertEqual(
                json.loads((Path(tmp) / "job" / "steps" / "001-commit.json").read_text()), {"message": "m", "base": "origin/x"}
            )
        self.assertEqual(result, {"committed": True, "ahead": 1})
        self.assertEqual(put.call_args.args[2], "/job/steps/001-commit.json")
        self.assertEqual(primitive.call_args.kwargs["output_path"], "/job/steps/001-commit.out.json")
        self.assertLessEqual(primitive.call_args.kwargs["timeout"], 600)

    def test_an_agent_call_is_reported_with_its_usage_and_transcript_on_the_host(self):
        output = json.dumps(
            {"exit_code": 0, "usage": {"role": "fixer", "tokens": {"input": 3}}, "transcript": "../../etc/agent-x.transcript.jsonl"}
        )
        events = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(segment.observe, "emit", side_effect=lambda *a, **k: events.append((a, k))),
        ):
            run = segment.Segment(
                box=BOX, job_dir=Path(tmp) / "job", log_path=Path(tmp) / "logs" / "x.log", deadline=time.monotonic() + 600, project="shop"
            )
            with (
                mock.patch.object(segment.sandbox, "put_file"),
                mock.patch.object(segment.sandbox, "run_primitive", return_value=0),
                mock.patch.object(segment.sandbox, "read_file", return_value=output),
            ):
                run.call("agent", task="fix")
            (name, project), attrs = events[0]
            self.assertEqual((name, project, attrs["usage"]["role"]), ("agent.ended", "shop", "fixer"))
            # The run names the file; only its name counts, under the host's job directory.
            self.assertEqual(attrs["transcript"], Path(tmp) / "job" / "agent-x.transcript.jsonl")
            self.assertEqual(attrs["log_dir"], Path(tmp) / "logs")

    def test_the_checks_of_a_gate_primitive_are_reported_by_name_app_and_seconds_only(self):
        steps = [
            {"step": "static-backend-eslint", "check": "eslint", "app": "backend", "sec": 31},
            {"step": "tests-backend", "check": "tests", "app": "backend", "sec": 1204, "log": "secret output"},
            {"step": "old-style", "sec": 3},
            {"check": "tests", "app": "web", "sec": "slow"},
            {"check": "tests", "app": "web", "sec": -1},
            "not a dict",
        ]
        events = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(segment.observe, "emit", side_effect=lambda *a, **k: events.append((a, k))),
        ):
            run = segment.Segment(
                box=BOX, job_dir=Path(tmp) / "job", log_path=Path(tmp) / "x.log", deadline=time.monotonic() + 600, project="shop"
            )
            with (
                mock.patch.object(segment.sandbox, "put_file"),
                mock.patch.object(segment.sandbox, "run_primitive", return_value=0),
                mock.patch.object(segment.sandbox, "read_file", return_value=json.dumps({"timeout": False, "steps": steps})),
            ):
                run.call("verify")
        (name, project), attrs = events[0]
        self.assertEqual((name, project), ("checks.ended", "shop"))
        self.assertEqual(
            attrs["checks"],
            [{"check": "eslint", "app": "backend", "sec": 31.0}, {"check": "tests", "app": "backend", "sec": 1204.0}],
        )

    def test_what_a_check_did_is_passed_on_cut_to_size_and_by_type(self):
        steps = [
            {
                "check": "tests",
                "app": "backend",
                "sec": 5,
                "command": "x" * 500,
                "why": "the whole suite: package.json can reach every test",
                "mode": "all",
                "files": 3,
                "shards": 4,
                "exit_code": 1,
                "ok": False,
                "log": "never",
            },
            {"check": "knip", "app": "backend", "sec": 1, "command": 7, "exit_code": "1", "ok": "yes", "files": True},
        ]
        events = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(segment.observe, "emit", side_effect=lambda *a, **k: events.append((a, k))),
        ):
            run = segment.Segment(box=BOX, job_dir=Path(tmp) / "job", log_path=Path(tmp) / "x.log", deadline=time.monotonic() + 600)
            with (
                mock.patch.object(segment.sandbox, "put_file"),
                mock.patch.object(segment.sandbox, "run_primitive", return_value=0),
                mock.patch.object(segment.sandbox, "read_file", return_value=json.dumps({"steps": steps})),
            ):
                run.call("verify")
        first, second = events[0][1]["checks"]
        self.assertEqual(len(first["command"]), 300)
        self.assertEqual(
            {key: first[key] for key in ("why", "mode", "files", "shards", "exit_code", "ok")},
            {
                "why": "the whole suite: package.json can reach every test",
                "mode": "all",
                "files": 3,
                "shards": 4,
                "exit_code": 1,
                "ok": False,
            },
        )
        self.assertNotIn("log", first)
        self.assertEqual(second, {"check": "knip", "app": "backend", "sec": 1.0})

    def test_a_primitive_without_timed_checks_reports_none(self):
        events = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(segment.observe, "emit", side_effect=lambda *a, **k: events.append((a, k))),
        ):
            run = segment.Segment(box=BOX, job_dir=Path(tmp) / "job", log_path=Path(tmp) / "x.log", deadline=time.monotonic() + 600)
            with (
                mock.patch.object(segment.sandbox, "put_file"),
                mock.patch.object(segment.sandbox, "run_primitive", return_value=0),
                mock.patch.object(segment.sandbox, "read_file", return_value=json.dumps({"steps": []})),
            ):
                run.call("verify")
        self.assertEqual(events, [])

    def test_no_output_is_infra(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(segment.PrimitiveError) as raised:
            self.call(Path(tmp), output=None, code=124)
        self.assertEqual(raised.exception.kind, "infra")
        self.assertIn("exited 124 without a result", raised.exception.detail)

    def test_a_failed_primitive_keeps_its_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            for error, kind in (("infra", "infra"), ("crash", "crash"), ("odd", "infra")):
                with self.subTest(error=error), self.assertRaises(segment.PrimitiveError) as raised:
                    self.call(Path(tmp), output=json.dumps({"error": error, "detail": "boom"}))
                self.assertEqual((raised.exception.kind, raised.exception.detail), (kind, "boom"))

    def test_a_spent_run_starts_no_primitive(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(segment.PrimitiveError) as raised:
            self.call(Path(tmp), output="{}", deadline=time.monotonic() - 1)
        self.assertIn("time was spent", raised.exception.detail)


if __name__ == "__main__":
    unittest.main()
