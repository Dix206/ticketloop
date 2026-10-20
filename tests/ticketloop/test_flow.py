from __future__ import annotations

import unittest
from unittest import mock

from ticketloop import flow, observe
from ticketloop.flow import end, step, sub


class Execute(unittest.TestCase):
    def test_runs_from_the_start_to_an_end_and_reports_every_step(self):
        inner = flow.flow("inner", "Inner", [step("check", lambda s: "red" if s.append("check") is None else "", {"red": end("red")})])
        outer = flow.flow(
            "outer",
            "Outer",
            [
                step("first", lambda s: s.append("first") or "next", {"next": "inner"}),
                step(
                    "inner",
                    sub(inner, enter=lambda s: s.append("enter"), leave=lambda s, o: s.append(f"leave {o}")),
                    {"red": end("failed")},
                ),
            ],
        )
        events = []
        state: list[str] = []
        with mock.patch.object(observe, "OBSERVERS", [events.append]):
            self.assertEqual(flow.execute(outer, state, project="shop"), "failed")
        self.assertEqual(state, ["first", "enter", "check", "leave red"])
        ended = [(e.attrs["path"], e.attrs["outcome"]) for e in events if e.name == "step.ended"]
        self.assertEqual(ended, [(("outer", "first"), "next"), (("outer", "inner", "check"), "red"), (("outer", "inner"), "red")])

    def test_an_outcome_without_a_transition_is_a_flow_error(self):
        broken = flow.flow("x", "X", [step("a", lambda s: "surprise", {"ok": end("ok")})])
        with mock.patch.object(observe, "OBSERVERS", []), self.assertRaises(flow.FlowError):
            flow.execute(broken, None)

    def test_a_failing_observer_does_not_stop_the_flow(self):
        def broken(event):
            raise RuntimeError("down")

        simple = flow.flow("x", "X", [step("a", lambda s: "ok", {"ok": end("ok")})])
        with mock.patch.object(observe, "OBSERVERS", [broken]), mock.patch.object(observe, "log"):
            self.assertEqual(flow.execute(simple, None), "ok")

    def test_ends_are_listed_in_declaration_order(self):
        f = flow.flow("x", "X", [step("a", lambda s: "", {"x": end("green"), "y": "b"}), step("b", lambda s: "", {"z": end("red")})])
        self.assertEqual(f.ends(), ["green", "red"])


if __name__ == "__main__":
    unittest.main()
