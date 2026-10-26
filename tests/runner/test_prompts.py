from __future__ import annotations

import string
import unittest

from runner import contracts, project, roles
from runner.templates import INLINE_SLOTS, PARAGRAPH_SLOTS, PROMPTS_DIR, prompt

SLOTS = set(PARAGRAPH_SLOTS) | set(INLINE_SLOTS)

# The keyword arguments each job passes to prompt() (slots come from the project); a template
# using any other field would raise KeyError in production, mid-run.
FLOW_ARGUMENTS = {
    "implement": {
        "repo",
        "issue",
        "type",
        "claims_line",
        "branch",
        "base",
        "epic_line",
        "title",
        "body",
        "read_step",
        "type_instruction",
        "context_note",
        "e2e_note",
    },
    "review": {
        "repo",
        "pr",
        "head",
        "sha",
        "base",
        "issue",
        "type",
        "criteria",
        "claims_line",
        "read_step",
        "judged_by",
        "finding_example",
        "issue_text",
        "pr_text",
    },
    "review-fix": {"repo", "pr", "issue_line", "commit_suffix", "branch", "base", "claims_line", "findings"},
    "resolve": {"branch", "pr", "issue", "base", "conflicts"},
    "pr-fix": {"repo", "pr", "branch", "base", "round", "red", "count", "summary", "report", "previous", "contract_rule"},
    "fix": {"context", "round", "rounds", "count", "summary", "report", "previous", "contract_rule"},
    "branch-review": {"branch", "base", "subject", "slug"},
    "live-verify": {
        "repo",
        "subject",
        "branch",
        "sha",
        "pr",
        "base",
        "skill",
        "unit",
        "deliverables_intro",
        "deliverables",
        "plan_intro",
        "plan",
        "step_key",
        "step_example",
        "ui_coverage",
        "evidence_dir",
    },
    "pr-describe": {"repo", "subject", "branch", "sha", "pr", "base", "deliverables_note", "deliverables", "checks", "body_file"},
}


class Templates(unittest.TestCase):
    def test_every_template_has_a_flow(self):
        self.assertEqual({path.stem for path in PROMPTS_DIR.glob("*.md")}, set(FLOW_ARGUMENTS))

    def test_templates_use_exactly_the_fields_their_flow_passes_plus_slots(self):
        for name, arguments in FLOW_ARGUMENTS.items():
            with self.subTest(template=name):
                text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
                used = {field for _, field, _, _ in string.Formatter().parse(text) if field}
                self.assertEqual(used - SLOTS, arguments)
                rendered = prompt(name, **{key: f"<{key}>" for key in arguments})
                self.assertNotIn("{", rendered.replace("{{", "").replace('{"', "").replace("{\n", ""))

    def test_an_empty_slot_leaves_no_trace_and_a_filled_one_appears(self):
        args = {key: "x" for key in FLOW_ARGUMENTS["fix"]}
        bare = prompt("fix", **args)
        with project.use(project.Project(slots={"test_commands": "Run `make test FILE=<file>`.", "rules": ""})):
            filled = prompt("fix", **args)
        self.assertNotIn("make test", bare)
        self.assertIn("Run `make test FILE=<file>`.", filled)

    def test_json_examples_survive_formatting(self):
        rendered = prompt("review", **{key: "x" for key in FLOW_ARGUMENTS["review"]})
        self.assertIn('"verdict": "pass"', rendered)

    def test_live_verify_prompts_map_proposals(self):
        args = {key: "<x>" for key in FLOW_ARGUMENTS["live-verify"]}
        args["evidence_dir"] = "EVIDENCE"
        rendered = prompt("live-verify", **args)
        self.assertIn("write `map-proposals.md` into `EVIDENCE`", rendered)


class ContractTexts(unittest.TestCase):
    def test_every_ticket_type_of_a_contract_has_an_instruction_and_review_criteria(self):
        self.assertEqual(set(contracts.REQ_IDS.type_instructions), {"impl", "journey", "fix"})
        self.assertEqual(set(contracts.ACCEPTANCE_CRITERIA.type_instructions), {"impl", "fix"})
        for texts in (contracts.REQ_IDS, contracts.ACCEPTANCE_CRITERIA):
            self.assertEqual(set(texts.review_criteria), set(texts.type_instructions))

    def test_an_unknown_type_is_judged_as_impl(self):
        self.assertEqual(contracts.review_criteria("acceptance-criteria", "journey"), contracts.ACCEPTANCE_CRITERIA.review_criteria["impl"])

    def test_journey_review_leaves_unit_proven_scenarios_alone(self):
        # The journey reviewer once demanded layout assertions that a component test owns.
        criteria = contracts.review_criteria("req-ids", "journey")
        self.assertIn("is never a finding here", criteria)
        self.assertIn("layout, styling, sizes or positions", criteria)

    def test_journey_review_accepts_visibility_for_appearance_then_lines(self):
        criteria = contracts.review_criteria("req-ids", "journey")
        self.assertIn("counts as asserted once the journey finds the named element by its visible text", criteria)
        self.assertIn("never demand its role, position or style", criteria)

    def test_impl_review_demands_no_test_for_journey_proven_scenarios(self):
        self.assertIn("a missing test for them is not a finding", contracts.review_criteria("req-ids", "impl"))

    def test_live_criteria_need_no_test(self):
        self.assertIn("a missing test for it is not a finding", contracts.review_criteria("acceptance-criteria", "impl"))

    def test_only_req_ids_protects_covers_annotations(self):
        self.assertIn("// Covers:", contracts.REQ_IDS.contract_rule)
        self.assertEqual(contracts.ACCEPTANCE_CRITERIA.contract_rule, "")


class Roles(unittest.TestCase):
    def test_roles_carry_the_project_model_and_protected_branches(self):
        text = roles.render("resolver", model="m-resolve", protected=("develop", "release/*"))
        self.assertTrue(text.startswith("---\nmodel: m-resolve\n"))
        self.assertIn("`develop`, `release/*`", text)
        self.assertNotIn("{protected}", text)

    def test_the_reviewer_cannot_write(self):
        text = roles.render("reviewer", model="m", protected=())
        self.assertIn("edit: deny", text)
        self.assertIn('"*": deny', text)

    def test_installed_roles_are_prefixed(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            written = roles.install({"implementer": "a", "reviewer": "b", "resolver": "c", "fixer": "d"}, ("main",), Path(tmp))
            self.assertEqual(sorted(path.name for path in written), [f"ticketloop-{role}.md" for role in sorted(roles.ROLES)])


if __name__ == "__main__":
    unittest.main()
