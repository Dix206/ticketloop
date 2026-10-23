from __future__ import annotations

import dataclasses
import subprocess
import sys
import unittest
from pathlib import Path

from ticketloop import graph
from ticketloop.jobflows import GATE, IMPLEMENT, REVIEW
from ticketloop.lifecycles import LIFECYCLES, STANDALONE_PR, SUB_PR

from .test_decide import CONFIG

ROOT = Path(__file__).resolve().parents[2]
SUPERVISOR = dataclasses.replace(CONFIG, spec=dataclasses.replace(CONFIG.spec, sub_pr_merge="supervisor"))
AUTO_MERGE = dataclasses.replace(CONFIG, spec=dataclasses.replace(CONFIG.spec, sub_pr_merge="auto-merge"))


class DiagramTest(unittest.TestCase):
    def test_every_lifecycle_is_one_mermaid_flowchart(self) -> None:
        for lc in LIFECYCLES:
            text = graph.diagram(lc)
            self.assertIn("```mermaid\n" + graph.INIT, text, lc.name)
            self.assertIn("flowchart TB", text, lc.name)
            self.assertIn("classDef state fill:#fafafa", text, lc.name)
            self.assertTrue(text.endswith("\n```"), lc.name)

    def test_shapes_follow_the_kind(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn('resolve[["resolve<br/><small>Job</small>"]]', text)  # a job: subprocess
        self.assertIn('subPr[["Sub-PR', graph.diagram(LIFECYCLES[0]))  # another lifecycle: subprocess
        self.assertIn('discard("discard<br/><small>Abschluss</small>")', text)  # an action
        self.assertIn('needsHuman("needs-human<br/><small>Abschluss</small>")', text)
        self.assertIn('qParked{"Does it need a human, or is a<br/>job running?"}', text)  # a question: diamond
        self.assertIn("class resolve", text)

    def test_the_start_is_a_chain_of_questions(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn("startNode --> qParked", text)
        self.assertIn("qParked -->|yes| parked", text)
        self.assertIn("qParked -->|no| qConflicted", text)

    def test_the_core_picture_names_limits_and_strategies(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn('qReviewRedG1{"Are review rounds left?<br/><small>limit: review_rounds</small>"}', text)
        self.assertIn("reviewGreen -->|mergeable, #91;merge.sub_pr = supervisor#93;| mergeSubPr", text)

    def test_a_project_picture_keeps_only_its_strategy_with_its_values(self) -> None:
        supervisor = graph.diagram(SUB_PR, SUPERVISOR)
        self.assertIn("merge-sub-pr", supervisor)
        self.assertIn(
            f'qReviewRedG1{{"Are review rounds left?<br/><small>max {SUPERVISOR.review_rounds}</small>"}}',
            supervisor,
        )
        self.assertNotIn("mergeable, #91;merge.sub_pr", supervisor)
        self.assertNotIn("mergeSubPr", graph.diagram(SUB_PR, AUTO_MERGE))

    def test_the_rest_state_other_is_not_drawn(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertNotIn('other("', text)

    def test_outside_events_sit_in_the_state_line(self) -> None:
        text = graph.diagram(STANDALONE_PR)
        self.assertIn("von außen", text)
        self.assertNotIn("outside the loop", text)

    def test_a_jobs_outcome_edges_carry_the_words_from_the_declaration(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn("resolve -->|fixed| unreviewed", text)
        self.assertIn("resolve -->|still dirty| conflicted", text)
        self.assertIn("review -->|red| reviewRed", text)

    def test_long_questions_wrap_onto_a_second_line(self) -> None:
        self.assertIn(
            'qPullable{"Is the ticket ready and valid,<br/>with no open PR or blocker, and<br/>not paused?"}',
            graph.diagram(LIFECYCLES[0]),
        )

    def test_every_guard_has_a_question(self) -> None:
        labels = set()
        for lifecycle in LIFECYCLES:
            for state in lifecycle.states:
                labels.add(state.when.label)
                for transition in state.transitions:
                    labels.add(transition.guard.label)
        for label in labels:
            self.assertIn(label, graph.QUESTIONS, label)
            self.assertTrue(graph.QUESTIONS[label].endswith("?"), label)

    def test_labels_cannot_break_the_mermaid_syntax(self) -> None:
        self.assertEqual(
            graph._text('a "b" <c> | d: e [f]'),
            "a #quot;b#quot; #lt;c#gt; #124; d: e #91;f#93;",
        )

    def test_descriptions_stay_in_their_node(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn("wartet: otherwise", text)
        self.assertIn("<br/><small>", text)

    def test_click_targets_and_labels_survive_hyphens(self) -> None:
        text = graph.diagram(SUB_PR)
        self.assertIn('click reviewFix "#review-fix" "review-fix"', text)


class OverviewTest(unittest.TestCase):
    def test_lifecycles_are_nodes_with_the_switches_as_edges(self) -> None:
        text = graph.overview(LIFECYCLES)
        self.assertIn("flowchart LR", text)
        self.assertIn('ticket("Ticket")', text)
        self.assertIn("ticket -->|implement, unreviewed| subPr", text)
        self.assertIn("subPr -->|merge-sub-pr, in-progress| epic", text)
        self.assertIn("class ticket ticket", text)

    def test_lifecycles_without_incoming_edges_say_von_außen(self) -> None:
        text = graph.overview(LIFECYCLES)
        self.assertIn("mergedIssue(\"Issue whose PR was merged<br/><small>von außen", text)
        self.assertIn("flowsPr(\"Flows-PR", text)
        self.assertIn("von außen", text)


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
    def test_a_flow_is_one_mermaid_flowchart_with_its_ends(self) -> None:
        text = graph.flow_diagram(GATE)
        self.assertIn("```mermaid\n" + graph.INIT, text)
        self.assertIn("flowchart TB", text)
        for outcome in GATE.ends():
            self.assertIn(f'{graph._end_id(outcome)}("{outcome}<br/><small>Job-Ende</small>")', text)

    def test_a_self_loop_uses_dagre_because_elk_cannot_draw_it(self) -> None:
        text = graph.flow_diagram(REVIEW)
        self.assertIn(graph.INIT_DAGRE, text)
        self.assertNotIn(graph.INIT, text)
        self.assertIn("reviewer -->|no-verdict, 2 attempts| reviewer", text)

    def test_shapes_follow_what_a_step_does(self) -> None:
        self.assertIn('fix{{"fix<br/><small>Agent</small>"}}', graph.flow_diagram(GATE))  # an agent: hexagon
        self.assertIn(
            'round("round<br/><small>rounds left, progress made?</small>")',
            graph.flow_diagram(GATE),
        )  # the supervisor's own
        self.assertIn('gate[["gate<br/><small>Job</small>"]]', graph.flow_diagram(IMPLEMENT))  # a flow as a step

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


class TickPictureTest(unittest.TestCase):
    def test_every_lifecycle_is_an_item_kind(self) -> None:
        text = graph.tick_diagram()
        for lc in LIFECYCLES:
            self.assertIn(graph._split_title(lc.title), text, lc.name)
            self.assertIn(graph._camel(lc.name), text, lc.name)

    def test_the_pass_starts_at_the_trigger(self) -> None:
        self.assertIn("startNode --> trigger", graph.tick_diagram())

    def test_the_questions_follow_the_order_the_tick_walks_the_snapshot(self) -> None:
        text = graph.tick_diagram()
        self.assertIn("askMerged -->|no| askTickets", text)
        self.assertIn("askTickets -->|no| askPulls", text)
        self.assertIn("askPullsWhere -->|into its epic| subPr", text)
        self.assertIn("askPullsWhere -->|into the integration branch| standalonePr", text)
        self.assertIn("askEpics -->|no| askFlows", text)
        self.assertIn("askFlows -->|no| nothing", text)

    def test_a_yes_ends_the_walk_in_the_lifecycle(self) -> None:
        text = graph.tick_diagram()
        for node in ("mergedIssue", "ticket", "epic", "flowsPr"):
            self.assertIn(f"-->|yes| {node}", text, node)
        self.assertIn("-->|into its epic| subPr", text)
        self.assertIn("-->|into the integration branch| standalonePr", text)
        for node in ("mergedIssue", "ticket", "subPr", "standalonePr", "epic", "flowsPr"):
            self.assertNotIn(f"{node} -->", text, node)

    def test_the_tick_section_comes_before_the_overview(self) -> None:
        text = graph.render()
        self.assertLess(text.index("## Tick"), text.index("## Overview"))
        self.assertIn(graph.TICK.note, text)


class RenderTest(unittest.TestCase):
    def test_a_project_picture_states_its_strategies(self) -> None:
        text = graph.render(SUPERVISOR, core_version="0123456789abcdef")
        self.assertTrue(text.startswith(graph.HEADER))
        self.assertIn("# Agent loop flows: shop", text)
        self.assertIn("(0123456789ab)", text)
        self.assertIn("merged by: `supervisor`", text)
        self.assertIn("## Legend", text)
        self.assertIn("## Tick", text)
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

    def test_the_committed_example_picture_is_current(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "ticketloop", "graph", "--config", "examples/spec-driven",
             "--out", "docs/flows/example/FLOWS.md", "--html", "docs/flows/example/FLOWS.html", "--check"],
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
