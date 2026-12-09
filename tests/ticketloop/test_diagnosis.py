from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ticketloop import diagnosis


class Read(unittest.TestCase):
    def read(self, text: str | None):
        with tempfile.TemporaryDirectory() as tmp:
            if text is not None:
                (Path(tmp) / diagnosis.FILE).write_text(text, encoding="utf-8")
            return diagnosis.read(Path(tmp))

    def test_the_evidence_line_names_the_level(self):
        for level in diagnosis.LEVELS:
            with self.subTest(level=level):
                found = self.read(f"Evidence: `{level}`\n\nCause: X")
                assert found is not None
                self.assertEqual(found.evidence, level)

    def test_no_file_no_diagnosis(self):
        self.assertIsNone(self.read(None))
        self.assertIsNone(self.read("  \n"))

    def test_a_missing_or_unknown_level_is_unproven(self):
        for text in ("Cause: X", "Evidence: certain\n\nCause: X"):
            with self.subTest(text=text):
                found = self.read(text)
                assert found is not None
                self.assertTrue(found.suspected)


class Comments(unittest.TestCase):
    def test_a_held_fix_says_how_a_human_releases_it_and_cuts_a_huge_diff(self):
        found = diagnosis.Diagnosis(evidence=diagnosis.SUSPECTED, text="Cause: X")
        text = diagnosis.held_comment(
            found, branch="fix/7-x", diff="+" * 50_000, run_id="r1", ready="agent:ready", needs_human="needs-human"
        )
        self.assertTrue(text.startswith(diagnosis.TAG))
        self.assertIn("`fix/7-x`", text)
        self.assertIn("… (cut)", text)
        self.assertIn("set `agent:ready`", text)

    def test_latest_takes_the_last_diagnosis(self):
        comments = [{"body": f"{diagnosis.TAG}\nold"}, {"body": "other"}, {"body": f"{diagnosis.TAG}\nnew"}]
        self.assertEqual(diagnosis.latest(comments), "new")
        self.assertEqual(diagnosis.latest([{"body": "other"}]), "")

    def test_resume_text_without_a_diagnosis_is_empty(self):
        self.assertEqual(diagnosis.resume_text([{"body": "hi", "user": {"login": "dev"}}], lambda login: True), "")


if __name__ == "__main__":
    unittest.main()
