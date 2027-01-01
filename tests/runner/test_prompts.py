from __future__ import annotations

import string
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner import contracts, project, roles, skills, tasks
from runner.context import Job
from runner.templates import PROMPTS_DIR, prompt
from ticketloop import project as spec

# The keyword arguments each job passes to prompt(); a template
# using any other field would raise KeyError in production, mid-run.
FLOW_ARGUMENTS = {
    "sentry-triage": {"repo", "base", "title", "technical", "event", "comments", "skill"},
    "implement": {
        "repo",
        "issue",
        "type",
        "facts",
        "branch",
        "base",
        "epic",
        "title",
        "body",
        "journeys",
        "defect",
        "skill",
        "check_rule",
        "workflow_rule",
    },
    "review": {
        "repo",
        "pr",
        "head",
        "sha",
        "base",
        "subject_line",
        "claims_line",
        "issue_text",
        "pr_text",
        "settled",
        "skill",
    },
    "review-fix": {
        "repo",
        "pr",
        "issue_line",
        "commit_suffix",
        "branch",
        "base",
        "claims_line",
        "findings",
        "skill",
        "check_rule",
        "workflow_rule",
    },
    "resolve": {"branch", "subject", "base", "conflicts", "skill"},
    "pr-fix": {
        "repo",
        "pr",
        "branch",
        "base",
        "round",
        "red",
        "count",
        "summary",
        "report",
        "previous",
        "skill",
        "check_rule",
        "workflow_rule",
    },
    "fix": {"context", "round", "rounds", "count", "summary", "report", "previous", "skill", "check_rule", "workflow_rule"},
    "branch-review": {"branch", "base", "subject", "slug", "skill", "workflow_rule"},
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
        "defect_rule",
    },
    "pr-describe": {
        "repo",
        "subject",
        "branch",
        "sha",
        "pr",
        "base",
        "deliverables_note",
        "deliverables",
        "diagnosis",
        "checks",
        "body_file",
        "skill",
    },
}


class Templates(unittest.TestCase):
    def test_every_template_has_a_flow(self):
        self.assertEqual({path.stem for path in PROMPTS_DIR.glob("*.md")}, set(FLOW_ARGUMENTS))
        self.assertEqual(set(spec.TASKS), set(FLOW_ARGUMENTS))

    def test_every_agent_that_changes_code_is_told_to_leave_the_workflows_alone(self):
        changes_code = {"implement", "fix", "pr-fix", "review-fix", "branch-review"}
        self.assertEqual({name for name, arguments in FLOW_ARGUMENTS.items() if "workflow_rule" in arguments}, changes_code)
        job = Job(kind="implement", run_id="r", repo="o/r", develop="develop", settings={}, inputs={}, job_dir=Path("/job"))
        rule = tasks.workflow_rule(job)
        self.assertIn("`.github/workflows/`", rule)
        self.assertIn("`/job/workflow-change.md`", rule)

    def test_no_template_names_a_skill_path(self):
        for path in PROMPTS_DIR.glob("*.md"):
            self.assertNotIn("skills/", path.read_text(encoding="utf-8"), path.name)

    def test_templates_use_exactly_the_fields_their_flow_passes(self):
        for name, arguments in FLOW_ARGUMENTS.items():
            with self.subTest(template=name):
                text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
                used = {field for _, field, _, _ in string.Formatter().parse(text) if field}
                self.assertEqual(used, arguments)
                rendered = prompt(name, **{key: f"<{key}>" for key in arguments})
                self.assertNotIn("{", rendered.replace("{{", "").replace('{"', "").replace("{\n", ""))

    def test_json_examples_survive_formatting(self):
        rendered = prompt("review", **{key: "x" for key in FLOW_ARGUMENTS["review"]})
        self.assertIn('"verdict": "pass"', rendered)

    def test_the_reviewer_gets_the_settled_threads(self):
        args = {key: "x" for key in FLOW_ARGUMENTS["review"]}
        rendered = prompt("review", **{**args, "settled": "- **declined**, at `a.ts:1`, by bot: {odd}"})
        self.assertIn("## Settled threads\n\n---\n\n- **declined**, at `a.ts:1`, by bot: {odd}", rendered)

    def test_live_verify_sends_skill_proposals_where_the_supervisor_reads_them(self):
        args = {key: "<x>" for key in FLOW_ARGUMENTS["live-verify"]}
        args["evidence_dir"] = "EVIDENCE"
        rendered = prompt("live-verify", **args)
        self.assertIn("`EVIDENCE/skill-proposals.md`", rendered)

    def test_the_check_rule_forbids_whole_suites(self):
        self.assertIn("Never a whole suite", tasks.CHECK_RULE)
        self.assertIn("never an unfiltered test command", tasks.CHECK_RULE)

    def test_a_fixer_verifies_only_what_the_findings_name(self):
        self.assertIn("`re-run` command", tasks.FIX_CHECK_RULE)
        self.assertIn("never a whole suite", tasks.FIX_CHECK_RULE)
        for name in ("fix", "pr-fix"):
            text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
            self.assertIn("Start at the files the findings name", text, name)


class Defect(unittest.TestCase):
    def job(self, **inputs):
        base = {"type": "fix", "branch": "fix/7-x", "issue": 7, "title": "T", "base": "develop"}
        return Job(
            kind="implement", run_id="r", repo="o/r", develop="develop", settings={}, inputs={**base, **inputs}, job_dir=Path("/job")
        )

    def test_a_fix_ticket_is_told_where_its_diagnosis_goes_and_what_its_evidence_means(self):
        text = tasks._defect(self.job())
        self.assertIn("`/job/diagnosis.md`", text)
        for level in ("Evidence: reproduced", "Evidence: test", "Evidence: suspected"):
            self.assertIn(level, text)
        self.assertIn("Live: not verifiable", text)
        self.assertNotIn("Released suspected fix", text)

    def test_other_types_get_no_defect_section(self):
        self.assertEqual(tasks._defect(self.job(type="impl")), "")

    def test_a_released_fix_gets_its_diagnosis_and_the_answers(self):
        text = tasks._defect(self.job(resume="Cause: X.\n\n**Answer by @dev:** try Safari"))
        self.assertIn("## Released suspected fix", text)
        self.assertIn("`fix/7-x`", text)
        self.assertIn("try Safari", text)


class DeliverableDocs(unittest.TestCase):
    """The prompts name the files that hold a ticket's deliverables (project `contract_sources`)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "specs" / "units").mkdir(parents=True)
        (self.tmp / "specs" / "units" / "pulse.md").write_text("# Pulse\nREQ-PULSE-003-S2 does things.\n")
        (self.tmp / "specs" / "other.md").write_text("# Other\nREQ-OTHER-001-S1\n")
        (self.tmp / "apps").mkdir()
        (self.tmp / "apps" / "test.spec.ts").write_text("// Covers: REQ-PULSE-003-S2\n")

    def job(self, **project_kwargs) -> Job:
        arguments: dict = {"contract": "req-ids", "contract_sources": ("specs/**/*.md",)}
        arguments.update(project_kwargs)
        return Job(
            kind="k",
            run_id="r",
            repo="o/r",
            develop="develop",
            settings={},
            inputs={},
            work=self.tmp,
            job_dir=Path("/job"),
            project=project.Project(**arguments),
        )

    def test_the_prompts_name_the_files_that_hold_the_deliverables(self):
        text = tasks._deliverable_docs(self.job(), ["REQ-PULSE-003-S2"])
        self.assertIn("`specs/units/pulse.md`", text)
        self.assertNotIn("other.md", text)

    def test_a_scenario_claim_finds_its_requirement_and_a_claims_string_works_too(self):
        self.assertIn("pulse.md", tasks._deliverable_docs(self.job(), "REQ-PULSE-003-S2, REQ-OTHER-001-S1"))
        (self.tmp / "specs" / "units" / "pulse.md").write_text("REQ-PULSE-003 is the requirement.\n")
        self.assertIn("pulse.md", tasks._deliverable_docs(self.job(), ["REQ-PULSE-003-S2"]))

    def test_only_the_projects_deliverable_docs_count_and_only_req_ids(self):
        self.assertEqual(tasks._deliverable_docs(self.job(contract_sources=()), ["REQ-PULSE-003-S2"]), "")
        self.assertEqual(tasks._deliverable_docs(self.job(contract="acceptance-criteria"), ["REQ-PULSE-003-S2"]), "")
        self.assertEqual(tasks._deliverable_docs(self.job(), ["(none listed)"]), "")


class ContractTexts(unittest.TestCase):
    def test_the_core_says_nothing_about_how_a_ticket_is_built_or_judged(self):
        # That is the project's implement and review skill (ADR-0012); the core only names the deliverables.
        for texts in (contracts.REQ_IDS, contracts.ACCEPTANCE_CRITERIA):
            text = " ".join(vars(texts).values())
            for word in ("specs/", "Covers", "test", "journey"):
                self.assertNotIn(word, text)
        for name in ("implement", "review", "fix", "pr-fix"):
            text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
            self.assertNotIn("REQ-", text, name)
            self.assertNotIn("Covers", text, name)

    def test_the_verdict_step_key_is_the_one_the_supervisor_reads_back(self):
        self.assertEqual((contracts.REQ_IDS.step_key, contracts.ACCEPTANCE_CRITERIA.step_key), ("req", "criterion"))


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

    def test_every_role_says_how_to_work_in_few_turns(self):
        for role in roles.ROLES:
            text = roles.render(role, model="", protected=())
            self.assertIn("## Efficiency", text, role)
            self.assertIn("One turn costs more than one command", text, role)
        self.assertNotIn("whole suite", roles.render("reviewer", model="", protected=()))
        self.assertIn("whole suite", roles.render("fixer", model="", protected=()))

    def test_the_model_of_a_role_claude_code_runs_stays_out_of_the_opencode_files(self):
        models = {"fixer": {"agent": "claude", "model": "opus"}, "resolver": {"agent": "opencode", "model": "p/r"}, "reviewer": "p/v"}
        self.assertEqual([roles.model_of(models, r) for r in ("fixer", "resolver", "reviewer", "implementer")], ["", "p/r", "p/v", ""])

    def test_installed_roles_are_prefixed(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            written = roles.install({"implementer": "a", "reviewer": "b", "resolver": "c", "fixer": "d"}, ("main",), Path(tmp))
            self.assertEqual(sorted(path.name for path in written), [f"ticketloop-{role}.md" for role in sorted(roles.ROLES)])


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


class Skills(unittest.TestCase):
    """A skill is read from the integration branch of /mirror, never from the branch under work."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.mirror, self.work = self.tmp / "mirror", self.tmp / "work"
        skill = self.mirror / "tools" / "review-rules"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("Develop's rules.\n")
        (skill / "CHECKLIST.md").write_text("Develop's checklist.\n")
        (self.mirror / "notes.md").write_text("One file.\n")
        git(self.mirror, "init", "-q")
        git(self.mirror, "add", ".")
        git(self.mirror, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "skills")
        git(self.mirror, "update-ref", "refs/remotes/origin/develop", "HEAD")
        (self.work / ".git").mkdir(parents=True)
        (self.work / "tools" / "review-rules").mkdir(parents=True)
        (self.work / "tools" / "review-rules" / "SKILL.md").write_text("The branch's rewritten rules.\n")

    def job(self, skills_: dict[str, str]) -> Job:
        return Job(
            kind="k",
            run_id="r",
            repo="o/r",
            develop="develop",
            settings={},
            inputs={},
            work=self.work,
            project=project.Project(skills=skills_),
        )

    def instruction(self, skills_: dict[str, str], task: str, ticket_type: str = "") -> str:
        with mock.patch.object(skills, "MIRROR", self.mirror):
            return skills.instruction(self.job(skills_), task, ticket_type)

    def test_a_skill_directory_is_copied_whole_from_the_integration_branch(self):
        text = self.instruction({"review": "tools/review-rules"}, "review")
        copy = self.work / ".git" / "ticketloop-runner" / "skills" / "tools" / "review-rules"
        self.assertIn(f"`{copy}/SKILL.md`", text)
        self.assertEqual((copy / "SKILL.md").read_text(), "Develop's rules.\n")
        self.assertTrue((copy / "CHECKLIST.md").is_file())
        self.assertIn("skill `review-rules`", text)

    def test_a_single_file_is_a_skill_too(self):
        text = self.instruction({"fix": "notes.md"}, "fix")
        self.assertIn("skill `notes`", text)
        self.assertIn("ticketloop-runner/skills/notes.md`", text)

    def test_the_ticket_type_picks_its_own_skill_before_the_tasks(self):
        skills_ = {"implement": "notes.md", "implement.journey": "tools/review-rules"}
        self.assertIn("review-rules", self.instruction(skills_, "implement", "journey"))
        self.assertIn("`notes`", self.instruction(skills_, "implement", "impl"))

    def test_no_skill_no_paragraph(self):
        self.assertEqual(self.instruction({"review": "notes.md"}, "resolve"), "")

    def test_a_skill_missing_on_the_branch_falls_back_to_the_checkout(self):
        text = self.instruction({"review": "tools/elsewhere"}, "review")
        self.assertIn("`tools/elsewhere/SKILL.md`", text)

    def test_the_instruction_says_to_read_no_other_skill(self):
        text = self.instruction({"review": "notes.md"}, "review")
        self.assertIn("Read no other skill and no other document", text)


if __name__ == "__main__":
    unittest.main()
