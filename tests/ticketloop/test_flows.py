from __future__ import annotations

import contextlib
import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ticketloop.test_decide import CONFIG
from ticketloop import evidence, flows, jobs, mirror, sandbox
from ticketloop.shell import CommandError


def _ctx(tmp: Path, **kw) -> flows.Context:
    config = dataclasses.replace(CONFIG, runs_dir=tmp / "runs", logs_dir=tmp / "logs", state_dir=tmp)
    return flows.Context(config=config, github=mock.Mock(), run_id="r1", **kw)


class RunStep(unittest.TestCase):
    def run_steps(self, tmp: Path, *steps: dict):
        ctx = _ctx(tmp)
        box = sandbox.Box(name="ticketloop-shop-run-review.pr12", job_id="review.pr12", slot=1, warm=True, ready_sec=4.0)
        calls = []
        with (
            mock.patch.object(flows.mirror, "show") as show,
            mock.patch.object(flows.jobs, "live_jobs", return_value=frozenset()),
            mock.patch.object(flows.sandbox, "exec_", side_effect=lambda b, cmd, **k: calls.append(cmd)),
            mock.patch.object(flows.sandbox, "put_file"),
            mock.patch.object(flows.sandbox, "run_job", side_effect=lambda b, kind, **k: calls.append(kind) or 0),
            mock.patch.object(flows.sandbox, "collect"),
            mock.patch.object(flows.sandbox, "read_result", return_value={"ok": True}),
        ):
            for step in steps:
                flows.run_step(ctx, box, inputs={}, log_path=tmp / "x.log", take_commits=False, **step)
        return ctx, calls, show

    def test_a_second_step_inherits_the_container_and_starts_with_an_empty_job_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, calls, show = self.run_steps(
                Path(tmp), {"kind": "review", "key": "review-pr12"}, {"kind": "review-fix", "key": "review-fix-pr12", "step": "review-fix"}
            )
        clear = ["find", sandbox.CONTAINER_JOB_DIR, "-mindepth", "1", "-delete"]
        self.assertEqual(calls, [clear, "review", clear, "review-fix"])
        self.assertEqual([(r["step"], r["container"]) for r in ctx.runs], [("review", "warm"), ("review-fix", "inherited")])
        self.assertEqual(ctx.runs[0]["ready_sec"], 4)
        self.assertNotIn("ready_sec", ctx.runs[1])
        self.assertEqual([c.kwargs["step"] for c in show.call_args_list], ["", "review-fix"])


class ImplementChain(unittest.TestCase):
    def run_implement(self, tmp: Path, outcomes: list[str], *, epic_branch="epic/x", merge="auto-merge"):
        ctx = _ctx(tmp)
        ctx.config = dataclasses.replace(ctx.config, spec=dataclasses.replace(ctx.config.spec, sub_pr_merge=merge))
        self.ctx = ctx
        opened, steps = [], []

        @contextlib.contextmanager
        def container(config, job_id, step=""):
            opened.append(job_id)
            yield sandbox.Box(name=f"c{len(opened)}", job_id=job_id, slot=1)

        def run_step(ctx_, box, *, kind, step="", **kw):
            steps.append((box.name, step or kind))
            if kind == "sync":
                return flows.Outcome(ok=True, kind="", detail="", commits=0, gate_ok=True, verdict=None, sha=None, job_dir=tmp)
            kind_ = outcomes.pop(0)
            return flows.Outcome(
                ok=kind_ == "",
                kind=kind_,
                detail="",
                commits=1,
                gate_ok=True,
                verdict=None,
                sha="a" * 40 if kind_ == "" else None,
                job_dir=tmp,
            )

        raw = {"title": "T", "body": ""}
        parsed = flows.contract.TicketContract(type="impl")
        epic = {"number": 1, "body": ""} if epic_branch else None
        ctx.github.read_marker.return_value = (None, {})
        ctx.github.find_pull_request.return_value = 30
        with (
            mock.patch.object(flows, "_ticket_of", return_value=(raw, parsed, epic_branch, epic)),
            mock.patch.object(flows, "workspace"),
            mock.patch.object(flows.sandbox, "container", side_effect=container),
            mock.patch.object(flows, "run_step", side_effect=run_step),
            mock.patch.object(flows, "log"),
        ):
            flows.implement(ctx, 7)
        return opened, steps

    def test_sync_and_implement_share_one_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            opened, steps = self.run_implement(Path(tmp), [""])
        self.assertEqual(opened, ["implement.issue7"])
        self.assertEqual(steps, [("c1", "sync"), ("c1", "implement")])

    def test_an_infra_failure_retries_sync_and_implement_in_a_fresh_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            opened, steps = self.run_implement(Path(tmp), ["infra", ""])
        self.assertEqual(opened, ["implement.issue7", "implement.issue7"])
        self.assertEqual(steps, [("c1", "sync"), ("c1", "implement"), ("c2", "sync"), ("c2", "implement")])

    def test_auto_merge_is_armed_only_where_rulesets_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_implement(Path(tmp), [""])
            self.ctx.github.merge.assert_called_once_with(30, method="squash", auto=True)
            self.run_implement(Path(tmp), [""], merge="supervisor")
            self.ctx.github.merge.assert_not_called()

    def test_without_an_epic_there_is_nothing_to_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            opened, steps = self.run_implement(Path(tmp), [""], epic_branch=None)
        self.assertEqual(steps, [("c1", "implement")])


class Continue(unittest.TestCase):
    def go(self, ctx, *, action="review-fix", then=None, read=None):
        ran = []
        with (
            mock.patch.object(flows.decide, "next_step", return_value=flows.decide.Action(action, 12) if action else None) as next_step,
            mock.patch.object(flows, "log"),
        ):
            flows._continue(ctx, "review", read or (lambda: "pr"), then or (lambda: ran.append("fix")))
        return ran, next_step

    def test_runs_the_chained_step_and_joins_the_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            ctx.result = "❌ rot"

            def fix():
                ctx.result = "✅ umgesetzt"

            self.go(ctx, then=fix)
        self.assertEqual(ctx.result, "❌ rot → ✅ umgesetzt")

    def test_nothing_runs_when_decide_would_start_something_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            ran, _ = self.go(_ctx(Path(tmp)), action=None)
        self.assertEqual(ran, [])

    def test_nothing_runs_without_time_for_a_whole_step(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(flows.time, "monotonic", return_value=0.0):
            ran, next_step = self.go(_ctx(Path(tmp), deadline=1.0))
        self.assertEqual(ran, [])
        next_step.assert_not_called()

    def test_a_failed_read_leaves_the_step_to_the_next_tick(self):
        def broken():
            raise RuntimeError("api down")

        with tempfile.TemporaryDirectory() as tmp:
            ran, _ = self.go(_ctx(Path(tmp)), read=broken)
        self.assertEqual(ran, [])

    def test_infrastructure_in_the_chained_step_does_not_crash_the_job(self):
        def broken():
            raise CommandError(["docker", "exec"], 1, "gone")

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            ctx.result = "❌ rot"
            self.go(ctx, then=broken)
        self.assertEqual(ctx.result, "❌ rot → ⚠️ review-fix aborted, runs again")


class ChainedFlows(unittest.TestCase):
    @contextlib.contextmanager
    def one_container(self, opened):
        @contextlib.contextmanager
        def container(config, job_id, step=""):
            opened.append(job_id)
            yield sandbox.Box(name=f"ticketloop-shop-run-{job_id}", job_id=job_id, slot=1)

        with mock.patch.object(flows.sandbox, "container", side_effect=container):
            yield

    def test_review_and_its_fix_share_the_reviewers_container(self):
        opened, calls = [], []
        with tempfile.TemporaryDirectory() as tmp, self.one_container(opened):
            ctx = _ctx(Path(tmp))
            with (
                mock.patch.object(flows, "_review", side_effect=lambda c, n, box: calls.append(("review", box.name))),
                mock.patch.object(flows, "review_fix", side_effect=lambda c, n, box: calls.append(("review-fix", box.name))),
                mock.patch.object(flows.snapshot, "pull_request", return_value="fresh pr") as read,
                mock.patch.object(flows.decide, "next_step", return_value=flows.decide.Action("review-fix", 12)) as next_step,
            ):
                flows.review(ctx, 12)
        self.assertEqual(opened, ["review.pr12"])
        self.assertEqual(calls, [("review", "ticketloop-shop-run-review.pr12"), ("review-fix", "ticketloop-shop-run-review.pr12")])
        read.assert_called_once_with(ctx.github, ctx.config, 12)
        self.assertEqual(next_step.call_args.args[:2], ("review", "fresh pr"))

    def test_describe_then_live_verification_in_one_container(self):
        opened, calls = [], []
        with tempfile.TemporaryDirectory() as tmp, self.one_container(opened):
            ctx = _ctx(Path(tmp))
            with (
                mock.patch.object(flows, "_pr_describe", side_effect=lambda c, box, n: calls.append(("describe", box.name))),
                mock.patch.object(flows, "pr_live_verify", side_effect=lambda c, n, box: calls.append(("live", box.name))),
                mock.patch.object(flows.snapshot, "pull_request"),
                mock.patch.object(flows.decide, "next_step", return_value=flows.decide.Action("pr-live-verify", 12)),
            ):
                flows.pr_describe(ctx, 12)
        self.assertEqual(opened, ["pr-describe.pr12"])
        self.assertEqual(calls, [("describe", "ticketloop-shop-run-pr-describe.pr12"), ("live", "ticketloop-shop-run-pr-describe.pr12")])

    def test_a_standalone_fix_gets_a_container_of_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(Path(tmp))
            with mock.patch.object(flows, "run_in_container", return_value="x") as own, mock.patch.object(flows, "run_step") as shared:
                flows._run(
                    ctx, None, job_id="review-fix.pr12", step="review-fix", kind="review-fix", key="k", inputs={}, log_path=Path(tmp)
                )
            own.assert_called_once()
            self.assertEqual(own.call_args.kwargs["job_id"], "review-fix.pr12")
            shared.assert_not_called()


class ReviewFixRound(unittest.TestCase):
    def run_fix(self, tmp: Path, run):
        ctx = _ctx(tmp)
        marker = {"review_rounds": 1}
        ctx.github.read_marker.return_value = (None, marker)
        ctx.github.update_marker.side_effect = lambda number, **kw: marker.update(kw)
        ctx.github.pull_request.return_value = {"head": {"ref": "issue-7-x"}, "base": {"ref": "epic/x"}}
        with (
            mock.patch.object(flows, "workspace"),
            mock.patch.object(flows, "_claims_of", return_value=""),
            mock.patch.object(flows, "_latest_findings", return_value=""),
            mock.patch.object(flows, "_run", side_effect=run),
        ):
            try:
                flows.review_fix(ctx, 12, box=sandbox.Box(name="c", job_id="review.pr12", slot=1))
            except CommandError:
                pass
        return marker

    def test_an_infrastructure_failure_gives_the_round_back(self):
        def run(*a, **k):
            raise CommandError(["docker"], 1, "boom")

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.run_fix(Path(tmp), run)["review_rounds"], 1)

    def test_a_round_that_ran_is_counted(self):
        def run(*a, **k):
            return flows.Outcome(ok=False, kind="test", detail="", commits=0, gate_ok=False, verdict=None, sha=None, job_dir=Path("/x"))

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(flows, "_fence", return_value=""):
            self.assertEqual(self.run_fix(Path(tmp), run)["review_rounds"], 2)


class Deadline(unittest.TestCase):
    def test_a_chained_step_needs_its_full_timeout_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            step = CONFIG.agent_timeout_sec * 3
            with mock.patch.object(flows.time, "monotonic", return_value=1000.0):
                self.assertTrue(_ctx(Path(tmp)).has_time_for_step())
                self.assertTrue(_ctx(Path(tmp), deadline=1000.0 + step).has_time_for_step())
                self.assertFalse(_ctx(Path(tmp), deadline=1000.0 + step - 1).has_time_for_step())

    def test_a_job_that_may_chain_gets_two_steps_of_time(self):
        step = CONFIG.agent_timeout_sec * 3
        self.assertEqual(jobs.runtime_max_sec("review", CONFIG), 2 * step)
        self.assertEqual(jobs.runtime_max_sec("pr-describe", CONFIG), 2 * step)
        self.assertEqual(jobs.runtime_max_sec("implement", CONFIG), step)


class MirrorSteps(unittest.TestCase):
    def test_a_step_gets_its_own_workspace_and_closes_nothing(self):
        config = dataclasses.replace(CONFIG, herdr_mirror=True)
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(mirror, "_herdr", return_value={"root_pane": {"pane_id": "p"}}) as herdr,
            mock.patch.object(mirror, "_close_finished") as close,
        ):
            mirror.show(config, "review.pr12", Path(tmp) / "x.log", frozenset(), step="review-fix")
        close.assert_not_called()
        self.assertIn("shop · review.pr12 → review-fix", herdr.call_args_list[0].args[0])

    def test_step_workspaces_live_and_close_with_their_job(self):
        listing = {
            "workspaces": [
                {"label": "shop · review.pr12 → review-fix", "workspace_id": "w1"},
                {"label": "shop · review.pr9 → review-fix", "workspace_id": "w2"},
                {"label": "news · review.pr9 → review-fix", "workspace_id": "w3"},
            ]
        }
        with mock.patch.object(mirror, "_herdr", return_value=listing), mock.patch.object(mirror, "run") as run:
            mirror._close_finished(CONFIG, frozenset({"review.pr12"}))
        self.assertEqual([c.args[0][-1] for c in run.call_args_list], ["w2"])


class CollectCi(unittest.TestCase):
    def test_logs_per_job_reports_per_run(self):
        class FakeGitHub:
            downloads: list[tuple[str, Path]] = []

            def check_links(self, pr):
                return {
                    "Backend Quality Checks": "https://github.com/o/r/actions/runs/11/job/21",
                    "Web App Quality Checks": "https://github.com/o/r/actions/runs/11/job/22",
                    "agent-review": "",
                }

            def failed_log(self, run_id, job_id):
                return f"job {job_id}\tstep\tboom\n"

            def download_test_reports(self, run_id, directory):
                self.downloads.append((run_id, directory))

        github = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            ci_dir = Path(tmp) / "ci"
            flows._collect_ci(github, 7, ["Backend Quality Checks", "Web App Quality Checks", "Unlinked"], ci_dir)  # type: ignore[arg-type]
            checks = json.loads((ci_dir / "checks.json").read_text())
            self.assertEqual((ci_dir / "logs" / "21.log").read_text(), "job 21\tstep\tboom\n")
        self.assertEqual(
            checks,
            [
                {"name": "Backend Quality Checks", "run_id": 11, "job_id": 21, "log": "logs/21.log"},
                {"name": "Web App Quality Checks", "run_id": 11, "job_id": 22, "log": "logs/22.log"},
                {"name": "Unlinked"},
            ],
        )
        self.assertEqual([run_id for run_id, _ in github.downloads], ["11"])


class LiveRow(unittest.TestCase):
    step = {"req": "REQ-X-001-S1", "step": "open", "expected": "a", "observed": "b"}

    def test_symbol_follows_ok(self):
        for ok, symbol in ((True, "✅"), (False, "❌"), (None, "⏭️")):
            with self.subTest(ok=ok):
                self.assertTrue(flows._live_row({**self.step, "ok": ok}).startswith(f"| {symbol} | `REQ-X-001-S1` |"))

    def test_missing_ok_is_a_failure(self):
        self.assertTrue(flows._live_row(self.step).startswith("| ❌ |"))


class LiveScreenshots(unittest.TestCase):
    verdict = {
        "verdict": "PASS",
        "summary": "hält",
        "steps": [{"req": "REQ-X-001-S1", "step": "open", "expected": "a", "observed": "b", "ok": True, "evidence": "REQ-X-001-S1-1.png"}],
        "ui_coverage": [
            {"file": "apps/web-app/src/shared/Button.tsx", "evidence": "REQ-X-001-S1-1.png", "reason": ""},
            {"file": "apps/web-app/src/app/Page.tsx", "evidence": None, "reason": ""},
        ],
    }

    def live(self, tmp: Path, verdict: dict, *, evidence_repo: str = "o/ev"):
        ctx = _ctx(tmp)
        ctx.config = dataclasses.replace(ctx.config, evidence_repo=evidence_repo)
        github = ctx.github
        github.pull_request.return_value = {"head": {"ref": "task/7-x", "sha": "abcdef1234567"}, "body": "## Zusammenfassung\n\nText"}
        github.read_marker.return_value = (1, {})
        github.comment.return_value = {"html_url": "https://github.com/o/r/pull/12#issuecomment-1"}
        github.put_file.side_effect = lambda repo, path, content, message: {
            "content": {"html_url": f"https://github.com/{repo}/blob/main/{path}"}
        }
        job_dir = tmp / "job"
        (job_dir / "evidence").mkdir(parents=True)
        (job_dir / "evidence" / "REQ-X-001-S1-1.png").write_bytes(evidence.PNG_MAGIC)
        outcome = flows.normalise({"ok": True, "verdict": verdict}, exit_code=0, log_path=tmp / "log", job_dir=job_dir)
        with mock.patch.object(flows, "_run", return_value=outcome), mock.patch.object(flows.workspace, "fetch"):
            flows._live(
                ctx, marker_number=12, pr_number=12, subject="PR #12", key="pr12", deliverables=[], plan="", labelled=[12], box=None
            )
        return github

    def test_screenshots_inline_in_comment_and_description(self):
        with tempfile.TemporaryDirectory() as tmp:
            github = self.live(Path(tmp), self.verdict)
        prefix = "pr-12/abcdef12-r1"
        github.put_file.assert_called_once_with("o/ev", f"{prefix}/REQ-X-001-S1-1.png", evidence.PNG_MAGIC, message=mock.ANY)
        url = f"https://github.com/o/ev/blob/main/{prefix}/REQ-X-001-S1-1.png?raw=true"
        body = github.comment.call_args.args[1]
        # A changed UI file without screenshot or reason makes the PASS a PASS+NOTES.
        self.assertIn("Live verification `PASS+NOTES`", body)
        self.assertIn(f"[REQ-X-001-S1-1.png]({url}) |", body)
        self.assertIn("UI: 1 of 2 files shown, 0 left out with a reason, ⚠️ 1 without a reason", body)
        self.assertIn(f"![REQ-X-001-S1-1.png]({url})", body)
        github.set_status.assert_called_once_with("abcdef1234567", context=mock.ANY, state="success", description="PASS+NOTES")
        new_body = github.set_pull_request_body.call_args.args[1]
        self.assertTrue(new_body.startswith("## Zusammenfassung\n\nText"))
        self.assertIn(f'<img src="{url}"', new_body)
        self.assertIn("(https://github.com/o/r/pull/12#issuecomment-1)", new_body)

    def test_without_evidence_repo_nothing_is_uploaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            github = self.live(Path(tmp), self.verdict, evidence_repo="")
        github.put_file.assert_not_called()
        self.assertIn("`REQ-X-001-S1-1.png`", github.comment.call_args.args[1])

    def test_no_verdict_leaves_the_description_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            github = self.live(Path(tmp), {})
        github.set_pull_request_body.assert_not_called()
        self.assertIn("NO VERDICT", github.comment.call_args.args[1])


class PrBody(unittest.TestCase):
    def test_lists_what_the_ticket_promises_in_its_contract(self):
        reqs = flows._pr_body(7, flows.contract.TicketContract(type="impl", reqs=("REQ-A-1-S1",), e2e_reqs=("REQ-A-2-S1",)), "r1")
        self.assertIn("- `REQ-A-1-S1`\n- `REQ-A-2-S1` (proven by the epic's journey)", reqs)
        criteria = flows._pr_body(7, flows.contract.TicketContract(type="fix", criteria=("X holds",)), "r1")
        self.assertIn("Acceptance criteria:\n- X holds", criteria)
        self.assertTrue(criteria.startswith("Closes #7"))


class ProposalNote(unittest.TestCase):
    def test_empty_without_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(flows._proposal_note(Path(tmp) / "evidence"), "")

    def test_points_at_file_and_folds_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "evidence"
            evidence.mkdir()
            (evidence / "map-proposals.md").write_text("REQ-…-S1\n", encoding="utf-8")
            note = flows._proposal_note(evidence)
            self.assertIn("map-proposals.md", note)
            self.assertIn("/maintain-verification-skill", note)
            self.assertIn("<details>", note)
            self.assertIn("REQ-…-S1", note)

    def test_truncates_large_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "evidence"
            evidence.mkdir()
            (evidence / "map-proposals.md").write_text("x" * 100_000, encoding="utf-8")
            note = flows._proposal_note(evidence)
            self.assertIn("(cut)", note)
            self.assertLess(len(note), 62_000)


class ReviewSubject(unittest.TestCase):
    class FakeGitHub:
        def __init__(self, issues, parent=None, subs=()):
            self.issues, self._parent, self.subs = issues, parent, list(subs)

        def issue(self, number):
            return self.issues[number]

        def parent(self, number):
            return self._parent

        def sub_issues(self, number):
            return self.subs

    @staticmethod
    def _ticket(ticket_type, reqs="", e2e=""):
        e2e_line = f"- e2e-reqs: {e2e}\n" if e2e else ""
        return {"title": "T", "body": f"## Agent\n\n- type: {ticket_type}\n- reqs: {reqs}\n{e2e_line}"}

    def test_impl_names_its_journey_proven_scenarios_apart(self):
        github = self.FakeGitHub({7: self._ticket("impl", "REQ-A-001-S1", e2e="REQ-A-002-S1")})
        ticket_type, reqs, _ = flows._review_subject(CONFIG, github, 7)
        self.assertEqual(ticket_type, "impl")
        self.assertEqual(reqs, "REQ-A-001-S1. Proven by the epic's journey, implement only: REQ-A-002-S1")

    def test_journey_gets_the_epics_journey_list(self):
        epic = {"title": "E", "body": "Text\n\n## Journeys\n\n### Journey [NEW]: Anmelden\n\n## Agent\n\n- epic: epic/x\n"}
        github = self.FakeGitHub({9: self._ticket("journey", "REQ-A-002-S1"), 1: epic}, parent={"number": 1})
        ticket_type, reqs, issue_text = flows._review_subject(CONFIG, github, 9)
        self.assertEqual((ticket_type, reqs), ("journey", "REQ-A-002-S1"))
        self.assertIn("### Journey [NEW]: Anmelden", issue_text)
        self.assertNotIn("epic: epic/x", issue_text)

    def test_epic_reqs_include_journey_proven_scenarios(self):
        subs = [self._ticket("impl", "REQ-A-001-S1", e2e="REQ-A-002-S1"), self._ticket("journey", "REQ-A-002-S1"), {"body": "kein Vertrag"}]
        github = self.FakeGitHub({}, subs=subs)
        self.assertEqual(list(dict.fromkeys(flows._deliverables_of_subs(CONFIG, github, 1))), ["REQ-A-001-S1", "REQ-A-002-S1"])

    def test_broken_contract_is_judged_as_impl(self):
        github = self.FakeGitHub({5: {"title": "T", "body": "ohne Abschnitt"}})
        self.assertEqual(flows._review_subject(CONFIG, github, 5)[:2], ("impl", "(see the issue)"))


if __name__ == "__main__":
    unittest.main()
