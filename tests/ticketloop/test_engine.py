"""The tick's decision, tested against the drawings: every path of the PR workflow, the order of the tick, each rule."""

from __future__ import annotations

import dataclasses
import unittest
from collections.abc import Callable, Iterator
from typing import Any

from ticketloop import engine, rules, workflow
from ticketloop.model import CHAINS, NEEDS_HUMAN, READY, READY_FOR_MERGE, RUNNING, HotfixMerge, Issue
from ticketloop.workflow import NO, QUESTION, YES, Workflow

from .fixtures import AUTO_MERGE, CONFIG, SUPERVISOR, epic, flows_pr, kinds, pr, snap, ticket

PR_FLOW = "pull-request"


def paths(
    flow: Workflow, node: str | None = None, taken: tuple[tuple[str, bool], ...] = ()
) -> Iterator[tuple[tuple[tuple[str, bool], ...], str]]:
    """Every way through a drawing: the answers given, and the action, step or end it finishes in."""
    node = node or flow.entry
    if flow.nodes[node].kind != QUESTION:
        yield taken, node
        return
    for answer, label in ((True, YES), (False, NO)):
        target = flow.target(node, label)
        assert target is not None
        yield from paths(flow, target, (*taken, (node, answer)))


# What makes a question answer `yes` or `no` for a PR: the fields of a PR (and its marker) to set.
Witness = Callable[[dict[str, Any]], None]


def _set(**changes: Any) -> Witness:
    def apply(values: dict[str, Any]) -> None:
        marker = {**values.get("marker", {}), **changes.get("marker", {})}
        values.update({key: value for key, value in changes.items() if key != "marker"})
        values["marker"] = marker

    return apply


WITNESS: dict[str, tuple[Witness, Witness]] = {
    "conflict": (_set(mergeable_state="dirty"), _set(mergeable_state="clean")),
    "adoptConflict": (_set(adopted=True, marker={"adopted_pushed": False}), _set(adopted=False)),
    "resolverLeft": (_set(marker={"resolver_attempts": 0}), _set(marker={"resolver_attempts": 2})),
    "restartsLeft": (_set(marker={"restarts": 0}), _set(marker={"restarts": 1})),
    "behind": (_set(behind_base=True), _set(behind_base=False)),
    "adoptBehind": (_set(adopted=True, marker={"adopted_pushed": False}), _set(adopted=False)),
    "isPipelineRunning": (_set(checks={"ci": "pending"}), _set(checks={"ci": "success"})),
    "pipelineError": (_set(checks={"ci": "failure"}), _set(checks={"ci": "success"})),
    "pipelineFixable": (_set(checks={"ci": "failure"}), _set(checks={"ci": "cancelled"})),
    "pipelineFixesSpent": (_set(marker={"fix_attempts": {"ci": 2}}), _set(marker={"fix_attempts": {"ci": 1}})),
    "openComments": (_set(open_threads=2), _set(open_threads=0)),
    "commentRoundsLeft": (_set(marker={"comment_rounds": 1}), _set(marker={"comment_rounds": 4})),
    "noReview": (_set(review_state=None), _set(review_state="success")),
    "isSubPr": (_set(base="epic/x"), _set(base="develop")),
    "subMergeable": (_set(mergeable_state="clean"), _set(mergeable_state="blocked")),
    "undescribed": (_set(marker={"described": False}), _set(marker={"described": True})),
    "hasLiveReview": (_set(live_state="success"), _set(live_state=None)),
}


def pr_for(path: tuple[tuple[str, bool], ...]):
    values: dict[str, Any] = dict(
        number=7,
        head="task/7-x",
        base="develop",
        head_sha="abc",
        mergeable_state="clean",
        labels=frozenset(),
        auto_merge=False,
        review_state="success",
        issue_number=7,
        marker={},
        checks={"ci": "success"},
    )
    for node, answer in path:
        WITNESS[node][0 if answer else 1](values)
    from ticketloop.model import PullRequest

    return PullRequest(**values)


class PullRequestWorkflowTest(unittest.TestCase):
    """The PR workflow, path by path: a PR built to answer exactly like the path, run through the engine."""

    def test_every_question_of_the_drawing_has_a_witness(self) -> None:
        flow = engine.flows()[PR_FLOW]
        self.assertEqual({node.id for node in flow.questions()}, set(WITNESS))

    def test_every_path_of_the_drawing_is_taken_and_ends_where_it_is_drawn(self) -> None:
        flow = engine.flows()[PR_FLOW]
        found = list(paths(flow))
        self.assertGreaterEqual(len(found), 15)
        for path, end in found:
            with self.subTest(path=" ".join(f"{node}={'yes' if answer else 'no'}" for node, answer in path), end=end):
                item = pr_for(path)
                run = engine.run_tick(snap(prs=[item]), SUPERVISOR)
                asked = [line.split(":", 1)[1] for line in run.trace if line.startswith(f"{PR_FLOW}:")]
                self.assertEqual(asked, [f"{node}={'yes' if answer else 'no'}" for node, answer in path])
                node = flow.nodes[end]
                if node.kind == "end":
                    self.assertEqual(run.out, [])
                    continue
                trail = [path[-1][0]] if path else []
                expected = rules.ACTIONS[(PR_FLOW, end)](run.env, item, trail)
                self.assertEqual(run.out, [expected] if expected else [])

    def test_the_paths_reach_every_action_and_job_of_the_drawing(self) -> None:
        flow = engine.flows()[PR_FLOW]
        ends = {end for _, end in paths(flow)}
        self.assertEqual(ends, {node.id for node in flow.nodes.values()} - {node.id for node in flow.questions()})


class PullRequestRulesTest(unittest.TestCase):
    """What the drawing leaves to the functions."""

    def run_pr(self, item, config=SUPERVISOR):
        return engine.run_tick(snap(prs=[item]), config).out

    def test_a_pr_into_develop_without_checks_is_still_waiting_for_its_pipeline(self) -> None:
        self.assertEqual(self.run_pr(pr(7, into_develop=True, checks={}, review_state="success")), [])

    def test_a_sub_pr_without_checks_is_not_waiting_for_one(self) -> None:
        self.assertEqual(kinds(self.run_pr(pr(7, review_state=None, checks={}))), [("review", 7)])

    def test_a_failed_live_review_goes_to_a_human_not_the_pipeline_fixer(self) -> None:
        item = pr(7, into_develop=True, live_state="failure", review_state="success", marker={"described": True})
        [action] = self.run_pr(item)
        self.assertEqual(action.kind, "needs-human")
        self.assertIn("live verification", action.detail)
        self.assertIn("live-verification", action.detail)

    def test_a_cancelled_check_is_not_handed_to_the_fixer(self) -> None:
        item = pr(7, into_develop=True, checks={"ci": "cancelled"})
        [action] = self.run_pr(item)
        self.assertEqual(action.kind, "needs-human")
        self.assertIn("cancelled run", action.detail)

    def test_a_check_only_a_human_decides_goes_to_a_human_not_the_fixer(self) -> None:
        human = dataclasses.replace(
            SUPERVISOR, spec=dataclasses.replace(SUPERVISOR.spec, ci=dataclasses.replace(SUPERVISOR.spec.ci, human_checks="visual diff"))
        )
        [action] = self.run_pr(pr(7, into_develop=True, checks={"Visual Diff": "failure"}), human)
        self.assertEqual(action.kind, "needs-human")
        self.assertIn("`Visual Diff`", action.detail)
        [action] = self.run_pr(pr(7, into_develop=True, checks={"Visual Diff": "failure", "static": "failure"}), human)
        self.assertEqual(action.extra["red"], ["static"])

    def test_a_cancelled_check_does_not_stop_a_real_failure_from_being_fixed(self) -> None:
        item = pr(7, into_develop=True, checks={"ci": "failure", "e2e": "cancelled"})
        [action] = self.run_pr(item)
        self.assertEqual(action.extra["red"], ["ci"])

    def test_the_agent_review_is_never_a_pipeline_fix(self) -> None:
        item = pr(7, into_develop=True, checks={"agent-review": "failure"}, review_state="failure")
        self.assertEqual(kinds(self.run_pr(item)), [("fix-comments", 7)])

    def test_every_red_check_is_handed_to_the_fixer(self) -> None:
        item = pr(7, into_develop=True, checks={"static": "failure", "e2e": "timed_out", "unit": "success"})
        [action] = self.run_pr(item)
        self.assertEqual(action.extra["red"], ["e2e", "static"])

    def test_the_fix_attempts_are_counted_per_check(self) -> None:
        item = pr(7, into_develop=True, checks={"static": "failure", "e2e": "failure"}, marker={"fix_attempts": {"static": 2, "e2e": 0}})
        [action] = self.run_pr(item)
        self.assertEqual((action.kind, action.detail), ("needs-human", rules.HUMAN_REASONS["pipelineFixesSpent"]))

    def test_a_check_that_was_fixed_before_may_be_fixed_again_once_more(self) -> None:
        item = pr(7, into_develop=True, checks={"static": "failure"}, marker={"fix_attempts": {"static": 1}})
        self.assertEqual(kinds(self.run_pr(item)), [("pipeline-error-fix", 7)])

    def test_a_review_set_back_to_pending_runs_again_instead_of_waiting_for_itself(self) -> None:
        again = pr(7, review_state="pending", checks={"ci": "success", "agent-review": "pending"})
        self.assertEqual(kinds(self.run_pr(again)), [("review", 7)])
        running = pr(7, review_state="pending", checks={"ci": "pending", "agent-review": "pending"})
        self.assertEqual(self.run_pr(running), [])

    def test_a_red_review_without_threads_still_has_comments_to_fix(self) -> None:
        self.assertEqual(kinds(self.run_pr(pr(7, review_state="failure"))), [("fix-comments", 7)])

    def test_the_comment_rounds_are_limited(self) -> None:
        [action] = self.run_pr(pr(7, open_threads=1, marker={"comment_rounds": 4}))
        self.assertEqual((action.kind, action.detail), ("needs-human", rules.HUMAN_REASONS["commentRoundsLeft"]))

    def test_the_comment_rounds_follow_the_project(self) -> None:
        few = dataclasses.replace(SUPERVISOR, comment_rounds=1)
        self.assertEqual(self.run_pr(pr(7, open_threads=1, marker={"comment_rounds": 1}), few)[0].kind, "needs-human")

    def test_an_epic_pr_is_never_thrown_away(self) -> None:
        item = pr(7, epic=True, mergeable_state="dirty", marker={"resolver_attempts": 2, "restarts": 0}, epic_number=1)
        [action] = self.run_pr(item)
        self.assertEqual((action.kind, action.detail), ("needs-human", rules.HUMAN_REASONS["restartsLeft"]))

    def test_a_task_pr_is_discarded_after_the_resolver_failed(self) -> None:
        item = pr(7, into_develop=True, mergeable_state="dirty", marker={"resolver_attempts": 2, "restarts": 0})
        self.assertEqual(kinds(self.run_pr(item)), [("discard", 7)])

    def test_an_adopted_pr_before_the_loops_first_push_asks_the_bot_to_rebase(self) -> None:
        item = pr(7, into_develop=True, adopted=True, issue_number=None, mergeable_state="dirty")
        self.assertEqual(kinds(self.run_pr(item)), [("request-rebase", 7)])
        self.assertEqual(self.run_pr(dataclasses.replace(item, labels=frozenset({"rebase"}))), [])

    def test_an_adopted_pr_behind_the_base_asks_the_bot_to_rebase(self) -> None:
        item = pr(7, into_develop=True, adopted=True, issue_number=None, behind_base=True)
        self.assertEqual(kinds(self.run_pr(item)), [("request-rebase", 7)])

    def test_after_the_loops_first_push_an_adopted_pr_is_handled_like_any_other(self) -> None:
        item = pr(7, into_develop=True, adopted=True, issue_number=None, mergeable_state="dirty", marker={"adopted_pushed": True})
        self.assertEqual(kinds(self.run_pr(item)), [("resolve", 7)])

    def test_an_adopted_pr_is_never_discarded(self) -> None:
        item = pr(
            7,
            into_develop=True,
            adopted=True,
            issue_number=None,
            mergeable_state="dirty",
            marker={"adopted_pushed": True, "resolver_attempts": 2, "restarts": 0},
        )
        [action] = self.run_pr(item)
        self.assertEqual(action.kind, "needs-human")

    def test_the_supervisor_merges_a_green_sub_pr_only_by_that_strategy(self) -> None:
        item = pr(7, review_state="success")
        self.assertEqual(kinds(self.run_pr(item, SUPERVISOR)), [("merge-sub-pr", 7)])
        self.assertEqual(self.run_pr(item, AUTO_MERGE), [])

    def test_the_merge_names_the_head_the_verdict_belongs_to(self) -> None:
        [action] = self.run_pr(pr(7, review_state="success", head_sha="deadbeef"))
        self.assertEqual(action.extra, {"sha": "deadbeef"})

    def test_a_blocked_sub_pr_waits(self) -> None:
        self.assertEqual(self.run_pr(pr(7, review_state="success", mergeable_state="blocked")), [])

    def test_a_main_pr_is_described_once_then_live_reviewed_then_marked(self) -> None:
        base = dict(into_develop=True, review_state="success")
        self.assertEqual(kinds(self.run_pr(pr(7, **base))), [("pr-describe", 7)])
        described = {"described": True}
        self.assertEqual(kinds(self.run_pr(pr(7, marker=described, **base))), [("live-review", 7)])
        self.assertEqual(kinds(self.run_pr(pr(7, marker=described, live_state="success", **base))), [("mark-ready", 7)])

    def test_an_adopted_pr_skips_the_live_review_when_the_project_turns_it_off(self) -> None:
        item = pr(7, into_develop=True, review_state="success", adopted=True, issue_number=None, marker={"described": True})
        self.assertEqual(kinds(self.run_pr(item)), [("live-review", 7)])
        off = dataclasses.replace(SUPERVISOR, adopt_live_review=False)
        self.assertEqual(kinds(self.run_pr(item, off)), [("mark-ready", 7)])
        main = pr(7, into_develop=True, review_state="success", marker={"described": True})
        self.assertEqual(kinds(self.run_pr(main, off)), [("live-review", 7)])

    def test_a_ticket_with_a_skip_label_goes_ready_without_a_live_review(self) -> None:
        item = pr(7, into_develop=True, review_state="success", marker={"described": True})
        self.assertEqual(kinds(self.run_pr(item)), [("live-review", 7)])
        [action] = self.run_pr(dataclasses.replace(item, skip_live_review=True))
        self.assertEqual((action.kind, action.extra["live_not_applicable"]), ("mark-ready", True))
        [done] = self.run_pr(pr(7, into_develop=True, review_state="success", live_state="success", marker={"described": True}))
        self.assertFalse(done.extra["live_not_applicable"])

    def test_a_marked_pr_is_left_alone_until_its_head_changes(self) -> None:
        marked = pr(7, into_develop=True, review_state="success", live_state="success", labels=frozenset({READY_FOR_MERGE}))
        item = dataclasses.replace(marked, marker={"described": True, "ready_sha": "abc"})
        self.assertEqual(self.run_pr(item), [])

    def test_a_sub_pr_gets_no_description_and_no_live_review(self) -> None:
        self.assertEqual(self.run_pr(pr(7, review_state="success"), AUTO_MERGE), [])

    def test_a_branch_behind_develop_is_updated_before_anything_else(self) -> None:
        self.assertEqual(kinds(self.run_pr(pr(7, into_develop=True, behind_base=True, checks={"ci": "failure"}))), [("update-branch", 7)])

    def test_a_pr_that_needs_a_human_is_not_asked(self) -> None:
        self.assertEqual(self.run_pr(pr(7, mergeable_state="dirty", labels=frozenset({NEEDS_HUMAN}))), [])

    def test_a_pr_with_a_job_running_is_not_asked(self) -> None:
        run = engine.run_tick(snap(prs=[pr(7, mergeable_state="dirty")], jobs=["resolve.pr7"]), SUPERVISOR)
        self.assertEqual(run.out, [])

    def test_the_epic_pr_waits_while_the_epic_has_a_job(self) -> None:
        run = engine.run_tick(snap(prs=[pr(7, epic=True, mergeable_state="dirty", epic_number=1)], jobs=["epic-finish.epic1"]), SUPERVISOR)
        self.assertEqual(run.out, [])


class TickOrderTest(unittest.TestCase):
    def test_an_empty_project_has_nothing_to_do(self) -> None:
        self.assertEqual(engine.candidates(snap(), CONFIG), ([], [], []))

    def test_every_pr_is_asked_in_turn_and_the_one_that_waits_does_not_hide_the_next(self) -> None:
        waiting = pr(12, into_develop=True, checks={"ci": "pending"})
        conflicted = pr(15, into_develop=True, mergeable_state="dirty")
        actions, in_flight, new = engine.candidates(snap(prs=[waiting, conflicted]), CONFIG)
        self.assertEqual((kinds(actions), kinds(in_flight), kinds(new)), ([], [("resolve", 15)], []))

    def test_the_smallest_pr_number_is_asked_first(self) -> None:
        a, b = pr(20, mergeable_state="dirty"), pr(5, mergeable_state="dirty")
        _, in_flight, _ = engine.candidates(snap(prs=[a, b]), CONFIG)
        self.assertEqual(kinds(in_flight), [("resolve", 5), ("resolve", 20)])

    def test_an_action_ends_the_way_of_its_pr_but_not_the_tick(self) -> None:
        updating = pr(5, into_develop=True, behind_base=True)
        conflicted = pr(6, into_develop=True, mergeable_state="dirty")
        actions, in_flight, _ = engine.candidates(snap(prs=[updating, conflicted]), CONFIG)
        self.assertEqual((kinds(actions), kinds(in_flight)), ([("update-branch", 5)], [("resolve", 6)]))

    def test_jobs_on_prs_come_before_jobs_on_epics_and_those_before_new_tickets(self) -> None:
        finished = epic(open_sub_issues=0, total_sub_issues=2)
        snapshot = snap(tickets=[ticket(10, READY, epic=None)], prs=[pr(5, mergeable_state="dirty")], epics=[finished])
        _, in_flight, new = engine.candidates(snapshot, CONFIG)
        self.assertEqual(kinds(in_flight), [("resolve", 5), ("epic-finish", 1)])
        self.assertEqual(kinds(new), [("implement-issue", 10)])

    def test_subissues_come_before_main_issues_whatever_their_numbers(self) -> None:
        snapshot = snap(tickets=[ticket(5, READY, epic=None), ticket(9, READY, epic=3)])
        actions, in_flight, new = engine.candidates(snapshot, CONFIG)
        self.assertEqual(kinds(new), [("implement-issue", 5), ("implement-subissue", 9)])

    def test_a_decision_with_one_slot_ends_with_the_first_job(self) -> None:
        snapshot = snap(prs=[pr(5, mergeable_state="dirty"), pr(6, mergeable_state="dirty")], tickets=[ticket(10, READY, epic=None)])
        self.assertEqual(kinds(engine.decide(snapshot, CONFIG, free=1)), [("resolve", 5)])
        self.assertEqual(kinds(engine.decide(snapshot, CONFIG, free=3)), [("resolve", 5), ("resolve", 6), ("implement-issue", 10)])

    def test_actions_without_a_slot_run_when_no_slot_is_free(self) -> None:
        snapshot = snap(prs=[pr(5, into_develop=True, behind_base=True)], tickets=[ticket(10, READY, epic=None)])
        self.assertEqual(kinds(engine.decide(snapshot, CONFIG, free=0)), [("update-branch", 5)])

    def test_a_priority_ticket_takes_the_next_free_slot_before_an_open_pr(self) -> None:
        config = dataclasses.replace(CONFIG, priority_labels=frozenset({"security"}))
        snapshot = snap(prs=[pr(5, into_develop=True, mergeable_state="dirty")], tickets=[ticket(10, READY, "security", epic=None)])
        self.assertEqual(kinds(engine.decide(snapshot, config, free=1)), [("implement-issue", 10)])
        self.assertEqual(kinds(engine.decide(snapshot, CONFIG, free=1)), [("resolve", 5)])

    def test_priority_work_still_waits_for_a_free_slot(self) -> None:
        config = dataclasses.replace(CONFIG, priority_labels=frozenset({"security"}))
        snapshot = snap(tickets=[ticket(10, READY, "security", epic=None)])
        self.assertEqual(kinds(engine.decide(snapshot, config, free=0)), [])

    def test_a_priority_pr_comes_before_the_other_prs(self) -> None:
        urgent = pr(5, into_develop=True, mergeable_state="dirty", priority=True)
        normal = pr(6, into_develop=True, mergeable_state="dirty")
        _, jobs, _ = engine.candidates(snap(prs=[normal, urgent]), CONFIG)
        self.assertEqual(kinds(jobs), [("resolve", 5), ("resolve", 6)])

    def test_the_tick_asks_priority_work_before_everything_else(self) -> None:
        config = dataclasses.replace(CONFIG, priority_labels=frozenset({"security"}))
        snapshot = snap(prs=[pr(5, into_develop=True, mergeable_state="dirty")], tickets=[ticket(10, READY, "security", epic=None)])
        run = engine.run_tick(snapshot, config)
        asked = [line.split(":", 1)[1] for line in run.trace if line.startswith("tick:")]
        self.assertLess(asked.index("priorityPR=0"), asked.index("openPR=1"))
        self.assertIn("priorityMainIssue=1", asked)
        self.assertEqual(kinds(engine.decide(snapshot, config, free=1)), [("implement-issue", 10)])

    def test_a_priority_subissue_comes_before_a_priority_main_issue(self) -> None:
        config = dataclasses.replace(CONFIG, priority_labels=frozenset({"security"}))
        snapshot = snap(tickets=[ticket(5, READY, "security", epic=None), ticket(9, READY, "security", epic=3)])
        self.assertEqual(kinds(engine.decide(snapshot, config, free=1)), [("implement-subissue", 9)])

    def test_the_workflow_chart_comes_first_when_it_changed(self) -> None:
        run = engine.run_tick(snap(flows_outdated=True), CONFIG)
        self.assertEqual(kinds(run.out), [("update-workflow-chart", 0)])
        self.assertEqual(run.trace[0], "tick:workflowChanges=yes")


class EpicAndIssueRulesTest(unittest.TestCase):
    def jobs(self, **kw):
        return kinds(engine.decide(snap(**kw), CONFIG, free=9))

    def test_an_epic_whose_subissues_are_all_done_is_finished(self) -> None:
        self.assertEqual(self.jobs(epics=[epic()]), [("epic-finish", 1)])

    def test_an_epic_with_open_subissues_is_not(self) -> None:
        self.assertEqual(self.jobs(epics=[epic(open_sub_issues=1)]), [])

    def test_an_epic_without_subissues_is_not(self) -> None:
        self.assertEqual(self.jobs(epics=[epic(total_sub_issues=0)]), [])

    def test_an_epic_with_a_pr_is_not_finished_again(self) -> None:
        self.assertEqual(self.jobs(epics=[epic(pr=pr(9, epic=True, epic_number=1))]), [])

    def test_an_epic_that_needs_a_human_or_is_blocked_is_not_finished(self) -> None:
        parked = epic(issue=Issue(1, "Epic", "", frozenset({NEEDS_HUMAN})))
        self.assertEqual(self.jobs(epics=[parked]), [])
        self.assertEqual(self.jobs(epics=[epic(open_blockers=(4,))]), [])

    def test_each_epic_is_judged_for_itself(self) -> None:
        running = epic(open_sub_issues=2, issue=Issue(1, "A", "", frozenset()))
        done = epic(issue=Issue(2, "B", "", frozenset()))
        self.assertEqual(self.jobs(epics=[running, done]), [("epic-finish", 2)])

    def test_a_sentry_ticket_is_triaged_when_the_project_has_sentry(self) -> None:
        from ticketloop import project, sentry

        waiting = [
            ticket(20, sentry.LABEL, sentry.TRIAGE, epic=None, contract=None, contract_error="no type"),
            ticket(21, sentry.TRIAGE, NEEDS_HUMAN, epic=None),
            ticket(22, sentry.TRIAGE, epic=None, marker={"retry_after": 5000}),
        ]
        spec = project.SentrySpec(org="o", projects=("web",))
        with_sentry = dataclasses.replace(CONFIG, sentry_token="t", spec=dataclasses.replace(CONFIG.spec, sentry=spec))
        self.assertEqual(kinds(engine.decide(snap(tickets=waiting, now=1000.0), with_sentry, free=9)), [("sentry-triage", 20)])
        self.assertEqual(kinds(engine.decide(snap(tickets=waiting, now=1000.0), CONFIG, free=9)), [])
        no_token = dataclasses.replace(with_sentry, sentry_token="")
        self.assertEqual(kinds(engine.decide(snap(tickets=waiting, now=1000.0), no_token, free=9)), [])

    def test_a_ready_ticket_is_implemented(self) -> None:
        self.assertEqual(self.jobs(tickets=[ticket(10, READY, epic=None)]), [("implement-issue", 10)])
        self.assertEqual(self.jobs(tickets=[ticket(10, READY)]), [("implement-subissue", 10)])

    def test_a_ticket_is_held_back_by_what_the_drawing_lists(self) -> None:
        held = [
            ticket(10, READY, blockers=(9,)),
            ticket(11, READY, has_open_pr=True),
            ticket(12, READY, RUNNING),
            ticket(13, READY, NEEDS_HUMAN),
            ticket(14, READY, contract=None, contract_error="no type"),
            ticket(15, READY, epic_needs_human=True),
            ticket(16, READY, marker={"retry_after": 5000}),
            ticket(17),
        ]
        self.assertEqual([action for action in self.jobs(tickets=held) if action[0].startswith("implement")], [])

    def test_a_ticket_after_its_rate_limit_pause_is_pulled_again(self) -> None:
        self.assertEqual(self.jobs(tickets=[ticket(10, READY, marker={"retry_after": 900})], now=1000.0), [("implement-subissue", 10)])

    def test_a_subissue_of_an_epic_without_a_branch_name_is_not_started(self) -> None:
        orphan = dataclasses.replace(ticket(10, READY), epic_branch=None)
        self.assertEqual(self.jobs(tickets=[orphan]), [])

    def test_a_ticket_with_a_job_running_is_not_started_again(self) -> None:
        self.assertEqual(self.jobs(tickets=[ticket(10, READY)], jobs=["implement-subissue.issue10"]), [])


class CleanupTest(unittest.TestCase):
    def actions(self, **kw):
        return kinds(engine.candidates(snap(**kw), CONFIG)[0])

    def test_a_run_without_a_process_is_recovered(self) -> None:
        self.assertEqual(self.actions(tickets=[ticket(10, RUNNING)]), [("recover-crashed", 10)])
        self.assertEqual(self.actions(tickets=[ticket(10, RUNNING)], jobs=["implement-subissue.issue10"]), [])

    def test_a_ready_ticket_with_a_broken_contract_is_rejected_with_the_reason(self) -> None:
        broken = ticket(10, READY, contract=None, contract_error="the type is missing")
        [action] = engine.candidates(snap(tickets=[broken]), CONFIG)[0]
        self.assertEqual((action.kind, action.target, action.detail), ("reject-contract", 10, "the type is missing"))

    def test_an_epic_without_a_branch_name_needs_a_human_once(self) -> None:
        nameless = epic(branch=None, branch_error="epic must have the form epic/<slug>")
        [action] = engine.candidates(snap(epics=[nameless]), CONFIG)[0]
        self.assertEqual((action.kind, action.target), ("needs-human", 1))
        parked = epic(branch=None, branch_error="x", issue=Issue(1, "Epic", "", frozenset({NEEDS_HUMAN})))
        self.assertEqual(self.actions(epics=[parked]), [])

    def test_a_merged_task_pr_closes_its_issue(self) -> None:
        self.assertEqual(self.actions(merged=[7]), [("close-issue", 7)])

    def test_a_merged_epic_pr_closes_the_epic(self) -> None:
        self.assertEqual(self.actions(epics=[epic(pr_merged=True)]), [("close-issue", 1)])

    def test_every_matching_item_is_handled_not_only_the_first(self) -> None:
        self.assertEqual(self.actions(merged=[7, 8]), [("close-issue", 7), ("close-issue", 8)])

    def test_the_cleanup_runs_before_the_prs_are_asked(self) -> None:
        run = engine.run_tick(snap(merged=[7], prs=[pr(5, mergeable_state="dirty")]), CONFIG)
        self.assertEqual(kinds(run.out), [("close-issue", 7), ("resolve", 5)])

    def test_a_merged_hotfix_gets_its_back_merge_and_then_closes(self) -> None:
        [action] = engine.candidates(snap(hotfixes=[HotfixMerge(issue=7, base="main", pull_request=20)]), CONFIG)[0]
        self.assertEqual((action.kind, action.target, action.extra), ("back-merge", 7, {"base": "main", "pr": 20}))

    def test_a_hotfix_with_a_job_running_is_left_alone(self) -> None:
        self.assertEqual(
            self.actions(hotfixes=[HotfixMerge(issue=7, base="main", pull_request=20)], jobs=["implement-issue.issue7"]),
            [],
        )

    def test_the_ready_label_is_taken_off_when_the_head_changed(self) -> None:
        marked = pr(7, into_develop=True, labels=frozenset({READY_FOR_MERGE}), marker={"ready_sha": "old"}, head_sha="new")
        self.assertEqual(self.actions(prs=[marked]), [("unmark-ready", 7)])
        current = pr(7, into_develop=True, labels=frozenset({READY_FOR_MERGE}), marker={"ready_sha": "new"}, head_sha="new")
        self.assertEqual(self.actions(prs=[current]), [])

    def test_an_old_adopted_pr_is_closed_for_the_bot_to_recreate_it(self) -> None:
        item = pr(50, into_develop=True, adopted=True, created_at=1000.0)
        self.assertEqual(self.actions(prs=[item], now=1000.0 + 8 * 86400), [("close-adopted-stale", 50)])
        self.assertEqual(self.actions(prs=[item], now=1000.0 + 6 * 86400), [])

    def test_an_adopted_pr_at_ready_for_merge_is_left_to_the_human(self) -> None:
        item = pr(50, into_develop=True, adopted=True, created_at=1000.0, labels=frozenset({READY_FOR_MERGE}), marker={"ready_sha": "abc"})
        self.assertEqual(self.actions(prs=[item], now=1000.0 + 8 * 86400), [])

    def test_a_flows_pr_with_foreign_files_needs_a_human(self) -> None:
        self.assertEqual(self.actions(flows=[flows_pr(files=("src/app.py",))]), [("needs-human", 50)])

    def test_a_flows_pr_with_only_the_pictures_gets_its_status(self) -> None:
        [action] = engine.candidates(snap(flows=[flows_pr()]), CONFIG)[0]
        self.assertEqual((action.kind, action.target, action.extra), ("mark-flows-pr", 50, {"sha": "f00"}))
        self.assertEqual(self.actions(flows=[flows_pr(live_state="success")]), [])

    def test_a_flows_pr_that_needs_a_human_is_left_alone(self) -> None:
        self.assertEqual(self.actions(flows=[flows_pr(labels=frozenset({NEEDS_HUMAN}), files=("x",))]), [])


class ChainTest(unittest.TestCase):
    def test_the_chains_are_the_ones_the_jobs_run_in_one_container(self) -> None:
        self.assertEqual(CHAINS, {"review": "fix-comments", "pr-describe": "live-review"})

    def test_a_review_chains_into_the_fix_when_the_next_tick_would_start_it(self) -> None:
        reviewed = pr(7, review_state="failure", open_threads=2)
        action = engine.next_step("review", reviewed, SUPERVISOR, now=1000.0)
        self.assertEqual(kinds([action] if action else []), [("fix-comments", 7)])

    def test_it_does_not_chain_when_the_comment_rounds_are_spent(self) -> None:
        reviewed = pr(7, review_state="failure", open_threads=2, marker={"comment_rounds": 4})
        self.assertIsNone(engine.next_step("review", reviewed, SUPERVISOR, now=1000.0))

    def test_a_green_review_chains_into_nothing(self) -> None:
        self.assertIsNone(engine.next_step("review", pr(7, review_state="success"), AUTO_MERGE, now=1000.0))

    def test_the_description_chains_into_the_live_review(self) -> None:
        described = pr(7, into_develop=True, review_state="success", marker={"described": True})
        action = engine.next_step("pr-describe", described, SUPERVISOR, now=1000.0)
        self.assertEqual(kinds([action] if action else []), [("live-review", 7)])

    def test_a_job_without_a_chain_never_chains(self) -> None:
        self.assertIsNone(engine.next_step("resolve", pr(7), SUPERVISOR, now=1000.0))


class BindingTest(unittest.TestCase):
    def test_every_node_has_its_function_and_every_function_its_node(self) -> None:
        self.assertEqual(engine.binding_problems(), [])

    def test_the_workflows_are_those_of_the_core(self) -> None:
        self.assertEqual(set(engine.flows()), set(workflow.WORKFLOWS))

    def test_a_function_without_a_node_is_reported(self) -> None:
        rules.QUESTIONS[("tick", "ghost")] = rules.Question(lambda env: True, each=False)
        try:
            self.assertIn("rules.py binds tick:ghost, which the drawing does not have", engine.binding_problems())
        finally:
            del rules.QUESTIONS[("tick", "ghost")]

    def test_a_node_without_a_function_is_reported(self) -> None:
        saved = rules.QUESTIONS.pop(("tick", "openPR"))
        try:
            self.assertIn("tick: question openPR has no function in rules.py", engine.binding_problems())
        finally:
            rules.QUESTIONS[("tick", "openPR")] = saved


if __name__ == "__main__":
    unittest.main()
