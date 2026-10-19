from __future__ import annotations

import string
import unittest

from runner.jobs import REVIEW_CRITERIA, TYPE_INSTRUCTIONS, prompt
from runner.templates import PROMPTS_DIR

# The keyword arguments each job passes to prompt(); a template using any other field
# would raise KeyError in production, mid-run.
FLOW_ARGUMENTS = {
    "implement": {
        "repo",
        "issue",
        "type",
        "reqs",
        "branch",
        "base",
        "epic_line",
        "title",
        "body",
        "type_instruction",
        "e2e_note",
    },
    "review": {"repo", "pr", "head", "sha", "base", "issue", "type", "criteria", "reqs", "issue_text", "pr_text"},
    "review-fix": {"repo", "pr", "issue", "branch", "base", "reqs", "findings"},
    "resolve": {"branch", "pr", "issue", "base", "conflicts"},
    "pr-fix": {"repo", "pr", "branch", "base", "round", "red", "count", "summary", "report", "previous"},
    "fix": {"context", "round", "rounds", "count", "summary", "report", "previous"},
    "branch-review": {"branch", "base", "subject", "slug"},
    "live-verify": {"repo", "subject", "branch", "sha", "pr", "base", "reqs", "journeys", "evidence_dir"},
    "pr-describe": {"repo", "subject", "branch", "sha", "pr", "base", "reqs", "checks", "body_file"},
}


class Templates(unittest.TestCase):
    def test_every_template_has_a_flow(self):
        self.assertEqual({path.stem for path in PROMPTS_DIR.glob("*.md")}, set(FLOW_ARGUMENTS))

    def test_templates_use_exactly_the_fields_their_flow_passes(self):
        for name, arguments in FLOW_ARGUMENTS.items():
            with self.subTest(template=name):
                text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
                used = {field for _, field, _, _ in string.Formatter().parse(text) if field}
                self.assertEqual(used, arguments)
                rendered = prompt(name, **{key: f"<{key}>" for key in arguments})
                self.assertNotIn("{", rendered.replace("{{", "").replace('{"', "").replace("{\n", ""))

    def test_every_ticket_type_has_an_instruction(self):
        # Mirrors ticketloop.contract.TICKET_TYPES; the runner does not import the supervisor.
        self.assertEqual(set(TYPE_INSTRUCTIONS), {"impl", "journey", "fix"})

    def test_every_ticket_type_has_review_criteria(self):
        self.assertEqual(set(REVIEW_CRITERIA), set(TYPE_INSTRUCTIONS))

    def test_journey_review_leaves_unit_proven_scenarios_alone(self):
        # PR #452: the journey reviewer demanded layout assertions that a component test owns.
        criteria = REVIEW_CRITERIA["journey"]
        self.assertIn("is never a finding here", criteria)
        self.assertIn("layout, styling, sizes or positions", criteria)
        rendered = prompt("review", **{**{key: "x" for key in FLOW_ARGUMENTS["review"]}, "criteria": criteria})
        self.assertIn(criteria, rendered)

    def test_journey_review_accepts_visibility_for_appearance_then_lines(self):
        # PR #462: the journey reviewer demanded button role and placement for a journey-proven scenario.
        criteria = REVIEW_CRITERIA["journey"]
        self.assertIn("counts as asserted once the journey finds the named element by its visible text", criteria)
        self.assertIn("never demand its role, position or style", criteria)

    def test_impl_review_demands_no_test_for_journey_proven_scenarios(self):
        self.assertIn("a missing test for them is not a finding", REVIEW_CRITERIA["impl"])

    def test_json_examples_survive_formatting(self):
        rendered = prompt("review", **{key: "x" for key in FLOW_ARGUMENTS["review"]})
        self.assertIn('"verdict": "pass"', rendered)

    def test_live_verify_prompts_map_proposals(self):
        args = {key: "<x>" for key in FLOW_ARGUMENTS["live-verify"]}
        args["evidence_dir"] = "EVIDENCE"
        rendered = prompt("live-verify", **args)
        self.assertIn("write `map-proposals.md` into `EVIDENCE`", rendered)


if __name__ == "__main__":
    unittest.main()
