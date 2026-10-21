from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ticketloop import evidence
from ticketloop.shell import CommandError

PNG = evidence.PNG_MAGIC + b"data"


class Names(unittest.TestCase):
    def test_splits_and_keeps_only_the_file_name(self):
        self.assertEqual(evidence.names("REQ-A-S1-1.png, ../../etc/passwd `ui-x.png`"), ["REQ-A-S1-1.png", "passwd", "ui-x.png"])

    def test_list_and_garbage(self):
        self.assertEqual(evidence.names(["a.png", 3, None, "a.png"]), ["a.png"])
        self.assertEqual(evidence.names(None), [])


class Images(unittest.TestCase):
    def test_referenced_first_large_files_skipped_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for name in ("a.png", "b.png", "z.png", "notes.md"):
                (directory / name).write_bytes(b"x")
            (directory / "huge.png").write_bytes(b"x" * (evidence.MAX_BYTES + 1))
            verdict = {"steps": [{"evidence": "z.png, missing.png"}], "ui_coverage": [{"file": "f", "evidence": "b.png"}]}
            self.assertEqual([path.name for path in evidence.images(directory, verdict)], ["b.png", "z.png", "a.png"])

    def test_symlinks_out_of_the_directory_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret = Path(tmp) / ".env"
            secret.write_text("TOKEN=x")
            directory = Path(tmp) / "evidence"
            (directory / "sub").mkdir(parents=True)
            (directory / "leak.png").symlink_to(secret)
            (directory / "outside").symlink_to(Path(tmp), target_is_directory=True)
            (directory / "sub" / "ok.png").write_bytes(PNG)
            self.assertEqual([path.name for path in evidence.images(directory, {})], ["ok.png"])

    def test_no_directory(self):
        self.assertEqual(evidence.images(Path("/nonexistent/evidence"), {}), [])


class Upload(unittest.TestCase):
    class FakeGitHub:
        def __init__(self, fail=()):
            self.fail, self.puts = set(fail), []

        def put_file(self, repo, path, content, *, message):
            if path.endswith(tuple(self.fail)):
                raise CommandError(["gh"], 1, "HTTP 404")
            self.puts.append((repo, path))
            return {"content": {"html_url": f"https://github.com/{repo}/blob/main/{path}"}}

    def test_one_failed_file_costs_only_that_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for name in ("a.png", "b.png"):
                (Path(tmp) / name).write_bytes(PNG)
                files.append(Path(tmp) / name)
            github = self.FakeGitHub(fail=["a.png"])
            urls = evidence.upload(github, "o/ev", files, "pr-7/abc")
        self.assertEqual(urls, {"b.png": "https://github.com/o/ev/blob/main/pr-7/abc/b.png?raw=true"})
        self.assertEqual(github.puts, [("o/ev", "pr-7/abc/b.png")])


class ReadImage(unittest.TestCase):
    def test_only_png_or_jpeg_and_never_through_a_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            good, text, link = Path(tmp) / "a.png", Path(tmp) / "b.png", Path(tmp) / "c.png"
            good.write_bytes(PNG)
            text.write_text("TOKEN=x")
            link.symlink_to(good)
            self.assertEqual(evidence.read_image(good), PNG)
            for path in (text, link):
                with self.subTest(path=path.name), self.assertRaises(OSError):
                    evidence.read_image(path)


class Coverage(unittest.TestCase):
    verdict = {
        "ui_coverage": [
            {"file": "apps/web-app/src/shared/Button.tsx", "evidence": "ui-dashboard.png", "reason": ""},
            {"file": "apps/web-app/src/app/Page.tsx", "evidence": "gone.png", "reason": ""},
            {"file": "apps/web-app/src/api/client.ts", "evidence": None, "reason": "no visible change"},
            "kaputt",
        ]
    }

    def entries(self):
        return evidence.coverage(self.verdict, {"ui-dashboard.png"})

    def test_a_screenshot_counts_only_if_it_exists(self):
        self.assertEqual([entry["shown"] for entry in self.entries()], [["ui-dashboard.png"], [], []])
        self.assertEqual(evidence.unexplained(self.entries()), 1)

    def test_gap_turns_pass_into_notes_never_fail(self):
        self.assertEqual(evidence.judged("PASS", self.entries()), "PASS+NOTES")
        self.assertEqual(evidence.judged("FAIL", self.entries()), "FAIL")
        self.assertEqual(evidence.judged("PASS", []), "PASS")
        self.assertEqual(evidence.judged("PASS", None), "PASS+NOTES")

    def test_summary_line(self):
        self.assertEqual(evidence.summary_line(self.entries()), "UI: 1 of 3 files shown, 1 left out with a reason, ⚠️ 1 without a reason")
        self.assertEqual(evidence.summary_line([]), "UI: no changed UI files")
        self.assertIn("not proven", evidence.summary_line(None))

    def test_table_links_uploaded_screenshots_and_escapes_cells(self):
        entries = evidence.coverage({"ui_coverage": [{"file": "a|b.tsx", "evidence": None, "reason": "x | y\nz"}]}, set())
        table = evidence.coverage_table(entries, {})
        self.assertIn("`a\\|b.tsx`", table)
        self.assertIn("x \\| y z", table)
        linked = evidence.coverage_table(self.entries(), {"ui-dashboard.png": "U"})
        self.assertIn("| 🖼️ | `apps/web-app/src/shared/Button.tsx` | [ui-dashboard.png](U) |", linked)


class BodySection(unittest.TestCase):
    def test_images_with_the_files_they_show(self):
        entries = [
            {"file": "apps/web-app/src/shared/Button.tsx", "shown": ["ui-d.png"], "reason": ""},
            {"file": "apps/web-app/src/app/Dashboard.tsx", "shown": ["ui-d.png"], "reason": ""},
        ]
        verdict = {
            "summary": "Artikel-Bild löschen: Datei bleibt in MinIO",
            "steps": [
                {"ok": True, "req": "REQ-A-1-S1", "step": "open", "expected": "a", "observed": "b"},
                {"ok": False, "req": "REQ-A-2-S1", "step": "delete", "expected": "gone", "observed": "still there"},
            ],
        }
        section = evidence.body_section(entries, {"ui-d.png": "U"}, sha="abcdef1234", comment_url="C", verdict=verdict)
        self.assertIn("**ui-d.png** — `Button.tsx`, `Dashboard.tsx`", section)
        self.assertIn('<img src="U"', section)
        self.assertIn("[live verification](C) of `abcdef12`", section)
        self.assertEqual(section.count("<img"), 1)
        self.assertIn("**Verdict:** Artikel-Bild löschen: Datei bleibt in MinIO", section)
        self.assertIn("| ❌ | `REQ-A-2-S1` | delete | gone | still there |", section)
        self.assertNotIn("REQ-A-1-S1", section.split("## UI screenshots", 1)[1].split("**ui-d.png**", 1)[0])

    def test_failed_criterion_without_req_uses_its_own_column(self):
        verdict = {"steps": [{"ok": False, "criterion": "Artikel löschen", "observed": "Datei bleibt"}]}
        section = evidence.body_section([], {}, sha="a" * 8, comment_url="", verdict=verdict)
        self.assertIn("| | Criterion | Step | Expected | Observed | Evidence |", section)
        self.assertIn("| ❌ | Artikel löschen |", section)

    def test_replaced_in_place_not_appended_twice(self):
        first = evidence.with_section("## Zusammenfassung\n\nText", evidence.body_section([], {}, sha="a" * 8, comment_url=""))
        second = evidence.with_section(first + "\n\n⏱️ Ablauf", evidence.body_section(None, {}, sha="b" * 8, comment_url=""))
        self.assertEqual(second.count(evidence.SECTION_START), 1)
        self.assertIn("bbbbbbbb", second)
        self.assertNotIn("aaaaaaaa", second)
        self.assertTrue(second.rstrip().endswith("⏱️ Ablauf"))


if __name__ == "__main__":
    unittest.main()
