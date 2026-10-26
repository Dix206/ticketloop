from __future__ import annotations

import unittest

from ticketloop import workflow
from ticketloop.workflow import ACTION, END, NOTHING, QUESTION, SUBFLOW, WorkflowError, parse, problems

SMALL = """# Klein

Einleitung.

```mermaid
flowchart LR
    ask{"Frage?"}
    do("Tun")
    sub[["Unter"]]
    done(("nichts"))
    ask -. ja .-> do
    ask -. nein .-> sub
    sub -. nichts zu tun .-> done
    do --> done
```

| Knoten | Bedingungen |
|---|---|
| `ask` | wenn es so ist |

| Knoten | Wirkung |
|---|---|
| `do` | setzt ein Label |
"""


def flow(text: str = SMALL):
    return parse(text, "klein")


class ParseTest(unittest.TestCase):
    def test_nodes_get_their_kind_from_the_shape(self) -> None:
        nodes = flow().nodes
        self.assertEqual(
            {name: node.kind for name, node in nodes.items()},
            {"ask": QUESTION, "do": ACTION, "sub": SUBFLOW, "done": END},
        )
        self.assertEqual(nodes["ask"].text, "Frage?")

    def test_edges_carry_their_outcome(self) -> None:
        small = flow()
        self.assertEqual(small.target("ask", "ja"), "do")
        self.assertEqual(small.target("ask", "nein"), "sub")
        self.assertEqual(small.target("do", ""), "done")
        self.assertEqual(small.follow("sub"), "done")
        self.assertEqual(small.target("sub", NOTHING), "done")

    def test_the_entry_is_the_node_nothing_leads_to(self) -> None:
        self.assertEqual(flow().entry, "ask")

    def test_title_intro_direction_and_conditions_are_read(self) -> None:
        small = flow()
        self.assertEqual(small.title, "Klein")
        self.assertEqual(small.intro, "Einleitung.")
        self.assertEqual(small.direction, "LR")
        self.assertEqual(small.conditions, {"ask": "wenn es so ist"})
        self.assertEqual(small.effects, {"do": "setzt ein Label"})

    def test_a_small_flow_has_no_problems(self) -> None:
        self.assertEqual(problems(flow()), [])

    def test_a_line_outside_the_dialect_is_refused_with_its_line_number(self) -> None:
        with self.assertRaisesRegex(WorkflowError, r"klein:8: not part of the dialect"):
            parse(SMALL.replace('    do("Tun")', '    do("Tun") %% nope'), "klein")

    def test_a_node_declared_twice_is_refused(self) -> None:
        with self.assertRaisesRegex(WorkflowError, "declared twice"):
            parse(SMALL.replace('    done(("nichts"))', '    done(("nichts"))\n    do("noch mal")'), "klein")

    def test_a_file_without_a_drawing_is_refused(self) -> None:
        with self.assertRaisesRegex(WorkflowError, "no ```mermaid block"):
            parse("# Nur Text\n", "leer")

    def test_two_drawings_are_refused(self) -> None:
        with self.assertRaisesRegex(WorkflowError, "more than one"):
            parse(SMALL + '\n```mermaid\nflowchart LR\n    a("x")\n```\n', "klein")


class ProblemsTest(unittest.TestCase):
    def check(self, text: str) -> list[str]:
        return problems(parse(text, "klein"))

    def test_a_question_needs_both_outcomes(self) -> None:
        found = self.check(SMALL.replace("    ask -. nein .-> sub\n", ""))
        self.assertTrue(any("question ask needs" in line for line in found), found)

    def test_a_question_needs_a_row_in_the_conditions_table(self) -> None:
        found = self.check(SMALL.replace("| `ask` | wenn es so ist |\n", ""))
        self.assertTrue(any("ask has no row" in line for line in found), found)

    def test_the_table_may_only_name_questions(self) -> None:
        found = self.check(SMALL.replace("| `ask` | wenn es so ist |\n", "| `ask` | wenn es so ist |\n| `do` | nicht nötig |\n"))
        self.assertTrue(any("names do" in line for line in found), found)

    def test_an_action_needs_a_row_in_the_effects_table(self) -> None:
        found = self.check(SMALL.replace("| `do` | setzt ein Label |\n", ""))
        self.assertTrue(any("do has no row in the effects" in line for line in found), found)

    def test_the_effects_table_may_only_name_actions(self) -> None:
        found = self.check(SMALL + "| `ask` | tut etwas |\n")
        self.assertTrue(any("names ask" in line and "effects" in line for line in found), found)

    def test_an_end_leads_nowhere(self) -> None:
        found = self.check(SMALL.replace("    do --> done\n", "    do --> done\n    done --> do\n"))
        self.assertTrue(any("end done must not lead anywhere" in line for line in found), found)

    def test_an_action_leads_on_with_a_plain_edge_only(self) -> None:
        found = self.check(SMALL.replace("    do --> done\n", "    do -. ja .-> done\n"))
        self.assertTrue(any("action do may only lead on" in line for line in found), found)

    def test_an_unknown_outcome_is_named(self) -> None:
        found = self.check(SMALL.replace("-. nein .->", "-. vielleicht .->"))
        self.assertTrue(any("unknown outcome 'vielleicht'" in line for line in found), found)

    def test_an_edge_to_an_undeclared_node_is_named(self) -> None:
        found = self.check(SMALL.replace("    do --> done\n", "    do --> nirgends\n"))
        self.assertTrue(any("names no node: nirgends" in line for line in found), found)

    def test_a_node_nothing_reaches_is_named(self) -> None:
        found = self.check(SMALL.replace('    done(("nichts"))', '    done(("nichts"))\n    waise("allein")\n    waise --> done'))
        self.assertTrue(any("needs exactly one entry" in line for line in found), found)


class ShippedWorkflowsTest(unittest.TestCase):
    def test_every_workflow_of_the_core_loads_and_is_sound(self) -> None:
        flows = workflow.load_all()
        self.assertEqual(sorted(flows), sorted(workflow.WORKFLOWS))
        for name, flow_ in flows.items():
            self.assertEqual(problems(flow_), [], name)

    def test_the_tick_starts_with_the_workflow_chart_and_ends_in_nothing(self) -> None:
        tick = workflow.load("tick")
        self.assertEqual(tick.entry, "workflowChanges")
        self.assertEqual(tick.nodes["nothing"].kind, END)

    def test_every_question_says_what_it_asks(self) -> None:
        for flow_ in workflow.load_all().values():
            for node in flow_.questions():
                self.assertGreater(len(flow_.conditions[node.id]), 20, f"{flow_.name}:{node.id}")


if __name__ == "__main__":
    unittest.main()
