from __future__ import annotations

import unittest

from ticketloop.lifecycle import WAIT, Guard, Then, always, lifecycle, on, state
from ticketloop.lifecycles import LIFECYCLES
from ticketloop.structure import problems

YES = Guard("yes", lambda item, env: True)


def _lc(*states, entry=("a",), name="x"):  # type: ignore[no-untyped-def]
    return lifecycle(name, name.upper(), states, target=lambda item: 0, entry=entry)


class DeclaredLifecyclesTest(unittest.TestCase):
    def test_the_declared_lifecycles_have_no_structural_problems(self) -> None:
        self.assertEqual(problems(LIFECYCLES), [])

    def test_every_transition_and_state_knows_its_line(self) -> None:
        for lc in LIFECYCLES:
            for st in lc.states:
                self.assertGreater(st.line, 0, f"{lc.name}:{st.name}")
                for transition in st.transitions:
                    self.assertGreater(transition.line, 0, f"{lc.name}:{st.name}")


class ProblemsTest(unittest.TestCase):
    def test_an_unknown_kind_is_reported(self) -> None:
        lc = _lc(state("a", YES, always(Then("teleport"))))
        self.assertIn("x:a: unknown job or action 'teleport'", problems([lc]))

    def test_a_leads_to_that_names_no_state_is_reported(self) -> None:
        lc = _lc(state("a", YES, always(Then("review", leads_to=("nowhere", "y:a")))))
        self.assertEqual(problems([lc]), ["x:a: leads to unknown state 'nowhere'", "x:a: leads to unknown state 'y:a'"])

    def test_a_state_nothing_leads_to_is_unreachable(self) -> None:
        lc = _lc(state("a", YES, always(WAIT)), state("b", YES, always(WAIT)))
        self.assertEqual(problems([lc]), ["x:b: unreachable (no entry, no job leads here, no outside event)"])

    def test_a_state_entered_from_outside_is_reachable(self) -> None:
        lc = _lc(state("a", YES, always(WAIT)), state("b", YES, always(WAIT), entered_by="a human"))
        self.assertEqual(problems([lc]), [])

    def test_a_loop_without_a_limit_is_reported(self) -> None:
        lc = _lc(
            state("a", YES, always(Then("review", leads_to=("b",)))),
            state("b", YES, always(Then("review-fix", leads_to=("a",)))),
        )
        self.assertEqual(problems([lc]), ["x: loop a → b has no limit"])

    def test_a_loop_with_a_limit_is_fine(self) -> None:
        lc = _lc(
            state("a", YES, always(Then("review", leads_to=("b",)))),
            state("b", YES, on(YES, Then("review-fix", leads_to=("a",)), limit="review_rounds")),
        )
        self.assertEqual(problems([lc]), [])

    def test_a_state_that_leads_to_itself_needs_a_limit(self) -> None:
        lc = _lc(state("a", YES, always(Then("pr-fix", leads_to=("a",)))))
        self.assertEqual(problems([lc]), ["x: loop a has no limit"])

    def test_unknown_strategy_missing_label_duplicates_and_bad_entry(self) -> None:
        lc = _lc(
            state("a", Guard("", lambda item, env: True), on(Guard("", lambda item, env: True), WAIT, strategy=("speed", "fast"))),
            state("a", YES, always(WAIT)),
            entry=("a", "z"),
        )
        self.assertEqual(
            problems([lc]),
            [
                "x: duplicate state names",
                "x: entry state 'z' does not exist",
                "x:a: state condition has no label",
                "x:a: transition without a label",
                "x:a: unknown strategy 'speed'",
            ],
        )


if __name__ == "__main__":
    unittest.main()
