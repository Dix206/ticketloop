from __future__ import annotations

import unittest

from ticketloop import flow as fl
from ticketloop.jobflows import ALL_FLOWS, JOB_FLOWS
from ticketloop.model import JOB_KINDS
from ticketloop.structure import flow_problems, workflow_problems


class FlowProblemsTest(unittest.TestCase):
    def test_the_declared_flows_have_no_structural_problems(self) -> None:
        self.assertEqual(flow_problems(ALL_FLOWS, JOB_FLOWS, JOB_KINDS), [])

    def test_every_step_knows_its_line(self) -> None:
        for f in ALL_FLOWS:
            for st in f.steps:
                self.assertGreater(st.line, 0, f"{f.name}.{st.name}")

    def test_every_job_the_tick_starts_runs_a_flow(self) -> None:
        self.assertEqual(set(JOB_FLOWS), set(JOB_KINDS))

    def test_the_branch_review_ends_in_the_hard_gate(self) -> None:
        review = next(f for f in ALL_FLOWS if f.name == "branch-review")
        self.assertEqual(review.step("commit").target("done"), "gate")
        self.assertIsNotNone(review.step("gate").sub)

    def test_broken_flows_are_reported(self) -> None:
        inner = fl.flow("inner", "Inner", [fl.step("a", lambda s: "", {"x": fl.end("green"), "y": fl.end("red")}, label="a")])
        broken = fl.flow(
            "outer",
            "Outer",
            [
                fl.step("a", lambda s: "", {"next": "b", "odd": "nowhere"}, label="a"),
                fl.step("b", lambda s: "", {"again": "a", "done": fl.end("ok")}, label=""),
                fl.step("c", fl.sub(inner), {"green": fl.end("ok")}, label="c"),
            ],
        )
        self.assertEqual(
            flow_problems([broken, inner], {"job": ["outer"], "other": ["gone"]}, ["job", "other", "lost"]),
            [
                "outer.a: outcome 'odd' leads to unknown step 'nowhere'",
                "outer.b: no label",
                "outer.c: no transition for inner's end 'red'",
                "outer.c: unreachable from 'a'",
                "outer: loop a → b has no limit",
                "job lost: runs no flow",
                "job other: unknown flow 'gone'",
            ],
        )


class WorkflowProblemsTest(unittest.TestCase):
    def test_the_workflows_of_the_core_are_sound_and_bound(self) -> None:
        self.assertEqual(workflow_problems(), [])


if __name__ == "__main__":
    unittest.main()
