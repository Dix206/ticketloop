from __future__ import annotations

import dataclasses
import subprocess
import sys
import unittest
from pathlib import Path

from ticketloop import graph
from ticketloop.lifecycles import LIFECYCLES, STANDALONE_PR, SUB_PR

from .test_decide import CONFIG

ROOT = Path(__file__).resolve().parents[2]
SUPERVISOR = dataclasses.replace(CONFIG, spec=dataclasses.replace(CONFIG.spec, sub_pr_merge="supervisor"))
AUTO_MERGE = dataclasses.replace(CONFIG, spec=dataclasses.replace(CONFIG.spec, sub_pr_merge="auto-merge"))


class DiagramTest(unittest.TestCase):
    def test_every_lifecycle_is_one_mermaid_flowchart(self) -> None:
        for lc in LIFECYCLES:
            text = graph.diagram(lc)
            self.assertTrue(text.startswith("```mermaid\nflowchart TD\n"), lc.name)
            self.assertTrue(text.endswith("\n```"), lc.name)

    def test_shapes_follow_the_kind(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn('[["review"]]', text)  # a job
        self.assertIn('[/"discard"/]', text)  # an action
        self.assertIn('{{"needs-human"}}', text)

    def test_the_core_picture_names_limits_and_strategies(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn("limit: review_rounds", text)
        self.assertIn("[merge.sub_pr = supervisor]", text)

    def test_a_project_picture_keeps_only_its_strategy_with_its_values(self) -> None:
        supervisor = graph.diagram(SUB_PR, SUPERVISOR)
        self.assertIn("merge-sub-pr", supervisor)
        self.assertIn(f"max {SUPERVISOR.review_rounds}", supervisor)
        self.assertNotIn("merge.sub_pr =", supervisor)
        self.assertNotIn("merge-sub-pr", graph.diagram(SUB_PR, AUTO_MERGE))

    def test_outside_events_are_drawn(self) -> None:
        self.assertIn("outside the loop", graph.diagram(STANDALONE_PR))

    def test_labels_cannot_break_the_mermaid_syntax(self) -> None:
        self.assertEqual(graph._text('a "b" <c> | d'), "a #quot;b#quot; #lt;c#gt; #124; d")


class TableTest(unittest.TestCase):
    def test_every_transition_has_a_row_with_its_source_line(self) -> None:
        text = graph.table(SUB_PR)
        rows = [line for line in text.splitlines() if line.startswith("| ") and "lifecycles.py:" in line]
        self.assertEqual(len(rows), sum(len(state.transitions) for state in SUB_PR.states))
        first = SUB_PR.states[0].transitions[0].line
        self.assertIn(f"`ticketloop/lifecycles.py:{first}`", text)

    def test_source_lines_can_link(self) -> None:
        line = SUB_PR.states[0].transitions[0].line
        self.assertIn(f"](../x.py#L{line})", graph.table(SUB_PR, source_link="../x.py"))


class RenderTest(unittest.TestCase):
    def test_a_project_picture_states_its_strategies(self) -> None:
        text = graph.render(SUPERVISOR, core_version="0123456789abcdef")
        self.assertTrue(text.startswith(graph.HEADER))
        self.assertIn("# Agent loop flows: shop", text)
        self.assertIn("(0123456789ab)", text)
        self.assertIn("merged by: `supervisor`", text)
        for lc in LIFECYCLES:
            self.assertIn(f"## {lc.title}", text)

    def test_the_committed_core_picture_is_current(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "ticketloop", "graph", "--source-link", "../../ticketloop/lifecycles.py",
             "--out", "docs/flows/lifecycles.md", "--check"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_local_configuration_can_be_drawn(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "ticketloop", "graph", "--config", "examples/criteria-driven"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )  # fmt: skip
        self.assertIn("# Agent loop flows: criteria-driven", result.stdout)


if __name__ == "__main__":
    unittest.main()
