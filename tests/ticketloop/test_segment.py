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
