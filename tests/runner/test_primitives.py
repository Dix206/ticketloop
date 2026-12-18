from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner import __main__ as entry
from runner import agents as agents_module
from runner import context, primitives, tasks, work
from runner import project as P
from runner.agents import AgentResult, hit_rate_limit, last_json_block
from runner.shell import CommandError
from tests.runner.conftest import TEST_PROJECT


def _context(tmp: Path, kind: str = "sync", inputs: dict | None = None) -> Path:
    path = tmp / "context.json"
    settings = {"agent_timeout_sec": 60}
    path.write_text(
        json.dumps({"kind": kind, "run_id": "r1", "repo": "o/r", "develop": "develop", "settings": settings, "inputs": inputs or {}})
    )
    return path


class Context(unittest.TestCase):
    def test_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = context.load(_context(Path(tmp), inputs={"branch": "epic/x"}))
        self.assertEqual((job.kind, job.inputs["branch"]), ("sync", "epic/x"))


class Main(unittest.TestCase):
    def run_main(self, tmp: Path, primitive: str, payload: dict) -> dict:
        (tmp / "in.json").write_text(json.dumps(payload))
        with mock.patch.dict(entry.os.environ, {}):
            entry.main([primitive, "--input", str(tmp / "in.json"), "--output", str(tmp / "out.json"), "--context", str(_context(tmp))])
        return json.loads((tmp / "out.json").read_text())

    def test_writes_the_primitives_output(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(work, "commits_ahead", return_value=3):
            self.assertEqual(self.run_main(Path(tmp), "ahead", {"base": "origin/epic/x"}), {"ahead": 3})

    def test_a_failing_command_is_infra_a_bug_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(work, "commits_ahead", side_effect=CommandError(["git"], 1, "boom")):
                self.assertEqual(self.run_main(Path(tmp), "ahead", {"base": "x"})["error"], "infra")
            with mock.patch.object(work, "commits_ahead", side_effect=KeyError("x")):
                out = self.run_main(Path(tmp), "ahead", {"base": "x"})
        self.assertEqual(out["error"], "crash")
        self.assertIn("KeyError", out["detail"])


class CheckerState(unittest.TestCase):
    def test_coverage_and_output_numbering_survive_from_one_primitive_to_the_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = context.Job(kind="implement", run_id="r", repo="o/r", develop="develop", settings={}, inputs={}, job_dir=Path(tmp))
            payload = {"compare_ref": "base", "budget_sec": 60}
            first = primitives._checker(job, payload)
            first.coverage = {"web-app": {"apps/web-app/src/a.tsx": {3: 1, 4: 0}}}
            first._calls = 5
            primitives._keep(job, payload, first)
            second = primitives._checker(job, payload)
        self.assertEqual((second.coverage, second._calls, second.compare_ref), (first.coverage, 5, "base"))


class Prepare(unittest.TestCase):
    def test_reports_clone_and_install_time(self):
        with (
            mock.patch.object(work, "run"),
            mock.patch.object(work, "git"),
            mock.patch.object(work, "copy_env_files"),
            mock.patch.object(work, "install_dependencies"),
            mock.patch.object(work.time, "monotonic", side_effect=[0.0, 5.0, 5.0, 65.0]),
        ):
            self.assertEqual(work.prepare(branch="task/1-x", start="origin/develop"), {"clone": 5.0, "install": 60.0})
        with mock.patch.object(work, "run"), mock.patch.object(work, "git"), mock.patch.object(work, "copy_env_files"):
            self.assertEqual(list(work.prepare(branch=None, start="abc", install=False)), ["clone"])

    def test_starts_the_test_services_only_when_asked_and_the_project_has_them(self):
        with (
            mock.patch.object(work, "run"),
            mock.patch.object(work, "git"),
            mock.patch.object(work, "copy_env_files"),
            mock.patch.object(work, "install_dependencies"),
            mock.patch.object(work.test_services, "up") as up,
        ):
            self.assertNotIn("services", work.prepare(branch="task/1-x", start="origin/develop"))
            up.assert_not_called()
            self.assertIn("services", work.prepare(branch="task/1-x", start="origin/develop", services=True))
            up.assert_called_once_with(work.WORK)
            up.reset_mock()
            with P.use(dataclasses.replace(TEST_PROJECT, services_compose="")):
                self.assertNotIn("services", work.prepare(branch="task/1-x", start="origin/develop", services=True))
            up.assert_not_called()


class Merge(unittest.TestCase):
    def test_a_conflict_names_the_files_and_aborts_only_when_asked(self):
        job = context.Job(kind="sync", run_id="r", repo="o/r", develop="develop", settings={}, inputs={})
        with (
            mock.patch.object(work, "merge", return_value=False),
            mock.patch.object(work, "conflicts", return_value=["a.ts"]),
            mock.patch.object(work, "abort_merge") as abort,
        ):
            self.assertEqual(primitives.merge(job, {"ref": "origin/develop"}), {"merged": False, "conflicts": ["a.ts"]})
            abort.assert_not_called()
            primitives.merge(job, {"ref": "origin/develop", "abort": True})
            abort.assert_called_once()


class HoldWorkflows(unittest.TestCase):
    """The loop's token may not push workflow files: a run's changes to them stay behind (work.hold_workflows)."""

    def setUp(self):
        import subprocess

        self.repo = Path(tempfile.mkdtemp())
        self.run = lambda *args: subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True).stdout
        self.run("init", "-q", "-b", "main")
        self.run("config", "user.name", "t")
        self.run("config", "user.email", "t@t")
        self.write(".github/workflows/ci.yml", "on: push\n")
        self.write("app.ts", "a\n")
        self.commit("base")
        self.run("update-ref", "refs/remotes/origin/develop", "HEAD")
        patcher = mock.patch.object(work, "WORK", self.repo)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name: str, text: str) -> None:
        (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / name).write_text(text)

    def commit(self, message: str) -> None:
        self.run("add", "-A")
        self.run("commit", "-q", "-m", message)

    def test_the_code_stays_committed_and_the_workflow_change_is_handed_back(self):
        self.write("app.ts", "b\n")
        self.write(".github/workflows/ci.yml", "on: [push, pull_request]\n")
        self.commit("feat: b (#1)")
        self.write(".github/workflows/new.yml", "on: push\n")
        self.write("app.ts", "c\n")
        self.commit("fix: c")
        files, patch = work.hold_workflows("origin/develop")
        self.assertEqual(files, [".github/workflows/ci.yml", ".github/workflows/new.yml"])
        self.assertIn("+on: [push, pull_request]", patch)
        self.assertEqual(self.run("diff", "--name-only", "origin/develop", "HEAD").split(), ["app.ts"])
        self.assertEqual((self.repo / "app.ts").read_text(), "c\n")
        self.assertEqual((self.repo / ".github/workflows/ci.yml").read_text(), "on: push\n")
        self.assertFalse((self.repo / ".github/workflows/new.yml").exists())
        self.assertEqual(self.run("log", "--format=%B", "-n", "1").strip(), "feat: b (#1)\n\nAlso:\n- fix: c")

    def test_a_merge_brings_in_what_its_base_has_and_is_left_alone(self):
        self.run("checkout", "-q", "-b", "feature")
        self.write("app.ts", "feature\n")
        self.commit("feat: the ticket")
        self.run("update-ref", "refs/remotes/origin/feature", "HEAD")
        self.run("checkout", "-q", "main")
        self.write(".github/workflows/ci.yml", "on: develop's change\n")
        self.commit("ci: on develop")
        self.run("checkout", "-q", "feature")
        self.run("merge", "-q", "--no-edit", "main")
        self.write("app.ts", "refactored\n")
        self.commit("refactor")
        head = self.run("rev-parse", "HEAD")
        self.assertEqual(work.hold_workflows("origin/feature"), ([], ""))
        self.assertEqual(self.run("rev-parse", "HEAD"), head)

    def test_a_run_that_only_changed_workflows_leaves_no_commit(self):
        self.write(".github/workflows/ci.yml", "on: [push]\n")
        self.commit("ci: change")
        files, _ = work.hold_workflows("origin/develop")
        self.assertEqual(files, [".github/workflows/ci.yml"])
        self.assertEqual(work.commits_ahead("origin/develop"), 0)

    def test_the_primitive_hands_on_what_the_agent_wrote_it_needs(self):
        job_dir = Path(tempfile.mkdtemp())
        (job_dir / work.WORKFLOW_NOTE).write_text("ci.yml must run the new app's tests.\n")
        job = context.Job(kind="implement", run_id="r", repo="o/r", develop="develop", settings={}, inputs={}, job_dir=job_dir)
        out = primitives.hold_workflows(job, {"upstream": "origin/develop"})
        self.assertEqual(out, {"files": [], "patch": "", "note": "ci.yml must run the new app's tests."})


class Agents(unittest.TestCase):
    def test_last_valid_json_block_wins(self):
        text = 'thinking\n```json\n{"verdict": "fail"}\n```\nmore\n```json\n{"verdict": "pass"}\n```\n'
        self.assertEqual(last_json_block(text), {"verdict": "pass"})
        self.assertIsNone(last_json_block("no verdict"))

    def test_rate_limit_is_recognised_only_on_a_failed_run(self):
        self.assertTrue(hit_rate_limit(AgentResult(1, "Error: 429 Too Many Requests")))
        self.assertTrue(hit_rate_limit(AgentResult(1, "Claude usage limit reached. Resets at 5pm")))
        self.assertFalse(hit_rate_limit(AgentResult(0, "fixed the rate limiter middleware")))
        self.assertFalse(hit_rate_limit(AgentResult(1, "TypeError: x is undefined")))

    def test_the_agent_primitive_reports_exit_quota_and_what_the_task_read(self):
        job = context.Job(kind="review", run_id="r", repo="o/r", develop="develop", settings={}, inputs={})
        ran = tasks.Ran(AgentResult(1, "x" * 5000 + " 429 Too Many Requests"), {"verdict": None})
        with mock.patch.dict(tasks.TASKS, {"review": lambda job, payload: ran}):
            out = primitives.agent(job, {"task": "review"})
        self.assertEqual(
            (out["exit_code"], out["rate_limited"], out["verdict"], len(out["output"])), (1, True, None, primitives.OUTPUT_TAIL)
        )

    def _commands(self, models, calls, **kw):
        """The command line and reader of each `run` call, without starting a process."""
        seen = []

        def fake_run(cmd, **kw):
            seen.append((cmd, kw["render"].__self__))
            return 0

        agents_ = agents_module.Agents(job_dir=Path(tempfile.mkdtemp()), timeout_sec=60, models=models, **kw)
        with mock.patch.object(agents_module, "run_streamed", side_effect=fake_run):
            for call in calls:
                agents_.run(prompt="p", workspace=Path("/tmp"), **call)
        return seen

    def test_each_claude_code_role_runs_on_its_own_model_and_is_reported_under_its_name(self):
        models = {"branch_reviewer": "sonnet", "verifier": "opus", "describer": "haiku"}
        seen = self._commands(models, [{"role": role} for role in models])
        self.assertEqual(
            [(cmd[cmd.index("--model") + 1], reader.role, reader.model) for cmd, reader in seen],
            [("sonnet", "branch_reviewer", "sonnet"), ("opus", "verifier", "opus"), ("haiku", "describer", "haiku")],
        )

    def test_a_role_runs_under_the_cli_model_and_effort_the_project_chose(self):
        models = {
            "implementer": {"agent": "claude", "model": "sonnet", "effort": "high"},
            "fixer": {"agent": "opencode", "model": "p/m", "effort": "minimal"},
            "describer": {"agent": "opencode", "model": "p/d", "effort": ""},
            "reviewer": "p/r",
        }
        seen = self._commands(models, [{"role": role} for role in models])
        implementer, fixer, describer, reviewer = (cmd for cmd, _ in seen)
        self.assertEqual((implementer[0], implementer[implementer.index("--effort") + 1]), ("claude", "high"))
        self.assertEqual(
            (fixer[:2], fixer[fixer.index("--agent") + 1], fixer[fixer.index("--variant") + 1]),
            (["opencode", "run"], "ticketloop-fixer", "minimal"),
        )
        self.assertEqual(describer[0], "opencode")
        self.assertNotIn("--agent", describer)  # not one of the core's roles: opencode's default agent
        self.assertNotIn("--variant", describer)
        self.assertEqual((reviewer[0], reviewer[reviewer.index("--model") + 1]), ("opencode", "p/r"))

    def test_a_plain_model_without_effort_adds_no_effort_flag(self):
        ((cmd, _),) = self._commands({"describer": "opus"}, [{"role": "describer"}])
        self.assertNotIn("--effort", cmd)

    def test_the_reviewer_stays_read_only_under_claude_code(self):
        models = {"reviewer": {"agent": "claude", "model": "opus"}}
        ((cmd, _),) = self._commands(models, [{"role": "reviewer", "read_only": True}], protected=("develop",))
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
        self.assertEqual(sorted(allowed), ["Glob", "Grep", "Read", "Skill"])
        self.assertIn("--append-system-prompt", cmd)

    def test_the_resolver_cannot_push_or_merge_under_claude_code(self):
        models = {"resolver": {"agent": "claude", "model": "opus"}}
        ((cmd, _),) = self._commands(models, [{"role": "resolver"}], protected=("develop", "release/*"))
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[cmd.index("--disallowedTools") + 1].split(","), ["Bash(git push:*)", "Bash(gh pr merge:*)"])
        self.assertIn("`develop`, `release/*`", cmd[cmd.index("--append-system-prompt") + 1])

    def test_a_core_role_under_claude_code_brings_its_instructions_without_the_opencode_frontmatter(self):
        models = {"fixer": {"agent": "claude", "model": "opus"}}
        ((cmd, _),) = self._commands(models, [{"role": "fixer"}])
        system = cmd[cmd.index("--append-system-prompt") + 1]
        self.assertTrue(system.startswith("You are the **fixer**"))
        self.assertNotIn("mode: primary", system)

    def test_the_live_check_still_gets_its_browser(self):
        ((cmd, _),) = self._commands({"verifier": "opus"}, [{"role": "verifier", "evidence_dir": Path("/tmp/e")}])
        self.assertIn("--mcp-config", cmd)

    def test_opencode_gets_the_same_browser_for_one_call_only(self):
        seen = []

        def fake_run(cmd, **kw):
            seen.append(kw.get("env") or {})
            return 0

        agents_ = agents_module.Agents(job_dir=Path(tempfile.mkdtemp()), timeout_sec=60, models={"implementer": "p/m"})
        with mock.patch.object(agents_module, "run_streamed", side_effect=fake_run):
            agents_.run(role="implementer", prompt="p", workspace=Path("/tmp"), evidence_dir=Path("/job/evidence"))
            agents_.run(role="implementer", prompt="p", workspace=Path("/tmp"))
        with_browser, without = seen
        config = json.loads(with_browser["OPENCODE_CONFIG_CONTENT"])
        server = config["mcp"]["playwright"]
        self.assertEqual((server["type"], server["enabled"]), ("local", True))
        self.assertIn("@playwright/mcp@0.0.83", server["command"])
        self.assertEqual(server["command"][server["command"].index("--output-dir") + 1], "/job/evidence")
        self.assertEqual(with_browser["VERIFY_EVIDENCE_DIR"], "/job/evidence")
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", without)

    def test_a_bare_model_name_is_claude_codes_and_a_provider_prefix_is_opencodes(self):
        self.assertTrue(agents_module.is_claude_model("opus"))
        self.assertFalse(agents_module.is_claude_model("anthropic/claude-opus-5"))
        self.assertFalse(agents_module.is_claude_model(""))

    def test_an_adopted_review_runs_on_its_own_model_and_claude_code_uses_its_token(self):
        def run_review(*, adopted: bool, models: dict[str, str]) -> dict:
            job = context.Job(
                kind="review",
                run_id="r",
                repo="o/r",
                develop="develop",
                settings={"agent_timeout_sec": 60, "models": models},
                job_dir=Path(tempfile.mkdtemp()),
                inputs={
                    "pr": 1,
                    "head": "feature/x",
                    "sha": "a" * 40,
                    "base": "develop",
                    "issue": None if adopted else 7,
                    "type": "impl",
                    "claims": "REQ-A-001",
                    "issue_text": "the ticket",
                    "pr_text": "Bump lodash",
                    "adopted": adopted,
                    "author": "renovate[bot]",
                },
            )
            seen: dict = {}
            passed = AgentResult(0, '```json\n{"verdict": "pass", "summary": "ok"}\n```')

            def fake_run(cmd, **kw):
                seen.update(
                    engine=cmd[0],
                    model=cmd[cmd.index("--model") + 1] if "--model" in cmd else None,
                    read_only="--dangerously-skip-permissions" not in cmd,
                    role=kw["render"].__self__.role,
                )
                kw["render"](passed.output)
                return 0

            with mock.patch.object(agents_module, "run_streamed", side_effect=fake_run):
                ran = tasks.review(job, {})
            self.assertEqual(ran.extra["verdict"]["verdict"], "pass")
            return seen

        ticket = run_review(adopted=False, models={"reviewer": "opencode-go/x", "reviewer_adopted": "opus"})
        self.assertEqual((ticket["engine"], ticket["model"], ticket["read_only"]), ("opencode", "opencode-go/x", True))
        claude = run_review(adopted=True, models={"reviewer": "opencode-go/x", "reviewer_adopted": "opus"})
        self.assertEqual((claude["engine"], claude["model"], claude["role"], claude["read_only"]), ("claude", "opus", "reviewer", True))
        opencode = run_review(adopted=True, models={"reviewer": "opencode-go/x", "reviewer_adopted": "opencode-go/y"})
        self.assertEqual((opencode["engine"], opencode["model"], opencode["read_only"]), ("opencode", "opencode-go/y", True))
        fallback = run_review(adopted=True, models={"reviewer": "opencode-go/x"})
        self.assertEqual((fallback["engine"], fallback["model"]), ("opencode", "opencode-go/x"))

    def test_opencode_agents_never_see_the_other_clis_credentials(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw)
            return 0

        agents_ = agents_module.Agents(job_dir=Path(tempfile.mkdtemp()), timeout_sec=60)
        env = {"CLAUDE_CODE_OAUTH_TOKEN": "t", "ANTHROPIC_API_KEY": "k", "PATH": "/bin"}
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(agents_module, "run_streamed", side_effect=fake_run):
            agents_.run(role="fixer", prompt="p", workspace=Path("/tmp"))
        self.assertEqual(sorted(seen["unset"]), ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"])

    def test_the_transcript_records_the_full_prompt_also_when_it_travels_as_a_file(self):
        job_dir, workspace = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        agents_ = agents_module.Agents(job_dir=job_dir, timeout_sec=60, models={"verifier": "opus"})
        big = "Verify the change.\n" + "x" * agents_module.PROMPT_INLINE_MAX
        with mock.patch.object(agents_module, "run_streamed", return_value=0):
            small = agents_.run(role="fixer", prompt="Fix it.", workspace=workspace)
            large = agents_.run(role="verifier", prompt=big, workspace=workspace)
        first = [json.loads((job_dir / r.transcript).read_text().splitlines()[0]) for r in (small, large)]
        self.assertEqual([(e["kind"], e["text"][:18]) for e in first], [("prompt", "Fix it."), ("prompt", "Verify the change.")])

    def test_section_reads_one_markdown_section(self):
        body = "## Agent\ntype: impl\n\n## Journeys\n- a.spec.ts\n\n## Other\nx"
        self.assertEqual(tasks._section(body, "Journeys"), "- a.spec.ts")


if __name__ == "__main__":
    unittest.main()
