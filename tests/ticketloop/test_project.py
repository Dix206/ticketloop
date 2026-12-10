from __future__ import annotations

import tempfile
import textwrap
import unittest
from pathlib import Path

from ticketloop import project, registry
from ticketloop.project import ConfigError

BARE = """
apps:
  backend:
    static:
      eslint: pnpm exec eslint .
models:
  implementer: m-impl
  reviewer: m-review
  resolver: m-resolve
  fixer: m-fix
"""
MINIMAL = BARE + "skills:\n  implement: skills/implement\n  review: skills/review\n"


def problems(text: str) -> list[str]:
    try:
        project.loads(textwrap.dedent(text))
    except ConfigError as error:
        return error.problems
    return []


class Parse(unittest.TestCase):
    def test_transcripts_go_to_the_monitoring_stack_unless_the_project_turns_them_off(self):
        self.assertTrue(project.loads(MINIMAL).monitoring_transcripts)
        self.assertFalse(project.loads(MINIMAL + "monitoring:\n  transcripts: false\n").monitoring_transcripts)
        with self.assertRaises(project.ConfigError):
            project.loads(MINIMAL + "monitoring:\n  transcript: false\n")

    def test_a_minimal_file_gets_the_defaults(self):
        spec = project.loads(MINIMAL)
        self.assertEqual(spec.integration, "develop")
        self.assertEqual(spec.contract, "acceptance-criteria")
        self.assertEqual(spec.ticket_types, ("impl", "fix"))
        self.assertEqual(spec.sub_pr_merge, "auto-merge")
        self.assertEqual(spec.gate.checks, ("static", "related-tests"))
        self.assertEqual(spec.apps[0].dir, "apps/backend")
        self.assertEqual(spec.apps[0].static, (("eslint", "pnpm exec eslint ."),))
        self.assertEqual([str(m) for m in (spec.models.branch_reviewer, spec.models.verifier, spec.models.describer)], ["opus"] * 3)
        self.assertEqual(spec.adopt.authors, ())
        self.assertEqual((spec.adopt.rebase_label, spec.adopt.max_age_days), ("rebase", 7))

    def test_hotfix_bases_allow_tickets_to_name_their_base(self):
        spec = project.loads(MINIMAL + "branches:\n  hotfix_bases: [main, release/1.x]\n")
        self.assertEqual(spec.hotfix_bases, ("main", "release/1.x"))
        self.assertEqual(project.loads(MINIMAL).hotfix_bases, ())

    def test_contract_sources_name_where_the_deliverables_are_written_down(self):
        spec = project.loads(MINIMAL + "contract: req-ids\ncontract_sources: ['specs/**/*.md', 'docs/scenarios/*']\n")
        self.assertEqual(spec.contract_sources, ("specs/**/*.md", "docs/scenarios/*"))
        self.assertEqual(project.loads(MINIMAL).contract_sources, ())

    def test_priority_labels_put_their_tickets_before_all_other_work(self):
        spec = project.loads(MINIMAL + "priority_labels: [security, urgent]\n")
        self.assertEqual(spec.priority_labels, ("security", "urgent"))
        self.assertEqual(project.loads(MINIMAL).priority_labels, ())
        self.assertTrue(any("priority_labels" in p for p in problems(MINIMAL + "priority_labels: ['']\n")))
        self.assertTrue(any("priority_labels" in p for p in problems(MINIMAL + "priority_labels: security\n")))

    def test_a_hotfix_base_must_be_a_branch_and_not_the_integration_branch(self):
        self.assertTrue(any("branches.hotfix_bases" in p for p in problems(MINIMAL + "branches:\n  hotfix_bases: ['main ..evil']\n")))
        self.assertTrue(any("integration branch" in p for p in problems(MINIMAL + "branches:\n  hotfix_bases: [develop]\n")))

    def test_adopted_bots_are_configured_with_their_rebase_label_and_staleness(self):
        spec = project.loads(MINIMAL + "adopt:\n  authors: ['renovate[bot]']\n  rebase_label: renovate-rebase\n  max_age_days: 3\n")
        self.assertEqual((spec.adopt.authors, spec.adopt.rebase_label, spec.adopt.max_age_days), (("renovate[bot]",), "renovate-rebase", 3))
        self.assertTrue(any("adopt.rebase_label" in p for p in problems(MINIMAL + "adopt:\n  rebase_label: ''\n")))
        self.assertTrue(any("adopt.max_age_days" in p for p in problems(MINIMAL + "adopt:\n  max_age_days: -1\n")))
        self.assertTrue(any("adopt.unknown" in p for p in problems(MINIMAL + "adopt:\n  unknown: x\n")))

    def test_the_live_review_of_adopted_prs_can_be_turned_off(self):
        self.assertTrue(project.loads(MINIMAL).adopt.live_review)
        self.assertFalse(project.loads(MINIMAL + "adopt:\n  live_review: false\n").adopt.live_review)
        self.assertTrue(any("adopt.live_review" in p for p in problems(MINIMAL + "adopt:\n  live_review: nope\n")))

    def test_tickets_with_a_label_can_skip_the_live_review(self):
        self.assertEqual(project.loads(MINIMAL).live.skip_labels, ())
        self.assertEqual(project.loads(MINIMAL + "live:\n  skip_labels: [security]\n").live.skip_labels, ("security",))

    def test_the_adopted_review_skill_can_differ_per_author(self):
        text = (MINIMAL + "adopt:\n  authors: ['renovate[bot]']\n").replace(
            "skills:\n", "skills:\n  review_adopted:\n    'renovate[bot]': skills/adopted\n"
        )
        spec = project.loads(text)
        self.assertEqual(spec.skills["review_adopted.renovate[bot]"], "skills/adopted")
        wrong = text.replace("'renovate[bot]': skills/adopted", "'other[bot]': skills/adopted")
        self.assertTrue(any("is not one of adopt.authors" in p for p in problems(wrong)))

    def test_claude_code_has_a_model_for_each_of_its_three_jobs(self):
        spec = project.loads(MINIMAL.replace("  fixer: m-fix", "  fixer: m-fix\n  branch_reviewer: sonnet\n  describer: haiku"))
        self.assertEqual(
            [str(m) for m in (spec.models.branch_reviewer, spec.models.verifier, spec.models.describer)], ["sonnet", "opus", "haiku"]
        )

    def test_the_adopted_review_can_have_its_own_model_and_falls_back_to_the_reviewer(self):
        self.assertEqual(project.loads(MINIMAL).models.reviewer_adopted, project.AgentSpec("m-review", "opencode"))
        spec = project.loads(MINIMAL.replace("  reviewer: m-review", "  reviewer: m-review\n  reviewer_adopted: opus"))
        self.assertEqual((spec.models.reviewer.model, spec.models.reviewer_adopted), ("m-review", project.AgentSpec("opus", "claude")))
        spec = project.loads(
            MINIMAL.replace("  reviewer: m-review", "  reviewer: m-review\n  reviewer_adopted: {model: opus, effort: high}")
        )
        self.assertEqual(spec.models.reviewer_adopted, project.AgentSpec("opus", "claude", "high"))
        self.assertTrue(any("reviewer_adapt" in p for p in problems(MINIMAL.replace("  reviewer: m-review", "  reviewer_adapt: opus"))))

    def test_the_old_shared_claude_model_is_still_the_default_of_all_three(self):
        spec = project.loads(MINIMAL.replace("  fixer: m-fix", "  fixer: m-fix\n  claude: sonnet\n  verifier: opus"))
        self.assertEqual(
            [str(m) for m in (spec.models.branch_reviewer, spec.models.verifier, spec.models.describer)], ["sonnet", "opus", "sonnet"]
        )

    def test_a_plain_model_runs_under_the_cli_the_role_always_had(self):
        models = project.loads(MINIMAL).models
        self.assertEqual(models.implementer, project.AgentSpec("m-impl", "opencode", ""))
        self.assertEqual(models.describer, project.AgentSpec("opus", "claude", ""))

    def test_a_label_gives_roles_another_agent_for_its_tickets(self):
        models = project.loads(
            BARE.replace(
                "models:\n", "models:\n  by_label:\n    ui:\n      implementer: {model: p/vision, effort: high}\n      fixer: p/vision\n"
            )
            + "skills:\n  implement: skills/implement\n  review: skills/review\n"
        ).models
        self.assertEqual(
            models.for_labels({"ui", "other"}),
            {
                "implementer": project.AgentSpec("p/vision", "opencode", "high"),
                "fixer": project.AgentSpec("p/vision", "opencode", ""),
            },
        )
        self.assertEqual(models.as_settings({"ui"})["implementer"], {"model": "p/vision", "agent": "opencode", "effort": "high"})
        self.assertEqual(models.as_settings({"ui"})["reviewer"]["model"], "m-review")
        self.assertEqual(models.as_settings()["implementer"]["model"], "m-impl")
        self.assertEqual(models.label_specs("fixer"), (project.AgentSpec("p/vision", "opencode", ""),))

    def test_a_label_entry_is_checked_like_a_role(self):
        found = problems(
            BARE.replace(
                "models:\n",
                "models:\n  by_label:\n    ui:\n      painter: p/x\n    empty: {}\n    claude-ui:\n      verifier: {agent: opencode, model: p/x}\n",
            )
            + "skills:\n  implement: s\n  review: s\n"
        )
        self.assertIn("models.by_label.ui.painter: unknown key", found)
        self.assertIn("models.by_label.empty: at least one role (a mapping of role → model)", found)
        self.assertTrue(any(p.startswith("models.by_label.claude-ui.verifier.agent: the verifier needs claude") for p in found), found)

    def test_a_human_check_pattern_must_be_a_regular_expression(self):
        self.assertEqual(project.loads(MINIMAL + "ci:\n  human_checks: visual diff\n").ci.human_checks, "visual diff")
        self.assertIn("ci.human_checks: not a regular expression", " ".join(problems(MINIMAL + "ci:\n  human_checks: '('\n")))

    def test_a_role_names_its_cli_model_and_effort(self):
        text = MINIMAL.replace("  implementer: m-impl", "  implementer:\n    agent: claude\n    model: sonnet\n    effort: high").replace(
            "  fixer: m-fix", "  fixer: {model: p/m, effort: minimal}\n  describer: {agent: opencode, model: p/d}"
        )
        models = project.loads(text).models
        self.assertEqual(models.implementer, project.AgentSpec("sonnet", "claude", "high"))
        self.assertEqual(models.fixer, project.AgentSpec("p/m", "opencode", "minimal"))
        self.assertEqual(models.describer, project.AgentSpec("p/d", "opencode", ""))
        self.assertEqual(models.as_settings()["implementer"], {"model": "sonnet", "agent": "claude", "effort": "high"})

    def test_a_role_entry_is_checked(self):
        def found(entry: str) -> list[str]:
            return problems(MINIMAL.replace("  implementer: m-impl", f"  implementer: {entry}"))

        self.assertTrue(any("models.implementer.agent" in p for p in found("{agent: gemini, model: x}")))
        self.assertTrue(any("models.implementer.effort" in p for p in found("{agent: claude, model: x, effort: turbo}")))
        self.assertTrue(any("models.implementer: is required" in p or "models.implementer.model" in p for p in found("{agent: claude}")))
        self.assertTrue(any("models.implementer.efford" in p for p in found("{model: x, efford: high}")))
        self.assertEqual(found("{agent: opencode, model: x, effort: whatever}"), [])
        self.assertTrue(
            any(
                "models.verifier.agent" in p
                for p in problems(MINIMAL.replace("  fixer: m-fix", "  fixer: m-fix\n  verifier: {agent: opencode, model: x}"))
            )
        )

    def test_static_checks_keep_their_order(self):
        spec = project.loads(
            MINIMAL.replace(
                "      eslint: pnpm exec eslint .",
                "      typecheck: pnpm typecheck\n      eslint: pnpm exec eslint .\n      knip: pnpm knip",
            )
        )
        self.assertEqual([name for name, _ in spec.apps[0].static], ["typecheck", "eslint", "knip"])

    def test_an_unknown_key_is_an_error_not_a_silent_default(self):
        self.assertIn("gate.round: unknown key", problems(MINIMAL + "gate:\n  round: 3\n"))

    def test_every_problem_is_reported_at_once(self):
        found = problems("contract: specs\nticket_types: [impl, chore]\n")
        self.assertTrue(any(p.startswith("contract:") for p in found))
        self.assertTrue(any(p.startswith("ticket_types:") for p in found))
        self.assertTrue(any(p.startswith("apps:") for p in found))
        self.assertTrue(any(p.startswith("models.implementer:") for p in found))

    def test_journey_tickets_need_req_ids_and_a_journey_app(self):
        found = problems(MINIMAL + "ticket_types: [impl, journey]\n")
        self.assertTrue(any("journey` needs contract `req-ids`" in p for p in found))
        self.assertTrue(any(p.startswith("journeys:") for p in found))

    def test_security_is_a_maintenance_type_needing_its_own_skills(self):
        spec = project.loads(MINIMAL + "ticket_types: [impl, security]\n")
        self.assertEqual(spec.ticket_types, ("impl", "security"))
        found = problems(BARE + "ticket_types: [impl, security]\nskills:\n  implement: a\n  review: {impl: b}\n")
        self.assertEqual(found, ["skills.review: no skill for ticket type `security`; the core has no review instructions of its own"])

    def test_coverage_checks_need_their_script(self):
        found = problems(MINIMAL + "gate:\n  checks: [static, diff-coverage, specs-coverage]\n")
        self.assertIn("gate.diff_coverage_script: required by gate check `diff-coverage`", found)
        self.assertIn("gate.specs_coverage_script: required by gate check `specs-coverage`", found)

    def test_ci_mappings_must_name_known_apps_and_scripts(self):
        found = problems(MINIMAL + "ci:\n  check_apps: {cms: payload}\n  check_scripts: {legal: legal-documents}\n")
        self.assertIn("ci.check_apps.cms: 'payload' is not an app", found)
        self.assertIn("ci.check_scripts.legal: 'legal-documents' is neither a script check nor specs-coverage", found)

    def test_a_newer_schema_asks_for_the_core_first(self):
        found = problems(MINIMAL + "schema: 2\n")
        self.assertTrue(any("newer than this core" in p for p in found))

    def test_broken_yaml_is_a_config_error(self):
        self.assertTrue(problems("apps: [unclosed")[0].startswith("not valid YAML"))

    def test_bad_regular_expressions_are_caught(self):
        self.assertTrue(any(p.startswith("ci.ci_only:") for p in problems(MINIMAL + "ci:\n  ci_only: '(unclosed'\n")))

    def test_a_jest_run_is_split_by_suites_per_process_or_a_fixed_count_but_a_vitest_run_is_not(self):
        def with_tests(tests: str) -> str:
            return MINIMAL.replace("    static:", f"    tests: {tests}\n    static:", 1)

        plain = project.loads(with_tests("{runner: jest, command: jest}")).apps[0].tests
        self.assertEqual((plain.suites_per_process, plain.shards), (25, 0))
        tuned = project.loads(with_tests("{runner: jest, command: jest, suites_per_process: 10, shards: 4}")).apps[0].tests
        self.assertEqual((tuned.suites_per_process, tuned.shards), (10, 4))
        self.assertTrue(any("only jest runs are split" in p for p in problems(with_tests("{runner: vitest, command: v, shards: 2}"))))
        self.assertTrue(
            any("only jest runs are split" in p for p in problems(with_tests("{runner: vitest, command: v, suites_per_process: 5}")))
        )
        self.assertTrue(
            any("must be at least 1" in p for p in problems(with_tests("{runner: jest, command: jest, suites_per_process: 0}")))
        )
        self.assertTrue(any("must be at least 0" in p for p in problems(with_tests("{runner: jest, command: jest, shards: -1}"))))

    def test_a_suite_wide_change_runs_the_related_tests_unless_the_app_asks_for_all(self):
        def with_suite(text: str) -> str:
            return MINIMAL.replace("    static:", f"    suite_wide: {text}\n    static:", 1)

        default = project.loads(MINIMAL).apps[0]
        self.assertEqual((default.suite_wide_tests, default.suite_wide_smoke), ("related", ()))
        asked = project.loads(with_suite("{tests: all, smoke: [test/health.e2e-spec.ts]}")).apps[0]
        self.assertEqual((asked.suite_wide_tests, asked.suite_wide_smoke), ("all", ("test/health.e2e-spec.ts",)))
        self.assertTrue(any("suite_wide.tests" in p for p in problems(with_suite("{tests: some}"))))

    def test_the_runner_view_is_plain_json(self):
        import json

        json.dumps(project.loads(MINIMAL).runner_view())


class Skills(unittest.TestCase):
    JOURNEYS = "contract: req-ids\nticket_types: [impl, fix, journey]\njourneys: {app: backend, glob: 'e2e/*.ts'}\n"

    def test_without_skills_the_former_fixed_paths_stay_the_default(self):
        spec = project.loads(MINIMAL)
        self.assertEqual(
            {task: spec.skill(task) for task in ("branch-review", "pr-describe", "live-verify")},
            {"branch-review": ".claude/skills/branch-review", "pr-describe": ".claude/skills/pr", "live-verify": ".claude/skills/verify"},
        )

    def test_every_ticket_type_needs_an_implement_and_a_review_skill(self):
        found = problems(BARE + self.JOURNEYS + "skills:\n  implement: a\n  review: {impl: b, fix: c}\n")
        self.assertEqual(found, ["skills.review: no skill for ticket type `journey`; the core has no review instructions of its own"])
        self.assertEqual(len(problems(BARE)), 4)

    def test_a_project_names_its_skills_anywhere_per_task_and_per_ticket_type(self):
        spec = project.loads(
            BARE
            + self.JOURNEYS
            + textwrap.dedent(
                """
                skills:
                  branch-review: ./.agents/skills/tidy/
                  live-verify: docs/verify.md
                  implement: .agents/skills/tdd
                  review:
                    impl: .agents/skills/review
                    fix: .agents/skills/review
                    journey: .agents/skills/journey-review
                """
            )
        )
        self.assertEqual(spec.skill("branch-review"), ".agents/skills/tidy")
        self.assertEqual(spec.skill("live-verify"), "docs/verify.md")
        self.assertEqual(spec.skill("implement", "journey"), ".agents/skills/tdd")
        self.assertEqual(spec.skill("review", "journey"), ".agents/skills/journey-review")
        self.assertEqual(spec.skill("review", "impl"), ".agents/skills/review")
        self.assertEqual(spec.skill("pr-describe"), ".claude/skills/pr")

    def test_the_deprecated_live_skill_still_names_the_verify_skill(self):
        self.assertEqual(project.loads(MINIMAL + "live:\n  skill: verify-shop\n").skill("live-verify"), ".claude/skills/verify-shop")
        found = problems(MINIMAL + "  live-verify: x/verify\nlive:\n  skill: verify-shop\n")
        self.assertTrue(any("live.skill" in problem for problem in found), found)

    def test_bad_skill_entries_are_errors(self):
        found = problems(
            MINIMAL
            + textwrap.dedent(
                """
                skills:
                  reviews: a
                  resolve: /etc/skill
                  fix: ../outside
                  pr-fix: {impl: a}
                  review: {journey: a}
                """
            )
        )
        joined = "\n".join(found)
        self.assertIn("skills.reviews: unknown key", joined)
        self.assertIn("skills.resolve: must be a path inside the repository", joined)
        self.assertIn("skills.fix: must be a path inside the repository", joined)
        self.assertIn("skills.pr-fix: must be a path; only implement and review take one per ticket type", joined)
        self.assertIn("skills.review.journey: is not one of this project's ticket_types", joined)

    def test_validate_names_a_skill_that_is_not_in_the_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "skills" / "tidy").mkdir(parents=True)
            (root / "skills" / "tidy" / "SKILL.md").write_text("x")
            (root / "skills" / "empty").mkdir()
            (root / "skills" / "implement.md").write_text("x")
            spec = project.loads(
                BARE + "skills:\n  implement: skills/implement.md\n  review: skills/tidy\n"
                "  branch-review: skills/tidy\n  pr-describe: skills/empty\n  live-verify: v.md\n"
            )
            self.assertEqual(
                project.missing_skills(spec, root),
                [
                    "skills.live-verify: v.md is neither a file nor a directory with a SKILL.md",
                    "skills.pr-describe: skills/empty is neither a file nor a directory with a SKILL.md",
                ],
            )


class Examples(unittest.TestCase):
    """Every example configuration loads; together they use every strategy value."""

    EXAMPLES = Path(__file__).resolve().parents[2] / "examples"

    def specs(self) -> list[project.ProjectSpec]:
        return [project.load(path) for path in sorted(self.EXAMPLES.glob("*/.ticketloop/project.yaml"))]

    def test_examples_load(self):
        self.assertGreaterEqual(len(self.specs()), 2)

    def test_examples_cover_every_strategy_value(self):
        specs = self.specs()
        self.assertEqual({spec.contract for spec in specs}, set(project.CONTRACTS))
        self.assertEqual({spec.sub_pr_merge for spec in specs}, set(project.SUB_PR_MERGES))
        self.assertEqual({t for spec in specs for t in spec.ticket_types}, set(project.TICKET_TYPES))
        self.assertEqual({c for spec in specs for c in spec.gate.checks}, set(project.GATE_CHECKS))
        self.assertEqual({spec.lint_warnings_fail for spec in specs}, {True, False})
        self.assertEqual({app.tests.runner for spec in specs for app in spec.apps if app.tests}, set(project.TEST_RUNNERS))


class Registry(unittest.TestCase):
    def write(self, directory: Path, name: str, text: str) -> Path:
        path = directory / f"{name}.yaml"
        path.write_text(textwrap.dedent(text))
        return path

    def test_loads_every_entry_and_reports_broken_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.write(
                directory,
                "shop",
                """
                name: shop
                repo: example-org/shop
                token_file: /opt/ticketloop/secrets/shop.token
                git_identity: {name: shop-bot, email: shop-bot@users.noreply.github.com}
                """,
            )
            self.write(directory, "broken", "name: other\nrepo: nope\n")
            entries, errors = registry.load(directory)
        self.assertEqual([entry.name for entry in entries], ["shop"])
        self.assertEqual(entries[0].branch, "develop")
        self.assertEqual(entries[0].evidence_repo, "")
        self.assertEqual(len(errors), 1)
        joined = "\n".join(errors[0].problems)
        self.assertIn("repo: must be owner/name", joined)
        self.assertIn("token_file: is required", joined)

    def test_the_name_must_match_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(
                Path(tmp),
                "shop",
                "name: store\nrepo: o/r\ntoken_file: /t\ngit_identity: {name: n, email: e}\n",
            )
            with self.assertRaises(ConfigError):
                registry.load_entry(path)


if __name__ == "__main__":
    unittest.main()


class ConfigOverride(unittest.TestCase):
    def test_a_local_config_dir_replaces_the_integration_branch(self):
        from unittest import mock

        from tests.ticketloop.test_tick import core_config
        from ticketloop import projects

        examples = Path(__file__).resolve().parents[2] / "examples" / "criteria-driven" / ".ticketloop"
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "t"
            token.write_text("secret\n")
            entry = registry.Entry(name="news", repo="o/news", token_file=token, git_name="n", git_email="e", config_dir=examples)
            with (
                mock.patch.object(projects, "ensure_clone"),
                mock.patch.object(projects, "_git"),
                mock.patch.object(projects, "read_at", side_effect=AssertionError("must not read the branch")),
                mock.patch.object(projects, "log"),
            ):
                config = projects.load(core_config(Path(tmp)), entry)
        self.assertEqual(config.spec.contract, "acceptance-criteria")
        self.assertEqual(config.token, "secret")
        self.assertEqual(config.run_image, "ticketloop-news:latest")


class IntegrationBranch(unittest.TestCase):
    """Skills as the supervisor reads them: from the integration branch of its clone."""

    def setUp(self):
        import subprocess

        self.repo = Path(tempfile.mkdtemp())
        skill = self.repo / ".agents" / "skills" / "pr"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("Template.\n")
        (self.repo / ".agents" / "skills" / "branch-review").mkdir()
        (self.repo / ".agents" / "skills" / "branch-review" / "SKILL.md").write_text("Tidy up.\n")
        (self.repo / ".agents" / "skills" / "loose").mkdir()
        (self.repo / ".agents" / "skills" / "loose" / "notes.md").write_text("No SKILL.md here.\n")
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "skills").symlink_to("../.agents/skills")
        (self.repo / "escape").symlink_to("../../outside")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def test_a_skill_path_through_a_symlink_resolves_to_the_real_directory(self):
        from ticketloop import projects

        self.assertEqual(projects.resolve_in_tree(self.repo, "HEAD", ".claude/skills/pr"), ".agents/skills/pr")
        self.assertEqual(projects.resolve_in_tree(self.repo, "HEAD", ".agents/skills/pr/SKILL.md"), ".agents/skills/pr/SKILL.md")
        self.assertIsNone(projects.resolve_in_tree(self.repo, "HEAD", ".claude/skills/missing"))
        self.assertIsNone(projects.resolve_in_tree(self.repo, "HEAD", "escape/skill"))

    def test_the_supervisor_hands_on_resolved_skills_and_stops_at_a_missing_one(self):
        from ticketloop import projects

        own = "skills:\n  implement: .agents/skills/pr\n  review: .agents/skills/pr\n"
        spec = project.loads(BARE + own + "  live-verify: .claude/skills/loose/notes.md\n")
        resolved = projects.resolve_skills(self.repo, "HEAD", spec, "p")
        self.assertEqual(resolved.skill("pr-describe"), ".agents/skills/pr")
        self.assertEqual(resolved.skill("live-verify"), ".agents/skills/loose/notes.md")
        with self.assertRaises(ConfigError) as caught:
            projects.resolve_skills(self.repo, "HEAD", project.loads(BARE + own + "  live-verify: .claude/skills/loose\n"), "p")
        self.assertEqual(
            caught.exception.problems,
            ["skills.live-verify: .claude/skills/loose is neither a file nor a directory with a SKILL.md on HEAD"],
        )


class Sentry(unittest.TestCase):
    def test_sentry_needs_its_triage_skill_and_names_org_and_projects_together(self):
        found = problems(MINIMAL + "sentry:\n  org: o\n")
        self.assertTrue(any("`org` and `projects` go together" in problem for problem in found), found)
        found = problems(MINIMAL + "sentry:\n  org: o\n  projects: [web]\n")
        self.assertTrue(any(problem.startswith("skills.sentry-triage") for problem in found), found)

    def test_a_sentry_section_with_its_skill_parses(self):
        text = MINIMAL.replace("skills:\n", "skills:\n  sentry-triage: skills/triage\n") + (
            "sentry:\n  url: https://de.sentry.io/\n  org: o\n  projects: [web, api]\n  backlog_per_day: 3\n  labels: [bug]\n"
        )
        spec = project.loads(text).sentry
        self.assertEqual(
            spec, project.SentrySpec(url="https://de.sentry.io", org="o", projects=("web", "api"), backlog_per_day=3, labels=("bug",))
        )
        self.assertTrue(spec.enabled)
        self.assertFalse(project.loads(MINIMAL).sentry.enabled)
