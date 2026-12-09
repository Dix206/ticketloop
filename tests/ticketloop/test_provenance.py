from __future__ import annotations

import unittest

from ticketloop import provenance

AGENTS = [
    {"role": "implementer", "model": "m-flash", "tokens": {"input": 100_000, "output": 5_000, "cache_read": 900_000}},
    {"role": "fixer", "model": "m-flash", "tokens": {"input": 40_000, "output": 2_000}},
    {"role": "fixer", "model": "m-flash", "tokens": {"input": 10_000, "output": "x"}},
]


def item(job: str = "implement-issue", run: str = "r1", **kw) -> dict:
    return provenance.entry(
        kind=job,
        run_id=run,
        started=1000,
        ended=1000 + kw.pop("sec", 3891),
        result=kw.pop("result", "✅"),
        agents=kw.pop("agents", AGENTS),
        trace_id=kw.pop("trace", "ab" * 16),
    )


class FakeGitHub:
    def __init__(self) -> None:
        self.markers: dict[int, dict] = {482: {}}
        self.bodies = {77: "Closes #482\n\nWhat changed.\n", 78: "Closes #4821\n\nOther."}
        self.subs: dict[int, list[dict]] = {}

    def read_marker(self, number):
        return None, self.markers.get(number, {})

    def update_marker(self, number, **fields):
        self.markers[number] = {**self.markers.get(number, {}), **fields}

    def open_pull_requests(self):
        return [{"number": n, "body": b} for n, b in self.bodies.items()]

    def pull_request(self, number):
        return {"number": number, "body": self.bodies[number], "head": {"ref": "task/482-export"}}

    def set_pull_request_body(self, number, body):
        self.bodies[number] = body

    def sub_issues(self, number):
        return self.subs.get(number, [])


class Entry(unittest.TestCase):
    def test_agent_calls_add_up_per_role_and_model_ignoring_what_is_not_a_count(self):
        entry = item()
        self.assertEqual(
            entry["agents"],
            [{"role": "implementer", "model": "m-flash", "tokens": 1_005_000}, {"role": "fixer", "model": "m-flash", "tokens": 52_000}],
        )
        self.assertEqual((entry["run"], entry["sec"], entry["trace"]), ("r1", 3891, "ab" * 16))


class Render(unittest.TestCase):
    def test_a_row_per_job_with_agents_tokens_time_and_a_link_to_the_trace(self):
        block = provenance.render([item()], grafana_url="http://100.64.0.10:3000/")
        self.assertTrue(block.startswith(provenance.START) and block.endswith(provenance.END))
        self.assertIn("| Implementation | `r1` | implementer, fixer (m-flash) | 1.1 M | 1:04:51 | ✅ |", block)
        self.assertIn("[trace](http://100.64.0.10:3000/d/ticketloop-job?var-trace_id=" + "ab" * 16, block)

    def test_without_grafana_the_trace_id_is_named(self):
        self.assertIn("`abababababab`", provenance.render([item()]))

    def test_what_a_run_reported_cannot_break_the_table(self):
        block = provenance.render([item(agents=[{"role": "fixer", "model": "m|`x`\nnew", "tokens": {}}])])
        self.assertIn("fixer (m\\|'x' new)", block)

    def test_the_block_replaces_itself_and_leaves_the_rest_alone(self):
        first = provenance.with_block("Closes #482\n\nHuman text.", provenance.render([item()]))
        second = provenance.with_block(first, provenance.render([item(), item("review", "r2")]))
        self.assertEqual(second.count(provenance.START), 1)
        self.assertIn("Human text.", second)
        self.assertIn("`r2`", second)

    def test_an_epic_lists_its_sub_tickets(self):
        block = provenance.render([], subs=[{"number": 482, "title": "Export", "entries": [item(), item("review", "r2", sec=60)]}])
        self.assertIn("| #482 | Export | 2 | 2.1 M | 1:05:51 |", block)
        self.assertIn("(nothing ran yet)", block)


class Record(unittest.TestCase):
    def test_the_entry_goes_to_the_ticket_and_the_block_into_the_pr_that_closes_it(self):
        github = FakeGitHub()
        provenance.record(github, kind="implement-issue", target=482, item=item())  # type: ignore[arg-type]
        self.assertEqual(len(github.markers[482]["provenance"]), 1)
        self.assertIn(provenance.START, github.bodies[77])
        self.assertTrue(github.bodies[77].startswith("Closes #482\n\nWhat changed."))
        self.assertNotIn(provenance.START, github.bodies[78])

    def test_a_pr_job_writes_into_its_own_pr_and_the_tickets_marker(self):
        github = FakeGitHub()
        provenance.record(github, kind="review", target=77, item=item("review", "r2"))  # type: ignore[arg-type]
        self.assertEqual(github.markers[482]["provenance"][0]["job"], "review")
        self.assertIn("`r2`", github.bodies[77])

    def test_writing_never_fails_the_job(self):
        class Broken(FakeGitHub):
            def read_marker(self, number):
                raise RuntimeError("GitHub down")

        provenance.record(Broken(), kind="implement-issue", target=482, item=item())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()


class Describe(unittest.TestCase):
    def describe(self, old_body: str) -> str:
        import dataclasses
        import tempfile
        from pathlib import Path
        from unittest import mock

        from tests.ticketloop.fixtures import CONFIG
        from ticketloop import flows

        github = FakeGitHub()
        github.bodies[77] = old_body
        github.pull_request = lambda number: {
            "number": number,
            "body": github.bodies[number],
            "head": {"ref": "fix/482-x", "sha": "f" * 40},
        }  # type: ignore[method-assign]
        github.pr_checks = lambda number: {}  # type: ignore[attr-defined]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pr-body.md").write_text("## Summary\n\nNew text.\n")
            outcome = flows.Outcome(ok=True, kind="ok", detail="", commits=0, gate_ok=True, verdict={}, sha=None, job_dir=Path(tmp))
            config = dataclasses.replace(CONFIG, runs_dir=Path(tmp), logs_dir=Path(tmp))
            ctx = flows.Context(config=config, github=github, run_id="r9")  # type: ignore[arg-type]
            with mock.patch.object(flows, "run_step", return_value=outcome), mock.patch.object(flows.workspace, "fetch"):
                flows._describe(ctx, None, marker_number=77, pr_number=77, subject="ticket #482", key="pr77", deliverables=[], owner=482)  # type: ignore[arg-type]
        return github.bodies[77]

    def test_a_fixs_evidence_survives_the_new_description(self):
        body = self.describe("Closes #482\n\nType: `fix`\n\nEvidence: `test`, reproduced by a test.\n\nOld text.")
        self.assertTrue(body.startswith("Closes #482\n\nEvidence: `test`, reproduced by a test.\n\n## Summary"))

    def test_a_new_description_keeps_the_issue_line_and_carries_the_block_over(self):
        import dataclasses
        import tempfile
        from pathlib import Path
        from unittest import mock

        from tests.ticketloop.fixtures import CONFIG
        from ticketloop import flows

        github = FakeGitHub()
        github.markers[482] = {"provenance": [item()]}
        github.bodies[77] = provenance.with_block("Closes #482\n\nOld text.", provenance.render([]))
        github.pull_request = lambda number: {
            "number": number,
            "body": github.bodies[number],
            "head": {"ref": "task/482-x", "sha": "f" * 40},
        }  # type: ignore[method-assign]
        github.pr_checks = lambda number: {}  # type: ignore[attr-defined]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pr-body.md").write_text("## Summary\n\nNew text.\n")
            outcome = flows.Outcome(ok=True, kind="ok", detail="", commits=0, gate_ok=True, verdict={}, sha=None, job_dir=Path(tmp))
            config = dataclasses.replace(CONFIG, runs_dir=Path(tmp), logs_dir=Path(tmp), grafana_url="http://g:3000")
            ctx = flows.Context(config=config, github=github, run_id="r9")  # type: ignore[arg-type]
            with mock.patch.object(flows, "run_step", return_value=outcome), mock.patch.object(flows.workspace, "fetch"):
                flows._describe(ctx, None, marker_number=77, pr_number=77, subject="ticket #482", key="pr77", deliverables=[], owner=482)  # type: ignore[arg-type]
        body = github.bodies[77]
        self.assertTrue(body.startswith("Closes #482\n\n## Summary\n\nNew text."))
        self.assertNotIn("Old text.", body)
        self.assertEqual(body.count(provenance.START), 1)
        self.assertIn("[trace](http://g:3000/d/ticketloop-job", body)


class EpicPr(unittest.TestCase):
    """The epic's own PR belongs to the epic: its jobs' entries and its block are the epic's."""

    def github(self) -> FakeGitHub:
        github = FakeGitHub()
        github.markers[900] = {"epic": 5}
        github.bodies[900] = "Epic #5\n\nAll tasks."
        github.pull_request = lambda number: {  # type: ignore[method-assign]
            "number": number,
            "body": github.bodies[number],
            "head": {"ref": "epic/x" if number == 900 else "task/482-export"},
        }
        github.subs[5] = [{"number": 482, "title": "Export"}]
        return github

    def test_a_job_on_the_epic_pr_is_recorded_on_the_epic_with_the_sub_ticket_table(self):
        github = self.github()
        provenance.record(github, kind="pipeline-error-fix", target=900, item=item("pipeline-error-fix"))  # type: ignore[arg-type]
        self.assertEqual(github.markers[5]["provenance"][0]["job"], "pipeline-error-fix")
        self.assertNotIn("provenance", github.markers[900])
        self.assertIn("| #482 | Export |", github.bodies[900])

    def test_the_epic_end_writes_into_the_pr_that_names_the_epic(self):
        github = self.github()
        provenance.record(github, kind="epic-finish", target=5, item=item("epic-finish"))  # type: ignore[arg-type]
        self.assertEqual(len(github.markers[5]["provenance"]), 1)
        self.assertIn(provenance.START, github.bodies[900])

    def test_every_job_the_tick_starts_has_a_label(self):
        from ticketloop.model import JOB_KINDS

        self.assertEqual(set(provenance.LABELS), set(JOB_KINDS))
