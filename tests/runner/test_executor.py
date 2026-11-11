"""The supervisor's flows (ticketloop/jobflows.py) driving the runner's primitives, without a container.

Every primitive runs in-process; input and output go through JSON as they do over `docker exec`.
Checks, agents and git are faked: what is tested is the control flow on the supervisor and what
crosses the boundary.
"""

from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from runner import context, gate, primitives, work
from runner.agents import AgentResult
from runner.checks import GateTimeout
from runner.findings import Finding
from runner.shell import CommandError
from tests.runner.test_gate import LINT, SHORT, TEST_A, TEST_B, TYPES, FakeChecker, SpentChecker
from tests.ticketloop.fixtures import CONFIG
from ticketloop import flow, jobflows
from ticketloop.segment import PrimitiveError

SETTINGS = {
    "implementer_agent": "ticketloop-implementer",
    "reviewer_agent": "ticketloop-reviewer",
    "resolver_agent": "ticketloop-resolver",
    "fixer_agent": "ticketloop-fixer",
    "fixer_model": "m",
    "agent_timeout_sec": 60,
}
IMPLEMENT_INPUTS = {"issue": 7, "title": "T", "body": "", "type": "impl", "reqs": ["REQ-1"], "branch": "task/7-t", "base": "epic/x"}


class FakeAgents:
    """Each call returns the next queued result (default: a clean exit); records every prompt."""

    def __init__(self, *results: AgentResult) -> None:
        self.results = list(results)
        self.prompts: list[str] = []

    def _next(self, prompt: str) -> AgentResult:
        self.prompts.append(prompt)
        return self.results.pop(0) if self.results else AgentResult(0, "done")

    def opencode(self, *, agent, prompt, workspace, read_only=False, model=None):
        return self._next(prompt)

    def claude(self, *, role, prompt, workspace, evidence_dir=None):
        return self._next(prompt)


class InProcess:
    """A container run without a container: what segment.Segment does, minus Docker."""

    def __init__(self, job: context.Job) -> None:
        self.job = job
        self.calls: list[str] = []
        self.notes: list[str] = []

    def call(self, primitive: str, **payload: Any) -> dict[str, Any]:
        self.calls.append(primitive)
        try:
            out = primitives.PRIMITIVES[primitive](self.job, json.loads(json.dumps(payload)))
        except CommandError as error:
            raise PrimitiveError("infra", str(error)) from error
        except Exception as error:
            raise PrimitiveError("crash", repr(error)) from error
        return json.loads(json.dumps(out))

    def note(self, message: str) -> None:
        self.notes.append(message)


class Harness:
    """Fakes for checks, agents and git; `fixer_changes`: what each fixer round changes."""

    def __init__(
        self,
        test: unittest.TestCase,
        *,
        checker=None,
        agents=None,
        change=(),
        fixer_changes=(),
        preflight=None,
        ahead=1,
        delta=None,
        held=((), ""),
    ):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.checker = checker or FakeChecker()
        self.agents = agents or FakeAgents()
        self.change = list(change)
        # What changed since the commit a refactoring started from (gate.head is "sha"); None: all of `change`.
        self.delta = list(delta) if delta is not None else None
        self.fixer_changes = list(fixer_changes)
        self.preflight = list(preflight) if isinstance(preflight, list) else [preflight]
        self.ahead = ahead
        self.patches = contextlib.ExitStack()
        test.addCleanup(self.patches.close)
        p = self.patches.enter_context
        p(mock.patch.object(primitives, "_checker", side_effect=lambda job, payload: self._checker(payload)))
        p(mock.patch.object(primitives, "_keep"))
        p(mock.patch.object(context.Job, "agents", new_callable=mock.PropertyMock, return_value=self.agents))
        p(mock.patch.object(gate.checks, "changed_files", side_effect=self._changed_files))
        p(mock.patch.object(gate, "changed_between", side_effect=self._changed))
        p(mock.patch.object(gate, "head", return_value="sha"))
        p(mock.patch.object(gate, "merge_base", return_value="base"))
        p(mock.patch.object(gate, "commit", return_value=True))
        p(
            mock.patch.object(
                gate, "preflight", side_effect=lambda ws: self.preflight.pop(0) if len(self.preflight) > 1 else self.preflight[0]
            )
        )
        p(mock.patch.object(gate, "log"))
        self.prepare = p(mock.patch.object(work, "prepare", return_value={"clone": 4.4, "install": 60.2}))
        self.commit_all = p(mock.patch.object(work, "commit_all", return_value=True))
        p(mock.patch.object(work, "commits_ahead", side_effect=lambda base: self.ahead))
        # Workflow files the run's commits changed, and their diff (work.hold_workflows takes them out).
        self.hold_workflows = p(mock.patch.object(work, "hold_workflows", return_value=(list(held[0]), held[1])))
        p(mock.patch.object(work, "diff", return_value="diff of the round"))
        p(mock.patch.object(work, "epic_journeys", return_value=[]))
        self.merge = p(mock.patch.object(work, "merge", return_value=True))
        p(mock.patch.object(work, "conflicts", return_value=["a.ts"]))
        p(mock.patch.object(work, "abort_merge"))
        self.merge_problem = p(mock.patch.object(work, "merge_problem", return_value=None))

    def _checker(self, payload: dict[str, Any]) -> FakeChecker:
        self.checker.compare_ref = payload["compare_ref"]
        return self.checker

    def _changed_files(self, workspace: Path, since: str) -> list[str]:
        return self.delta if since == "sha" and self.delta is not None else self.change

    def _changed(self, workspace: Path, since: str) -> list[str]:
        if since == "base":  # the whole change since the merge base
            return self.change
        return self.fixer_changes.pop(0) if self.fixer_changes else []

    def job(self, kind: str, inputs: dict[str, Any] | None = None, config=CONFIG) -> tuple[jobflows.Job, InProcess]:
        runner_job = context.Job(
            kind=kind, run_id="r", repo="o/r", develop="develop", settings=SETTINGS, inputs=inputs or {}, job_dir=self.dir
        )
        box = InProcess(runner_job)
        return jobflows.Job(kind=kind, config=config, inputs=inputs or {}, box=box), box

    def gate(
        self, *, rounds: int = 4, scope: dict[str, Any] | None = None, base: str = "epic/x", ticket_type: str = ""
    ) -> tuple[jobflows.GateRun, str, InProcess]:
        j, box = self.job("implement")
        j.gate = jobflows.GateRun(base=base, context="Ticket #1", rounds=rounds, budget_sec=600, scope=scope, ticket_type=ticket_type)
        outcome = flow.execute(jobflows.GATE, j)
        return j.gate, outcome, box

    def run(self, kind: str, inputs: dict[str, Any], config=CONFIG) -> tuple[dict[str, Any], InProcess]:
        runner_job = context.Job(kind=kind, run_id="r", repo="o/r", develop="develop", settings=SETTINGS, inputs=inputs, job_dir=self.dir)
        box = InProcess(runner_job)
        return jobflows.run(kind, box, config, inputs), box


NO_COVERAGE = {"coverage": False, "specs": False, "e2e_files": []}


class Gate(unittest.TestCase):
    def test_the_fixer_gets_every_finding_and_the_recheck_is_targeted(self):
        checker = FakeChecker(**{"static:web-app": [[LINT]], "tests:web-app:related": [[TEST_A]], "tests:web-app:files": [[TEST_A]]})
        h = Harness(
            self,
            checker=checker,
            change=["apps/web-app/src/a.tsx", "apps/web-app/src/a.test.tsx"],
            fixer_changes=[["apps/web-app/src/a.test.tsx"]],
        )
        g, outcome, _ = h.gate()
        self.assertEqual(outcome, "green")
        self.assertEqual(len(h.agents.prompts), 1)
        self.assertIn("web-app | eslint | apps/web-app/src/a.tsx", h.agents.prompts[0])
        self.assertIn("web-app | test | apps/web-app/src/a.test.tsx | A renders", h.agents.prompts[0])
        self.assertEqual(
            checker.calls[-4:],
            [
                ("autofix", ("apps/web-app/src/a.test.tsx",)),
                ("static", "web-app"),
                ("tests", "web-app", "related", ("apps/web-app/src/a.test.tsx",), ()),
                ("diff-coverage", "web-app"),
            ],
        )
        self.assertEqual([entry["round"] for entry in g.timings], [0, 1])
        self.assertEqual([entry["red"] for entry in g.timings], [2, 0])

    def test_short_coverage_is_remeasured_through_the_files_that_fell_short(self):
        checker = FakeChecker(**{"coverage:web-app": [[SHORT]]})
        h = Harness(
            self,
            checker=checker,
            change=["apps/web-app/src/a.tsx", "apps/web-app/src/a.test.tsx"],
            fixer_changes=[["apps/web-app/src/a.test.tsx"]],
        )
        _, outcome, _ = h.gate()
        self.assertEqual(outcome, "green")
        self.assertIn(
            ("tests", "web-app", "related", ("apps/web-app/src/a.test.tsx", "apps/web-app/src/a.tsx"), ("apps/web-app/src/a.tsx",)),
            checker.calls,
        )

    def test_a_budget_spent_in_the_tests_ends_the_gate_green_with_the_rest_noted(self):
        h = Harness(self, checker=SpentChecker("web-app"), change=["apps/web-app/src/a.tsx"])
        g, outcome, _ = h.gate(scope=NO_COVERAGE)
        self.assertEqual((outcome, g.verdict["ok"]), ("green", True))
        self.assertEqual(g.report()["unverified"], ["web-app tests"])

    def test_a_config_change_is_noted_as_left_to_ci(self):
        h = Harness(self, change=["apps/web-app/vite.config.ts", "apps/web-app/src/a.tsx"])
        g, outcome, _ = h.gate(scope=NO_COVERAGE)
        self.assertEqual((outcome, g.report()["deferred"]), ("green", ["web-app"]))

    def test_only_flaky_left_after_the_budget_is_green_with_a_note(self):
        checker = FakeChecker(**{"tests:web-app:related": [[TEST_A], [TEST_A]], "tests:web-app:files": [[], []]})
        h = Harness(self, checker=checker, change=["apps/web-app/src/a.tsx"], fixer_changes=[["apps/web-app/src/a.test.tsx"]])
        g, outcome, _ = h.gate(rounds=1, scope=NO_COVERAGE)
        self.assertEqual(outcome, "green")
        self.assertEqual(g.report()["flaky"], [TEST_A.key])

    def test_two_rounds_without_progress_stop_the_loop(self):
        checker = FakeChecker(**{"static:web-app": [[LINT], [LINT], [LINT]]})
        h = Harness(self, checker=checker, change=["apps/web-app/src/a.tsx"], fixer_changes=[["apps/web-app/src/a.tsx"]] * 5)
        g, outcome, _ = h.gate(scope=NO_COVERAGE)
        self.assertEqual((outcome, g.verdict["kind"]), ("red", "lint"))
        self.assertEqual(len(h.agents.prompts), 2)
        self.assertIn("two rounds in a row", g.verdict["detail"])
        # The round after an unchanged result is told what the previous one tried.
        self.assertIn("diff of the round", h.agents.prompts[1])

    def test_a_spent_round_budget_fails_with_the_kind_of_what_is_left(self):
        checker = FakeChecker(
            **{
                "static:web-app": [[LINT]],
                "tests:backend:related": [[TEST_B], [TEST_B]],
                "tests:backend:files": [[TEST_B], [TEST_B]],
            }
        )
        h = Harness(
            self, checker=checker, change=["apps/backend/src/b.ts", "apps/web-app/src/a.tsx"], fixer_changes=[["apps/backend/src/b.ts"]]
        )
        g, outcome, _ = h.gate(rounds=1, scope=NO_COVERAGE)
        self.assertEqual((outcome, g.verdict["kind"]), ("red", "test"))
        self.assertEqual(len(h.agents.prompts), 1)

    def test_a_round_that_changes_nothing_is_not_rechecked(self):
        checker = FakeChecker(**{"static:web-app": [[LINT]]})
        h = Harness(self, checker=checker, change=["apps/web-app/src/a.tsx"])
        g, outcome, _ = h.gate(rounds=2, scope=NO_COVERAGE)
        self.assertEqual(outcome, "red")
        verify = [
            ("autofix", ("apps/web-app/src/a.tsx",)),
            ("static", "web-app"),
            ("tests", "web-app", "related", ("apps/web-app/src/a.tsx",), ()),
        ]
        self.assertEqual(checker.calls, verify)
        self.assertEqual(len(h.agents.prompts), 2)
        self.assertEqual([entry["steps"] for entry in g.timings[1:]], [[], []])

    def test_a_large_report_goes_into_a_file(self):
        big = [Finding("web-app", "test", f"apps/web-app/src/{n}.test.tsx", "case", "x" * 2_000) for n in range(40)]
        checker = FakeChecker(**{"tests:web-app:related": [big], "tests:web-app:files": [big]})
        h = Harness(self, checker=checker, change=["apps/web-app/src/a.tsx"])
        with mock.patch.object(gate, "scratch_dir", return_value=h.dir):
            h.gate(rounds=1, scope=NO_COVERAGE)
        self.assertTrue((h.dir / "gate-round-1.md").is_file())
        self.assertIn(f"`{h.dir / 'gate-round-1.md'}`", h.agents.prompts[0])
        self.assertLess(len(h.agents.prompts[0]), 20_000)

    def test_a_rate_limited_fixer_ends_the_gate(self):
        checker = FakeChecker(**{"static:web-app": [[LINT]]})
        h = Harness(
            self, checker=checker, change=["apps/web-app/src/a.tsx"], agents=FakeAgents(AgentResult(1, "Error: 429 Too Many Requests"))
        )
        g, outcome, _ = h.gate(scope=NO_COVERAGE)
        self.assertEqual((outcome, g.verdict["kind"]), ("rate-limit", "rate-limit"))
        self.assertIn("429", g.verdict["detail"])

    def test_infra_before_anything_runs(self):
        h = Harness(self, preflight="docker info: down")
        g, outcome, box = h.gate()
        self.assertEqual((outcome, g.verdict["kind"], g.verdict["detail"]), ("infra", "infra", "docker info: down"))
        self.assertEqual(box.calls, ["preflight"])

    def test_red_because_the_stack_died_is_infra(self):
        checker = FakeChecker(**{"static:web-app": [[LINT]] * 5})
        h = Harness(self, checker=checker, change=["apps/web-app/src/a.tsx"], preflight=[None, "compose: exited"])
        g, outcome, _ = h.gate(rounds=0, scope=NO_COVERAGE)
        self.assertEqual((outcome, g.verdict["kind"]), ("infra", "infra"))

    def test_standalone_tickets_run_specs_coverage_task_branches_do_not(self):
        for base, specs in (("develop", True), ("epic/x", False)):
            with self.subTest(base=base):
                h = Harness(self)
                g, outcome, _ = h.gate(base=base)
                self.assertEqual(outcome, "green")
                self.assertEqual(("specs",) in h.checker.calls, specs)
                self.assertEqual(g.scope["specs"], specs)
                self.assertEqual(g.timings[0]["round"], 0)

    def test_security_tickets_skip_specs_coverage(self):
        h = Harness(self)
        g, outcome, _ = h.gate(base="develop", ticket_type="security")
        self.assertEqual(outcome, "green")
        self.assertNotIn(("specs",), h.checker.calls)
        self.assertFalse(g.scope["specs"])

    def test_a_spent_budget_reports_the_last_complete_pass(self):
        class Slow(FakeChecker):
            def static(self, app, files=None):
                if len(self.calls) > 2:
                    raise GateTimeout()
                return super().static(app, files)

        checker = Slow(**{"static:web-app": [[TYPES]]})
        h = Harness(self, checker=checker, change=["apps/web-app/src/a.tsx"], fixer_changes=[["apps/web-app/src/a.tsx"]])
        g, outcome, _ = h.gate(scope=NO_COVERAGE)
        self.assertEqual((outcome, g.verdict["kind"]), ("timeout", "timeout"))
        self.assertIn("typecheck", g.verdict["detail"])


class Implement(unittest.TestCase):
    def test_green_returns_its_commits_gate_times_and_prepare_times(self):
        h = Harness(self, ahead=2)
        result, box = h.run("implement", IMPLEMENT_INPUTS)
        self.assertEqual((result["ok"], result["commits"]), (True, 2))
        self.assertEqual(result["extra"]["prepare_sec"], {"clone": 4, "install": 60})
        self.assertEqual(result["extra"]["gate"]["rounds"][0]["round"], 0)
        self.assertIn("agent_sec", result["extra"])
        self.assertEqual(box.calls[:4], ["setup", "prepare", "agent", "commit"])
        h.commit_all.assert_any_call("feat: T (#7)")

    def test_workflow_changes_leave_the_container_held_back_with_what_the_agent_wrote(self):
        h = Harness(self, held=([".github/workflows/ci.yml"], "+on: pull_request"))
        (h.dir / work.WORKFLOW_NOTE).write_text("ci.yml must also run on pull requests.\n")
        result, box = h.run("implement", IMPLEMENT_INPUTS)
        self.assertTrue(result["ok"])
        h.hold_workflows.assert_called_once_with("origin/epic/x")  # a new ticket branch sits on its base
        self.assertLess(box.calls.index("hold-workflows"), len(box.calls) - 1)  # before the commits are counted
        self.assertEqual(
            result["extra"]["workflow_change"],
            {"files": [".github/workflows/ci.yml"], "patch": "+on: pull_request", "note": "ci.yml must also run on pull requests."},
        )

    def test_without_a_workflow_change_the_result_names_none(self):
        result, _ = Harness(self).run("implement", IMPLEMENT_INPUTS)
        self.assertNotIn("workflow_change", result["extra"])

    def test_nothing_committed_is_empty_infra_or_a_quota(self):
        for agent, kind in (
            (AgentResult(0, "nothing to do"), "empty"),
            (AgentResult(1, "TypeError"), "infra"),
            (AgentResult(1, "Claude usage limit reached"), "rate-limit"),
        ):
            with self.subTest(kind=kind):
                h = Harness(self, agents=FakeAgents(agent), ahead=0)
                result, box = h.run("implement", IMPLEMENT_INPUTS)
                self.assertEqual((result["ok"], result["kind"]), (False, kind))
                self.assertNotIn("preflight", box.calls)

    def test_a_red_gate_is_the_runs_failure_with_its_commits(self):
        checker = FakeChecker(**{"static:web-app": [[LINT]] * 9})
        h = Harness(self, checker=checker, change=["apps/web-app/src/a.tsx"], fixer_changes=[["apps/web-app/src/a.tsx"]] * 9)
        result, _ = h.run("implement", IMPLEMENT_INPUTS)
        self.assertEqual((result["ok"], result["kind"], result["commits"]), (False, "lint", 1))

    def test_a_failing_command_is_infra_and_keeps_the_prepare_times(self):
        h = Harness(self)
        with mock.patch.object(work, "commit_all", side_effect=CommandError(["git"], 1, "boom")):
            result, _ = h.run("implement", IMPLEMENT_INPUTS)
        self.assertEqual((result["kind"], result["extra"]), ("infra", {"prepare_sec": {"clone": 4, "install": 60}}))

    def test_a_bug_in_a_step_or_a_primitive_is_a_crash(self):
        h = Harness(self)
        with mock.patch.object(jobflows, "_int", side_effect=KeyError("x")):
            result, _ = h.run("implement", IMPLEMENT_INPUTS)
        self.assertEqual(result["kind"], "crash")
        self.assertIn("KeyError", result["detail"])
        with mock.patch.object(work, "commits_ahead", side_effect=ValueError("y")):
            result, _ = h.run("implement", IMPLEMENT_INPUTS)
        self.assertEqual((result["kind"], result["detail"]), ("crash", "ValueError('y')"))


class Review(unittest.TestCase):
    INPUTS = {"pr": 12, "head": "task/7-t", "sha": "abc", "base": "epic/x", "issue": 7, "issue_text": "", "pr_text": ""}

    def test_a_second_try_when_the_first_gave_no_verdict(self):
        verdict = '```json\n{"verdict": "pass", "summary": "ok"}\n```'
        h = Harness(self, agents=FakeAgents(AgentResult(0, "no verdict"), AgentResult(0, verdict)))
        result, _ = h.run("review", self.INPUTS)
        self.assertEqual((result["ok"], result["verdict"]["verdict"]), (True, "pass"))
        self.assertEqual(len(h.agents.prompts), 2)

    def test_no_usable_verdict_twice(self):
        h = Harness(self)
        result, _ = h.run("review", self.INPUTS)
        self.assertEqual((result["ok"], result["kind"]), (False, "no-verdict"))
        self.assertEqual(len(h.agents.prompts), 2)
        h.prepare.assert_called_once_with(branch=None, start="abc", install=False)


class BranchReview(unittest.TestCase):
    INPUTS = {"branch": "epic/x", "subject": "epic #1", "slug": "x"}

    def test_an_agent_that_never_ran_fails_without_a_commit(self):
        h = Harness(self, agents=FakeAgents(AgentResult(1, "Failed to authenticate. API Error: 401 Invalid bearer token")))
        result, _ = h.run("branch-review", self.INPUTS)
        self.assertEqual((result["ok"], result["kind"]), (False, "infra"))
        self.assertIn("401", result["detail"])
        h.commit_all.assert_not_called()

    def test_a_quota_stop_is_a_rate_limit(self):
        h = Harness(self, agents=FakeAgents(AgentResult(1, "Claude usage limit reached")))
        self.assertEqual(h.run("branch-review", self.INPUTS)[0]["kind"], "rate-limit")

    def test_commits_after_a_successful_run(self):
        h = Harness(self, ahead=1)
        result, _ = h.run("branch-review", self.INPUTS)
        self.assertEqual((result["ok"], result["commits"]), (True, 1))
        h.commit_all.assert_called_once_with("refactor(x): branch-review")

    def test_a_conflict_with_the_integration_branch_goes_to_the_resolver(self):
        h = Harness(self)
        h.merge.return_value = False
        h.merge_problem.return_value = None
        result, box = h.run("branch-review", self.INPUTS)
        self.assertTrue(result["ok"])
        self.assertLess(box.calls.index("agent"), box.calls.index("commit"))
        self.assertIn("Conclude the merge of `origin/develop`", h.agents.prompts[0])

    def test_a_conflict_the_resolver_cannot_settle_stays_a_conflict(self):
        h = Harness(self)
        h.merge.return_value = False
        h.merge_problem.return_value = "Conflict markers left in a.ts"
        result, box = h.run("branch-review", self.INPUTS)
        self.assertEqual(result["kind"], "conflict")
        self.assertEqual(box.calls.count("agent"), 1)

    def test_the_gate_after_the_refactoring_runs_only_the_tests_of_what_it_changed(self):
        checker = FakeChecker()
        h = Harness(self, checker=checker, change=["apps/backend/src/a.ts", "apps/web-app/src/b.tsx"], delta=["apps/web-app/src/b.tsx"])
        result, _ = h.run("branch-review", self.INPUTS)
        self.assertTrue(result["ok"])
        # The whole epic is looked at statically; its tickets passed their own tests and diff coverage.
        self.assertIn(("static", "backend"), checker.calls)
        self.assertEqual(
            [call for call in checker.calls if call[0] == "tests"], [("tests", "web-app", "related", ("apps/web-app/src/b.tsx",), ())]
        )
        self.assertFalse([call for call in checker.calls if call[0] == "diff-coverage"])


class SyncAndResolve(unittest.TestCase):
    def test_sync_merges_or_reports_the_conflict(self):
        h = Harness(self, ahead=1)
        self.assertEqual(h.run("sync", {"branch": "epic/x"})[0]["commits"], 1)
        h.merge.return_value = False
        self.assertEqual(h.run("sync", {"branch": "epic/x"})[0]["kind"], "conflict")

    def test_an_unresolved_merge_skips_the_gate(self):
        h = Harness(self)
        h.merge.return_value = False
        with mock.patch.object(work, "merge_problem", return_value="Conflict markers left in a.ts"):
            result, box = h.run("resolve", {"pr": 12, "issue": 7, "head": "task/7-t", "base": "epic/x"})
        self.assertEqual((result["kind"], result["detail"]), ("unresolved", "Conflict markers left in a.ts"))
        self.assertIn("`a.ts`", h.agents.prompts[0])
        self.assertNotIn("preflight", box.calls)


class PrFix(unittest.TestCase):
    def inputs(self, tmp: Path, history: list[str]) -> dict[str, Any]:
        ci_dir = tmp / "ci"
        (ci_dir / "logs").mkdir(parents=True)
        (ci_dir / "logs" / "1.log").write_text("Backend Quality Checks\tRun ESLint\terror\n")
        (ci_dir / "checks.json").write_text(json.dumps([{"name": "Backend Quality Checks", "log": "logs/1.log"}]))
        return {"branch": "epic/x", "pr": 1, "round": 3, "red": ["Backend Quality Checks"], "history": history, "base": "develop"}

    def test_stops_before_the_checkout_when_two_rounds_left_the_same_findings(self):
        h = Harness(self)
        from runner import ci
        from runner import findings as F

        inputs = self.inputs(h.dir, [])
        digest = F.digest(ci.findings(h.dir / "ci"))
        result, _ = h.run("pr-fix", {**inputs, "history": [digest, digest]})
        h.prepare.assert_not_called()
        self.assertEqual((result["ok"], result["kind"], result["extra"]["digest"]), (False, "no-progress", digest))

    def test_pushed_whatever_the_local_recheck_says(self):
        checker = FakeChecker(**{"static:backend": [[LINT], [LINT], [LINT]]})
        h = Harness(self, checker=checker, fixer_changes=[["apps/backend/src/b.ts"]] * 5, ahead=1)
        result, _ = h.run("pr-fix", self.inputs(h.dir, []))
        self.assertEqual((result["ok"], result["gate_ok"], result["commits"]), (True, False, 1))
        self.assertEqual(result["extra"]["gate"]["rounds"][0]["round"], 0)
        self.assertIn("fix_sec", result["extra"]["gate"]["rounds"][0])

    def test_a_failure_develop_has_too_is_preexisting(self):
        h = Harness(self)
        red_on_develop = {"timeout": False, "findings": [{"app": "", "check": "x"}], "summary": "x"}
        with mock.patch.dict(primitives.PRIMITIVES, {"preexisting": lambda job, payload: red_on_develop}):
            result, box = h.run("pr-fix", self.inputs(h.dir, []))
        self.assertEqual((result["ok"], result["kind"]), (False, "preexisting"))
        self.assertNotIn("agent", box.calls)


class AfterCi(unittest.TestCase):
    def test_describe_needs_a_written_body(self):
        inputs = {"subject": "ticket #7", "branch": "task/7-t", "sha": "abc", "pr": 12, "deliverables": "-", "checks": "-"}
        h = Harness(self)
        result, _ = h.run("pr-describe", inputs)
        self.assertEqual((result["ok"], result["kind"]), (False, "empty"))

        class Writes(FakeAgents):
            def claude(self, *, role, prompt, workspace, evidence_dir=None):
                (h.dir / "pr-body.md").write_text("The PR text")
                return super().claude(role=role, prompt=prompt, workspace=workspace)

        h2 = Harness(self, agents=Writes())
        h2.dir = h.dir
        result, _ = h2.run("pr-describe", inputs)
        self.assertTrue(result["ok"])

    def test_live_verification_returns_the_verdict(self):
        verdict = '```json\n{"verdict": "PASS", "steps": []}\n```'
        h = Harness(self, agents=FakeAgents(AgentResult(0, verdict)))
        inputs = {"subject": "ticket #7", "branch": "task/7-t", "sha": "abc", "pr": 12, "deliverables": "-", "plan": "-"}
        result, _ = h.run("live-verify", inputs)
        self.assertEqual((result["ok"], result["verdict"]["verdict"]), (True, "PASS"))
        self.assertEqual(result["detail"], "")
        self.assertTrue((h.dir / "evidence").is_dir())

    def test_live_verification_without_a_verdict_keeps_the_output_tail(self):
        tail = "Error: the app never came up"
        h = Harness(self, agents=FakeAgents(AgentResult(0, tail)))
        inputs = {"subject": "ticket #7", "branch": "task/7-t", "sha": "abc", "pr": 12, "deliverables": "-", "plan": "-"}
        result, _ = h.run("live-verify", inputs)
        self.assertEqual((result["ok"], result["verdict"]), (True, {}))
        self.assertEqual(result["detail"], tail)


if __name__ == "__main__":
    unittest.main()
