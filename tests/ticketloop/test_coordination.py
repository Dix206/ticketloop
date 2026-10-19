from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from ticketloop import coordination as C


def pool(**kw) -> C.Pool:
    return C.Pool(**{"project": "veridu", "slots": 1, **kw})


class Settings(unittest.TestCase):
    def test_without_shared_env_one_slot_and_only_the_own_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(C.read_settings(Path(tmp), "veridu"), (1, ("veridu",)))

    def test_reads_slots_and_projects_and_adds_the_own_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "shared.env").write_text("# pool\nAGENT_GLOBAL_SLOTS=2\nAGENT_PROJECTS=rundruf, other\n")
            self.assertEqual(C.read_settings(Path(tmp), "veridu"), (2, ("rundruf", "other", "veridu")))

    def test_a_broken_slot_count_falls_back_to_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "shared.env").write_text("AGENT_GLOBAL_SLOTS=two\n")
            self.assertEqual(C.read_settings(Path(tmp), "veridu")[0], 1)


class Allocate(unittest.TestCase):
    def test_alone_a_project_fills_the_free_slots_in_flight_first(self):
        self.assertEqual(C.allocate(pool(slots=3), own_live=0, in_flight=2, new=5, now=100), (2, 1))

    def test_jobs_of_other_projects_take_slots(self):
        self.assertEqual(C.allocate(pool(slots=2, other_live=1), own_live=1, in_flight=1, new=1, now=100), (0, 0))

    def test_new_tickets_yield_to_any_waiting_in_flight_work_of_another_project(self):
        rival = C.Demand("rundruf", 1, since=500)
        self.assertEqual(C.allocate(pool(rivals=(rival,)), own_live=0, in_flight=0, new=3, now=100), (0, 0))

    def test_in_flight_work_waiting_longer_wins(self):
        rival = C.Demand("rundruf", 1, since=50)
        self.assertEqual(C.allocate(pool(rivals=(rival,), own_since=80), own_live=0, in_flight=1, new=0, now=100), (0, 0))
        self.assertEqual(C.allocate(pool(rivals=(rival,), own_since=20), own_live=0, in_flight=1, new=0, now=100), (1, 0))

    def test_in_flight_work_that_just_showed_up_waits_behind_an_older_rival(self):
        rival = C.Demand("rundruf", 1, since=90)
        self.assertEqual(C.allocate(pool(rivals=(rival,)), own_live=0, in_flight=1, new=0, now=100), (0, 0))

    def test_without_rivals_new_tickets_go_to_whoever_ticks_first(self):
        self.assertEqual(C.allocate(pool(), own_live=0, in_flight=0, new=2, now=100), (0, 1))


class Demand(unittest.TestCase):
    def read(self, base: Path, project: str) -> dict:
        return json.loads((base / "demand" / project).read_text())

    def test_waiting_time_keeps_running_across_ticks_and_ends_with_the_demand(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            C.write_demand(base, "veridu", unmet=1, now=100, previous=pool())
            first = C.read_pool(base, "veridu", now=200, live_units=lambda prefix: ())
            self.assertEqual(first.own_since, 100)
            C.write_demand(base, "veridu", unmet=2, now=200, previous=first)
            self.assertEqual(self.read(base, "veridu"), {"v": 1, "written": 200, "in_flight": 2, "since": 100})
            C.write_demand(base, "veridu", unmet=0, now=300, previous=first)
            self.assertIsNone(C.read_pool(base, "veridu", now=300, live_units=lambda prefix: ()).own_since)

    def test_reads_rivals_and_their_live_jobs_ignoring_stale_and_empty_demand(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "shared.env").write_text("AGENT_GLOBAL_SLOTS=2\nAGENT_PROJECTS=veridu,rundruf,old,idle\n")
            C.write_demand(base, "rundruf", unmet=1, now=1000, previous=pool())
            C.write_demand(base, "old", unmet=1, now=1000 - C.STALE_SEC - 1, previous=pool())
            C.write_demand(base, "idle", unmet=0, now=1000, previous=pool())
            units = {"rundruf-job-": {"review.pr4"}, "old-job-": set(), "idle-job-": {"implement.issue2"}}
            seen = C.read_pool(base, "veridu", now=1000, live_units=lambda prefix: units[prefix])
        self.assertEqual(seen.slots, 2)
        self.assertEqual(seen.other_live, 2)
        self.assertEqual(seen.rivals, (C.Demand("rundruf", 1, since=1000),))

    def test_a_broken_demand_file_counts_as_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "shared.env").write_text("AGENT_PROJECTS=rundruf\n")
            (base / "demand").mkdir()
            (base / "demand" / "rundruf").write_text("{not json")
            self.assertEqual(C.read_pool(base, "veridu", now=1000, live_units=lambda prefix: ()).rivals, ())


class Lock(unittest.TestCase):
    def test_a_second_tick_waits_and_gives_up_after_the_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with C.lock(base) as first:
                self.assertTrue(first)
                result = {}

                def second_tick():
                    with C.lock(base, timeout_sec=0.2, poll_sec=0.05) as held:
                        result["held"] = held

                # flock is per open file: a second open in another thread contends like a second process.
                thread = threading.Thread(target=second_tick)
                thread.start()
                thread.join()
            self.assertFalse(result["held"])

    def test_an_unusable_directory_means_no_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("")
            with C.lock(blocker / "pool") as held:
                self.assertIsNone(held)


if __name__ == "__main__":
    unittest.main()
