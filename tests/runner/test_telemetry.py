from __future__ import annotations

import json
import unittest
from pathlib import Path

from runner.agents import AgentResult, hit_rate_limit, last_json_block
from runner.telemetry import PROMPT_MAX, TEXT_MAX, Reader

# Real streams of Claude Code 2.1 and opencode 1.18, reduced to the fields the reader looks at.
FIXTURES = Path(__file__).parent / "fixtures"


def read(cli: str, name: str) -> tuple[Reader, list[str]]:
    reader = Reader(cli)
    shown = [line for raw in (FIXTURES / name).read_text().splitlines() if (line := reader.line(raw))]
    return reader, shown


class ClaudeStream(unittest.TestCase):
    def test_tokens_and_cost_come_from_the_final_event(self) -> None:
        reader, _ = read("claude", "claude-stream.jsonl")
        usage = reader.usage(seconds=4.5, exit_code=0)
        self.assertEqual(usage["model"], "claude-haiku-4-5-20251001")
        self.assertEqual(usage["tokens"], {"input": 934, "output": 232, "reasoning": 86, "cache_read": 51938, "cache_write": 10154})
        self.assertAlmostEqual(usage["cost_usd"], 0.027596, places=5)
        self.assertEqual((usage["turns"], usage["tool_calls"], usage["denied"]), (2, {"Read": 1}, []))

    def test_the_verdict_still_reads_from_the_agents_words(self) -> None:
        reader, shown = read("claude", "claude-stream.jsonl")
        self.assertEqual(last_json_block(reader.text), {"ok": True})
        arrow = next(line for line in shown if "→ Read /vol/work/notes.txt" in line)
        self.assertRegex(arrow, r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\] → Read /vol/work/notes\.txt$")
        self.assertEqual([entry["kind"] for entry in reader.transcript], ["tool", "result", "text"])

    def test_every_transcript_entry_carries_the_time_it_arrived(self) -> None:
        reader, _ = read("opencode", "opencode-stream.jsonl")
        self.assertTrue(reader.transcript)
        self.assertTrue(all(entry["ts"] > 0 for entry in reader.transcript))

    def test_without_the_final_event_the_per_message_usage_counts_once_per_message(self) -> None:
        reader = Reader("claude")
        message = {"id": "m1", "content": [], "usage": {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": 100}}
        for _ in range(2):  # Claude repeats the message's usage on every content block
            reader.line(json.dumps({"type": "assistant", "message": message}))
        self.assertEqual(reader.usage(seconds=1, exit_code=124)["tokens"]["cache_read"], 100)

    def test_refusals_and_a_failed_run(self) -> None:
        reader = Reader("claude")
        reader.line(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": True,
                    "result": "Claude usage limit reached. Resets at 5pm",
                    "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "cat .env"}}],
                }
            )
        )
        self.assertEqual(reader.usage(seconds=1, exit_code=1)["denied"], [{"tool": "Bash", "target": "cat .env"}])
        self.assertTrue(hit_rate_limit(AgentResult(1, reader.text)))


class OpencodeStream(unittest.TestCase):
    def test_tokens_are_summed_over_the_steps_and_a_refused_read_is_counted(self) -> None:
        reader, shown = read("opencode", "opencode-stream.jsonl")
        usage = reader.usage(seconds=3, exit_code=0)
        self.assertEqual(usage["tokens"], {"input": 27556, "output": 190, "reasoning": 0, "cache_read": 30848, "cache_write": 0})
        self.assertEqual((usage["turns"], usage["tool_calls"]), (2, {"read": 2}))
        self.assertEqual(usage["denied"], [{"tool": "read", "target": "/vol/work/.env"}])
        self.assertIn("  ✗ refused by a permission rule", "\n".join(shown))
        self.assertIn(".env was blocked", reader.text)

    def test_a_provider_error_is_text_for_the_rate_limit_check(self) -> None:
        reader, shown = read("opencode", "opencode-error.jsonl")
        self.assertEqual(shown, ["[opencode] APIError 429: Rate limit exceeded. Try again later."])
        self.assertTrue(hit_rate_limit(AgentResult(1, reader.text)))

    def test_a_refused_env_read_is_flagged_and_refused_and_a_quoted_one_gets_through(self) -> None:
        reader, _ = read("opencode", "opencode-stream.jsonl")
        self.assertEqual(reader.usage(seconds=1, exit_code=0)["flagged"], [{"tool": "read", "target": "/vol/work/.env", "refused": True}])
        sneaky = Reader("opencode")
        tool = {"tool": "bash", "state": {"status": "completed", "input": {"command": "cat .e''nv"}, "output": "SECRET=abc"}}
        sneaky.line(json.dumps({"type": "tool_use", "part": tool}))
        self.assertEqual(sneaky.usage(seconds=1, exit_code=0)["flagged"], [{"tool": "bash", "target": "cat .e''nv", "refused": False}])
        self.assertIn("flagged", [entry["kind"] for entry in sneaky.transcript])

    def test_a_line_that_is_not_json_is_kept(self) -> None:
        reader = Reader("opencode")
        self.assertEqual(reader.line("Warning: something\n"), "Warning: something")
        self.assertEqual(reader.text, "Warning: something")


class Prompt(unittest.TestCase):
    def test_the_prompt_heads_the_transcript_whole_and_is_not_the_agents_words(self) -> None:
        reader, _ = read("claude", "claude-stream.jsonl")
        reader.prompt("Fix the bug.\n" + "x" * (TEXT_MAX * 2))
        self.assertEqual([entry["kind"] for entry in reader.transcript], ["prompt", "tool", "result", "text"])
        self.assertEqual(len(reader.transcript[0]["text"]), len("Fix the bug.\n") + TEXT_MAX * 2)
        self.assertNotIn("Fix the bug.", reader.text)

    def test_an_oversized_prompt_is_cut_in_bytes_and_says_so(self) -> None:
        reader = Reader("opencode")
        reader.prompt("ä" * PROMPT_MAX)
        text = reader.transcript[0]["text"]
        self.assertLessEqual(len(text.encode("utf-8")), PROMPT_MAX + 40)
        self.assertTrue(text.endswith(f"[… {PROMPT_MAX} more bytes]"))


if __name__ == "__main__":
    unittest.main()
