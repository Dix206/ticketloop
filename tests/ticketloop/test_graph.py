from __future__ import annotations

import dataclasses
import subprocess
import sys
import unittest
from pathlib import Path

from ticketloop import graph
from ticketloop.jobflows import GATE, IMPLEMENT
from ticketloop.lifecycles import LIFECYCLES, STANDALONE_PR, SUB_PR

from .test_decide import CONFIG

ROOT = Path(__file__).resolve().parents[2]
SUPERVISOR = dataclasses.replace(CONFIG, spec=dataclasses.replace(CONFIG.spec, sub_pr_merge="supervisor"))
AUTO_MERGE = dataclasses.replace(CONFIG, spec=dataclasses.replace(CONFIG.spec, sub_pr_merge="auto-merge"))


class DiagramTest(unittest.TestCase):
    def test_every_lifecycle_is_one_mermaid_state_diagram(self) -> None:
        for lc in LIFECYCLES:
            text = graph.diagram(lc)
            self.assertIn("```mermaid\n" + graph.INIT, text, lc.name)
            self.assertIn("stateDiagram-v2", text, lc.name)
            self.assertIn("classDef state fill:#fafafa", text, lc.name)
            self.assertNotIn("flowchart", text, lc.name)
            self.assertTrue(text.endswith("\n```"), lc.name)

    def test_shapes_follow_the_kind(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn('state "resolve" as resolve', text)  # a job
        self.assertIn("resolve : Job", text)
        self.assertIn('state "discard" as discard', text)  # an action
        self.assertIn("discard : Abschluss", text)
        self.assertIn("needsHuman : Abschluss", text)
        self.assertIn("class resolve", text)

    def test_the_start_is_a_chain_of_questions(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn("[*] --> qParked", text)
        self.assertIn("qParked --> parked : ja", text)
        self.assertIn("qParked --> qConflicted : nein", text)

    def test_the_core_picture_names_limits_and_strategies(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn("review rounds left, limit: review_rounds", text)
        self.assertIn("mergeable, [merge.sub_pr = supervisor]", text)

    def test_a_project_picture_keeps_only_its_strategy_with_its_values(self) -> None:
        supervisor = graph.diagram(SUB_PR, SUPERVISOR)
        self.assertIn("merge-sub-pr", supervisor)
        self.assertIn(f"review rounds left, max {SUPERVISOR.review_rounds}", supervisor)
        self.assertNotIn("mergeable, [merge.sub_pr", supervisor)
        self.assertNotIn("merge-sub-pr", graph.diagram(SUB_PR, AUTO_MERGE))

    def test_the_rest_state_other_is_not_drawn(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertNotIn('state "other"', text)

    def test_outside_events_sit_in_the_state_line(self) -> None:
        text = graph.diagram(STANDALONE_PR)
        self.assertIn("von außen", text)
        self.assertNotIn("outside the loop", text)

    def test_a_jobs_outcome_edges_carry_the_words_from_the_declaration(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn("resolve --> unreviewed : fixed", text)
        self.assertIn("resolve --> conflicted : still dirty", text)
        self.assertIn("review --> reviewRed : red", text)

    def test_labels_cannot_break_the_mermaid_syntax(self) -> None:
        self.assertEqual(graph._text('a "b" <c> | d'), "a #quot;b#quot; #lt;c#gt; #124; d")


class OverviewTest(unittest.TestCase):
    def test_lifecycles_are_nodes_with_the_switches_as_edges(self) -> None:
        text = graph.overview(LIFECYCLES)
        self.assertIn("stateDiagram-v2", text)
        self.assertIn('state "Ticket" as ticket', text)
        self.assertIn("ticket --> subPr : implement, unreviewed", text)
        self.assertIn("subPr --> epic : merge-sub-pr, in-progress", text)
        self.assertIn("class ticket ticket", text)

    def test_lifecycles_without_incoming_edges_say_von_außen(self) -> None:
        text = graph.overview(LIFECYCLES)
        self.assertIn("mergedIssue : von außen", text)
        self.assertIn("flowsPr : von außen", text)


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


class FlowPictureTest(unittest.TestCase):
    def test_a_flow_is_one_mermaid_state_diagram_with_its_ends(self) -> None:
        text = graph.flow_diagram(GATE)
        self.assertIn("```mermaid\n" + graph.INIT, text)
        self.assertIn("stateDiagram-v2", text)
        for outcome in GATE.ends():
            self.assertIn(f'state "{outcome}" as', text)

    def test_shapes_follow_what_a_step_does(self) -> None:
        self.assertIn("fix : Agent", graph.flow_diagram(GATE))  # an agent
        self.assertIn("round : rounds left, progress made?", graph.flow_diagram(GATE))  # the supervisor's own
        self.assertIn("gate : Job", graph.flow_diagram(IMPLEMENT))  # a flow as a step

    def test_limits_by_name_in_the_core_by_value_in_a_project(self) -> None:
        self.assertIn("fix, limit: gate_rounds", graph.flow_diagram(GATE))
        self.assertIn(f"fix, max {CONFIG.gate_rounds}", graph.flow_diagram(GATE, CONFIG))

    def test_lifecycle_tables_link_jobs_to_their_flow(self) -> None:
        self.assertIn("[`review`](#review)", graph.table(SUB_PR))
        text = graph.render()
        self.assertNotIn("<a id=", text)
        self.assertIn("### review", text)
        self.assertIn("| `epic-finish`, `pr-finish` | [branch-review](#branch-review) |", text)

    def test_a_project_picture_names_no_core_source_lines(self) -> None:
        self.assertNotIn("jobflows.py:", graph.render(SUPERVISOR))
        self.assertIn("jobflows.py:", graph.render())


class RenderTest(unittest.TestCase):
    def test_a_project_picture_states_its_strategies(self) -> None:
        text = graph.render(SUPERVISOR, core_version="0123456789abcdef")
        self.assertTrue(text.startswith(graph.HEADER))
        self.assertIn("# Agent loop flows: shop", text)
        self.assertIn("(0123456789ab)", text)
        self.assertIn("merged by: `supervisor`", text)
        self.assertIn("## Legend", text)
        self.assertIn("## Overview", text)
        for lc in LIFECYCLES:
            self.assertIn(f"## {lc.title}", text)

    def test_the_committed_core_picture_is_current(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "ticketloop", "graph", "--source-link", "../../ticketloop/lifecycles.py",
             "--out", "docs/flows/README.md", "--check"],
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
