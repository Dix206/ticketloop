from __future__ import annotations

import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.test_decide import CONFIG
from tests.ticketloop.test_tick import core_config
from ticketloop import housekeeping, metrics, prices

# The shape of models.dev's catalogue, as opencode reads it.
CATALOGUE = {
    "opencode-go": {
        "models": {
            "deepseek-v4.1-flash": {"cost": {"input": 0.15, "output": 0.6, "cache_read": 0.003}},
            "gpt-6-luna": {"cost": {"input": 0.1, "output": 0.5, "cache_read": 0.01, "cache_write": 0.125, "tiers": [{"input": 0.2}]}},
        }
    },
    "anthropic": {"models": {"claude-opus-5-5": {"cost": {"input": 4, "output": 20, "cache_read": 0.2, "cache_write": 5}}, "odd": {}}},
}


class Prices(unittest.TestCase):
    def test_the_projects_opencode_models_and_every_anthropic_model_reasoning_at_output_price(self):
        found = prices.from_catalogue(CATALOGUE, ["opencode-go/deepseek-v4.1-flash", "opencode-go/unknown", "nope"])
        self.assertEqual(found["opencode-go/deepseek-v4.1-flash"], {"input": 0.15, "output": 0.6, "cache_read": 0.003, "reasoning": 0.6})
        self.assertEqual(found["claude-opus-5-5"]["cache_write"], 5.0)
        self.assertNotIn("opencode-go/unknown", found)
        self.assertNotIn("opencode-go/gpt-6-luna", found)  # not named by any project

    def test_the_file_keeps_hand_made_prices_and_overwrites_catalogue_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prices.write(root, {"own/model": {"input": 9.0, "output": 9.0}}, keep={})
            prices.write(root, prices.from_catalogue(CATALOGUE, ["opencode-go/deepseek-v4.1-flash"]), keep=prices.load(root))
            loaded = prices.load(root)
        self.assertEqual(loaded["own/model"]["reasoning"], 9.0)
        self.assertEqual(loaded["opencode-go/deepseek-v4.1-flash"]["input"], 0.15)

    def test_the_catalogue_is_fetched_with_our_own_user_agent(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *args):
                return b'{"anthropic": {"models": {}}}'

        with mock.patch.object(prices.urllib.request, "urlopen", return_value=Response()) as urlopen:
            self.assertEqual(prices.fetch(), {"anthropic": {"models": {}}})
        self.assertEqual(urlopen.call_args.args[0].get_header("User-agent"), prices.USER_AGENT)

    def test_a_broken_file_means_no_prices(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / prices.FILE_NAME).write_text("models: [")
            self.assertEqual(prices.load(Path(tmp)), {})

    def test_the_tick_writes_prices_with_the_token_counters_labels(self):
        text = metrics.tick_text(projects=[], slots=1, live={}, pauses={}, firewall_active=None, now=1, model_prices={"m": {"input": 0.15}})
        self.assertIn('ticketloop_model_price_usd_per_mtoken{gen_ai_request_model="m",ticketloop_token_type="input"} 0.15', text)


class Housekeeping(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        home = self.root / "projects" / "shop"
        self.config = dataclasses.replace(CONFIG, project="shop", runs_dir=home / "runs", logs_dir=home / "logs")
        self.core = dataclasses.replace(core_config(self.root), raw_retention_days=14)
        self.now = time.time()
        self.old = self.now - 20 * 86400

    def make(self, path: Path, *, age: float | None = None, size: int = 10) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        if age is not None:
            os.utime(path, (age, age))
        return path

    def test_old_runs_logs_and_transcripts_go_a_run_with_one_fresh_file_stays(self):
        old_run = self.config.runs_dir / "issue1.r1"
        self.make(old_run / "steps" / "001-prepare.json", age=self.old)
        os.utime(old_run / "steps", (self.old, self.old))
        os.utime(old_run, (self.old, self.old))
        busy_run = self.config.runs_dir / "issue2.r2"
        self.make(busy_run / "steps" / "001-prepare.json", age=self.old)
        self.make(busy_run / "steps" / "002-agent.json")  # written now: the job is live
        old_log = self.make(self.config.logs_dir / "issue1.r1.log", age=self.old)
        old_transcript = self.make(self.config.logs_dir / "transcripts" / "issue1.r1.jsonl", age=self.old)
        new_log = self.make(self.config.logs_dir / "issue2.r2.log", size=50)
        build_log = self.make(self.core.logs_dir / "build-base.20260901.log", age=self.old)

        metrics_dir = self.root / "metrics"
        metrics_dir.mkdir()
        with mock.patch.dict("os.environ", {"TICKETLOOP_ROOT": str(self.root)}):
            housekeeping.run(self.core, [self.config], now=self.now)
            text = (metrics_dir / "housekeeping.prom").read_text()

        for gone in (old_run, old_log, old_transcript, build_log):
            self.assertFalse(gone.exists(), gone)
        for kept in (busy_run, new_log):
            self.assertTrue(kept.exists(), kept)
        self.assertIn('ticketloop_raw_bytes{project="shop",kind="logs"} 50', text)
        self.assertIn('ticketloop_raw_bytes{project="shop",kind="runs"} 20', text)

    def test_it_sweeps_at_most_once_an_hour_and_zero_days_keeps_everything(self):
        log = self.make(self.config.logs_dir / "a.log", age=self.old)
        housekeeping.run(dataclasses.replace(self.core, raw_retention_days=0), [self.config], now=self.now)
        self.assertTrue(log.exists())
        housekeeping.run(self.core, [self.config], now=self.now + 60)  # within the hour: no sweep
        self.assertTrue(log.exists())
        housekeeping.run(self.core, [self.config], now=self.now + housekeeping.EVERY_SEC + 1)
        self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
