from __future__ import annotations

import dataclasses
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.ticketloop.test_decide import CONFIG
from ticketloop import flows, workspace


def git(repo: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "Agent",
        "GIT_AUTHOR_EMAIL": "a@x",
        "GIT_COMMITTER_NAME": "Agent",
        "GIT_COMMITTER_EMAIL": "a@x",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


class Trailers(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.origin, self.clone = root / "origin.git", root / "clone"
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.clone)], check=True, capture_output=True)
        (self.clone / "a.txt").write_text("a\n")
        git(self.clone, "add", "a.txt")
        git(self.clone, "commit", "--quiet", "-m", "base")
        git(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.pushed = git(self.clone, "rev-parse", "HEAD")
        self.config = dataclasses.replace(CONFIG, repo_dir=self.clone, token="")

    def commit(self, name: str, message: str) -> str:
        (self.clone / name).write_text(name)
        git(self.clone, "add", name)
        git(self.clone, "commit", "--quiet", "-m", message)
        return git(self.clone, "rev-parse", "HEAD")

    def test_every_new_commit_gets_the_trailers_merges_keep_their_shape_and_pushed_ones_stay(self) -> None:
        git(self.clone, "checkout", "--quiet", "-b", "side")
        self.commit("s.txt", "feat: side")
        git(self.clone, "checkout", "--quiet", "main")
        self.commit("m.txt", "feat: export as CSV (#482)")
        git(self.clone, "merge", "--quiet", "--no-ff", "-m", "Merge side", "side")
        head = git(self.clone, "rev-parse", "HEAD")
        tree = git(self.clone, "rev-parse", "HEAD^{tree}")

        trailers = [("Ticketloop-Run", "r1"), ("Ticketloop-Job", "implement"), ("Ticketloop-Agent", "fixer m$(rm -rf /)\nx")]
        new = workspace.add_trailers(self.config, head, trailers)

        self.assertNotEqual(new, head)
        self.assertEqual(git(self.clone, "rev-parse", f"{new}^{{tree}}"), tree)
        self.assertEqual(len(git(self.clone, "log", "-1", "--format=%P", new).split()), 2)
        messages = git(self.clone, "log", "--format=%B%x00", f"{self.pushed}..{new}").split("\x00")
        commits = [message.strip() for message in messages if message.strip()]
        self.assertEqual(len(commits), 3)
        for message in commits:
            self.assertIn("Ticketloop-Run: r1", message)
            self.assertIn("Ticketloop-Job: implement", message)
            # What the run reported is cut down to plain characters.
            self.assertIn("Ticketloop-Agent: fixer mrm -rf /x", message)
        self.assertIn("feat: export as CSV (#482)\n\nTicketloop-Run: r1", "\n".join(commits))
        self.assertEqual(git(self.clone, "log", "-1", "--format=%B", self.pushed), "base")

    def test_a_commit_that_names_its_run_keeps_its_message(self) -> None:
        head = self.commit("m.txt", "feat: x\n\nTicketloop-Run: earlier")
        self.assertEqual(workspace.add_trailers(self.config, head, [("Ticketloop-Run", "r2")]), head)

    def test_the_trailers_name_the_run_job_each_agent_once_and_the_core(self) -> None:
        ctx = flows.Context(config=self.config, github=None, run_id="r3", kind="implement", core="8ef53c4b1a2c3d4e")  # type: ignore[arg-type]
        agents = [{"role": "implementer", "model": "m1"}, {"role": "fixer", "model": "m1"}, {"role": "fixer", "model": "m1"}]
        self.assertEqual(
            flows.provenance_trailers(ctx, "implement", agents),
            [
                ("Ticketloop-Run", "r3"),
                ("Ticketloop-Job", "implement"),
                ("Ticketloop-Agent", "implementer m1"),
                ("Ticketloop-Agent", "fixer m1"),
                ("Ticketloop-Core", "8ef53c4b1a2c"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
