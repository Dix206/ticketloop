from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from tests.ticketloop.test_tick import project_config
from ticketloop import pool
from ticketloop.model import Action
from ticketloop.pool import PoolState, Want


def kinds(picked: dict[str, list[Action]]) -> dict[str, list[str]]:
    return {project: [f"{a.kind}#{a.target}" for a in actions] for project, actions in picked.items() if actions}


class Allocate(unittest.TestCase):
    def test_in_flight_work_goes_before_new_tickets_across_projects(self):
        wants = [Want("a", new=(Action("implement-issue", 1),)), Want("b", in_flight=(Action("review", 20),))]
        picked, _ = pool.allocate(wants, free=1, state=PoolState(), now=1000.0)
        self.assertEqual(kinds(picked), {"b": ["review#20"]})

    def test_the_project_waiting_longer_gets_its_in_flight_work_first(self):
        wants = [Want("a", in_flight=(Action("review", 1),)), Want("b", in_flight=(Action("review", 2),))]
        state = PoolState(waiting_since={"b": 500.0, "a": 800.0})
        picked, _ = pool.allocate(wants, free=1, state=state, now=1000.0)
        self.assertEqual(kinds(picked), {"b": ["review#2"]})

    def test_unmet_in_flight_work_keeps_its_waiting_time(self):
        wants = [Want("a", in_flight=(Action("review", 1), Action("pipeline-error-fix", 2)))]
        picked, state = pool.allocate(wants, free=1, state=PoolState(waiting_since={"a": 700.0}), now=1000.0)
        self.assertEqual(kinds(picked), {"a": ["review#1"]})
        self.assertEqual(state.waiting_since, {"a": 700.0})

    def test_met_in_flight_work_stops_waiting(self):
        wants = [Want("a", in_flight=(Action("review", 1),))]
        _, state = pool.allocate(wants, free=1, state=PoolState(waiting_since={"a": 700.0}), now=1000.0)
        self.assertEqual(state.waiting_since, {})

    def test_waiting_starts_now(self):
        wants = [Want("a", in_flight=(Action("review", 1),))]
        _, state = pool.allocate(wants, free=0, state=PoolState(), now=1000.0)
        self.assertEqual(state.waiting_since, {"a": 1000.0})

    def test_no_new_ticket_while_any_in_flight_work_waits(self):
        wants = [Want("a", in_flight=(Action("review", 1), Action("review", 2))), Want("b", new=(Action("implement-issue", 3),))]
        picked, _ = pool.allocate(wants, free=1, state=PoolState(), now=1000.0)
        self.assertEqual(kinds(picked), {"a": ["review#1"]})

    def test_new_tickets_go_round_robin_after_the_last_one(self):
        wants = [
            Want("a", new=(Action("implement-issue", 1), Action("implement-issue", 2))),
            Want("b", new=(Action("implement-issue", 3),)),
            Want("c"),
        ]
        picked, state = pool.allocate(wants, free=2, state=PoolState(last_new="a"), now=1000.0)
        self.assertEqual(kinds(picked), {"a": ["implement-issue#1"], "b": ["implement-issue#3"]})
        self.assertEqual(state.last_new, "a")

    def test_no_free_slot_starts_nothing(self):
        picked, _ = pool.allocate([Want("a", new=(Action("implement-issue", 1),))], free=0, state=PoolState(), now=1000.0)
        self.assertEqual(kinds(picked), {})

    def test_state_survives_a_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool.write_state(Path(tmp), PoolState(waiting_since={"a": 1.5}, last_new="b"))
            self.assertEqual(pool.read_state(Path(tmp)), PoolState(waiting_since={"a": 1.5}, last_new="b"))

    def test_a_missing_or_broken_state_file_starts_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / pool.POOL_FILE).write_text("{not json")
            self.assertEqual(pool.read_state(Path(tmp)), PoolState())


class ModelPauses(unittest.TestCase):
    def test_a_pause_holds_every_job_that_needs_the_model_until_it_ends(self):
        config = project_config("a")
        with tempfile.TemporaryDirectory() as tmp:
            pool.pause(Path(tmp), ["impl-model"], seconds=600, now=1000.0)
            paused = pool.paused_models(Path(tmp), 1200.0)
            actions = [Action("implement-issue", 1), Action("review", 2), Action("close-issue", 3), Action("update-branch", 4)]
            self.assertEqual([a.kind for a in pool.startable(actions, config, paused)], ["review", "close-issue", "update-branch"])
            self.assertEqual(pool.paused_models(Path(tmp), 1700.0), frozenset())

    def test_a_longer_pause_is_not_shortened(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool.pause(Path(tmp), ["m"], seconds=600, now=1000.0)
            pool.pause(Path(tmp), ["m"], seconds=60, now=1100.0)
            self.assertEqual(pool.paused_models(Path(tmp), 1500.0), frozenset({"m"}))

    def test_every_job_kind_names_its_models(self):
        config = project_config("a")
        self.assertEqual(pool.models_of("review", config), frozenset({"review-model"}))
        self.assertEqual(pool.models_of("resolve", config), frozenset({"resolve-model", "fix-model"}))
        self.assertEqual(pool.models_of("live-review", config), frozenset({"opus"}))
        config = replace(
            config, spec=replace(config.spec, models=replace(config.spec.models, branch_reviewer="b", verifier="v", describer="d"))
        )
        self.assertEqual(pool.models_of("epic-finish", config), frozenset({"b", "fix-model"}))
        self.assertEqual(pool.models_of("pr-describe", config), frozenset({"d"}))
        self.assertEqual(pool.models_of("live-review", config), frozenset({"v"}))
        self.assertEqual(pool.models_of("update-branch", config), frozenset())

    def test_a_review_pauses_the_adopted_reviews_model_too(self):
        config = project_config("a")
        config = replace(config, spec=replace(config.spec, models=replace(config.spec.models, reviewer_adopted="opus")))
        self.assertEqual(pool.models_of("review", config), frozenset({"review-model", "opus"}))


if __name__ == "__main__":
    unittest.main()
