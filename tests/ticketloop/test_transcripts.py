from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ticketloop import observe, transcripts

TOKEN = "sk-ant-oat01-" + "x" * 40


class Redact(unittest.TestCase):
    def test_known_values_secret_shapes_and_secret_assignments_go(self) -> None:
        text = f'key {TOKEN}; gh ghp_{"a" * 36}; DATABASE_PASSWORD=hunter22 and "apiKey": "abc123" but port=5432 and the word token stays'
        out = transcripts.redact(text + " mysecretvalue99", ["mysecretvalue99"])
        for secret in (TOKEN, "ghp_", "hunter22", "abc123", "mysecretvalue99"):
            self.assertNotIn(secret, out)
        self.assertIn("port=5432", out)
        self.assertIn("the word token stays", out)
        self.assertIn('"apiKey": [redacted]', out)


class Write(unittest.TestCase):
    def setUp(self) -> None:
        transcripts._current = None
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "run.env").write_text(f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}\n")
        patch = mock.patch.dict("os.environ", {"TICKETLOOP_RUN_ENV_FILE": str(self.tmp / "run.env"), "OTEL_EXPORTER_OTLP_ENDPOINT": ""})
        patch.start()
        self.addCleanup(patch.stop)
        self.job_dir = self.tmp / "runs" / "pr7.r1"
        self.job_dir.mkdir(parents=True)
        self.source = self.job_dir / "agent-claude.1.transcript.jsonl"
        entries = [{"kind": "tool", "tool": "Bash", "text": "cat run.env"}, {"kind": "result", "text": f"TOKEN={TOKEN}"}]
        self.source.write_text("".join(json.dumps(e) + "\n" for e in entries))

    def run_job(self, *, transcripts_on: bool = True) -> Path:
        observe.emit("job.started", "shop", kind="review", target=7, run_id="r1", job_id="review.pr7", runtime_max_sec=60)
        observe.emit(
            "agent.ended",
            "shop",
            usage={"role": "claude", "model": "opus"},
            transcript=self.source,
            transcripts=transcripts_on,
            log_dir=self.tmp / "logs",
        )
        observe.emit("segment.ended", "shop", kind="review", key="pr7", run_id="r1", ok=True, outcome="ok", seconds=1)
        observe.emit("job.ended", "shop", kind="review", target=7, run_id="r1", result="x", crashed=False, seconds=1)
        return self.tmp / "logs" / "transcripts" / "pr7.r1.jsonl"

    def test_each_entry_is_one_redacted_line_with_the_run_and_role(self) -> None:
        lines = [json.loads(line) for line in self.run_job().read_text().splitlines()]
        self.assertEqual([line["entry"] for line in lines], ["tool", "result"])
        self.assertEqual((lines[0]["run"], lines[0]["role"], lines[0]["model"], lines[0]["tool"]), ("r1", "claude", "opus", "Bash"))
        self.assertNotIn(TOKEN, lines[1]["text"])

    def test_a_project_without_transcripts_writes_nothing(self) -> None:
        self.assertFalse(self.run_job(transcripts_on=False).exists())


if __name__ == "__main__":
    unittest.main()
