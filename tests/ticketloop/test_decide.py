from __future__ import annotations

import dataclasses
import unittest

from ticketloop.config import Config
from ticketloop.contract import TicketContract
from ticketloop.decide import decide as decide_in_pool
from ticketloop.decide import next_step
from ticketloop.model import BLOCKED, CHAINS, NEEDS_HUMAN, READY, RUNNING, Epic, Issue, PullRequest, Snapshot, Ticket
from ticketloop.project import JourneySpec, Models, ProjectSpec

# The project most rules are written against: tickets name REQ-IDs, epics end in a journey.
REQ_SPEC = ProjectSpec(
    apps=(),
    models=Models(implementer="m-impl", reviewer="m-review", resolver="m-resolve", fixer="m"),
    contract="req-ids",
    ticket_types=("impl", "fix", "journey"),
    journeys=JourneySpec(app="e2e", glob="apps/e2e/tests/journeys/*.spec.ts"),
)

CONFIG = Config(
    repo="o/r",
    repo_dir=None,  # type: ignore[arg-type]
    runs_dir=None,  # type: ignore[arg-type]
    logs_dir=None,  # type: ignore[arg-type]
    develop="develop",
    implementer_agent="implementer",
    reviewer_agent="reviewer",
    resolver_agent="resolver",
    fixer_model="m",
    claude_model="opus",
    gate_rounds=4,
    gate_timeout_sec=7200,
    test_timeout_factor=3,
    infra_retries=1,
    review_rounds=2,
    resolver_attempts=2,
    restarts=1,
    pr_fix_rounds=5,
    pr_fix_local_rounds=2,
    agent_timeout_sec=60,
    rate_limit_pause_sec=600,
    state_dir=None,  # type: ignore[arg-type]
    run_image="ticketloop-shop:test",
    image_build_args=(),
    run_runtime="sysbox-runc",
    run_network="ticketloop-runs",
    run_memory="5g",
    run_cpus="3",
    run_pids=4096,
    run_dns=("1.1.1.1",),
    run_env_file=None,  # type: ignore[arg-type]
    run_opencode_auth=None,  # type: ignore[arg-type]
    git_name="shop-bot",
    git_email="bot@example.org",
    herdr_mirror=False,
    project="shop",
    spec=REQ_SPEC,
)

# Three slots and no other project: the rules below are about one project (pool.py shares
# slots between projects, tests/ticketloop/test_pool.py).
SLOTS = 3


def decide(snapshot, config):
    return decide_in_pool(snapshot, config, free=SLOTS - len(snapshot.live_jobs))


def ticket(number: int, *labels: str, epic: int | None = 1, blockers: tuple[int, ...] = (), **kw) -> Ticket:
    return Ticket(
        issue=Issue(number=number, title=f"Ticket {number}", body="", labels=frozenset(labels)),
        contract=kw.pop("contract", TicketContract(type="impl", reqs=("REQ-A-001-S1",))),
        contract_error=kw.pop("contract_error", None),
        epic_number=epic,
        epic_branch="epic/x" if epic else None,
        open_blockers=blockers,
        has_open_pr=kw.pop("has_open_pr", False),
        marker=kw.pop("marker", {}),
    )


def pr(number: int, **kw) -> PullRequest:
    values = dict(
        number=number,
        head=f"task/{number}-x",
        base="epic/x",
        head_sha="abc",
        mergeable_state="clean",
        labels=frozenset(),
        auto_merge=True,
        review_state=None,
        issue_number=number,
        marker={},
    )
    values.update(kw)
    return PullRequest(**values)


def epic(**kw) -> Epic:
    values = dict(
        issue=Issue(number=1, title="Epic", body="", labels=frozenset()),
        branch="epic/x",
        branch_error=None,
        open_sub_issues=0,
        total_sub_issues=3,
        pr=None,
        checks={},
        marker={},
    )
    values.update(kw)
    return Epic(**values)


def snap(tickets=(), prs=(), epics=(), merged=(), jobs=(), now=1000.0) -> Snapshot:
    return Snapshot(
        tickets=tuple(tickets),
        pull_requests=tuple(prs),
        epics=tuple(epics),
        merged_open_issues=tuple(merged),
        live_jobs=frozenset(jobs),
        now=now,
    )


def kinds(actions) -> list[tuple[str, int]]:
    return [(action.kind, action.target) for action in actions]


class PullTickets(unittest.TestCase):
    def test_ready_ticket_without_blockers_is_pulled(self):
        self.assertEqual(kinds(decide(snap([ticket(10, READY)]), CONFIG)), [("implement", 10)])

    def test_open_blocking_edge_keeps_ticket_waiting(self):
        self.assertEqual(decide(snap([ticket(10, READY, blockers=(9,))]), CONFIG), [])

    def test_slots_cap_parallel_jobs(self):
        tickets = [ticket(n, READY) for n in (10, 11, 12, 13)]
        actions = decide(snap(tickets, jobs=["review.pr5"]), CONFIG)
        self.assertEqual(kinds(actions), [("implement", 10), ("implement", 11)])

    def test_in_flight_work_comes_before_new_tickets(self):
        actions = decide(snap([ticket(10, READY)], prs=[pr(20)], jobs=["x.a", "x.b"]), CONFIG)
        self.assertEqual(kinds(actions), [("review", 20)])

    def test_no_free_slot_starts_no_job(self):
        actions = decide_in_pool(snap([ticket(10, READY)], prs=[pr(20)]), CONFIG, free=0)
        self.assertEqual(actions, [])

    def test_ticket_with_open_pr_or_human_label_is_not_pulled(self):
        tickets = [ticket(10, READY, has_open_pr=True), ticket(11, READY, NEEDS_HUMAN), ticket(12, READY, BLOCKED)]
        self.assertEqual(decide(snap(tickets), CONFIG), [])

    def test_rate_limited_ticket_waits_until_its_pause_is_over(self):
        waiting = ticket(10, READY, marker={"retry_after": 2000})
        self.assertEqual(decide(snap([waiting], now=1500.0), CONFIG), [])
        self.assertEqual(kinds(decide(snap([waiting], now=2000.0), CONFIG)), [("implement", 10)])

    def test_collapse_ticket_without_epic_is_pulled(self):
        self.assertEqual(kinds(decide(snap([ticket(10, READY, epic=None)]), CONFIG)), [("implement", 10)])

    def test_contract_violation_is_rejected_not_pulled(self):
        broken = ticket(10, READY, contract=None, contract_error="Abschnitt '## Agent' fehlt")
        self.assertEqual(kinds(decide(snap([broken]), CONFIG)), [("reject-contract", 10)])


class CrashRecovery(unittest.TestCase):
    def test_running_label_without_live_job_is_recovered(self):
        self.assertEqual(kinds(decide(snap([ticket(10, RUNNING)]), CONFIG)), [("recover-crashed", 10)])

    def test_running_label_with_live_job_is_left_alone(self):
        self.assertEqual(decide(snap([ticket(10, RUNNING)], jobs=["implement.issue10"]), CONFIG), [])

    def test_merged_pr_closes_its_issue_without_a_slot(self):
        actions = decide(snap(merged=[7], jobs=["a.1", "b.2", "c.3"]), CONFIG)
        self.assertEqual(kinds(actions), [("close-merged", 7)])


class SubPullRequests(unittest.TestCase):
    def test_unjudged_pr_gets_reviewed(self):
        self.assertEqual(kinds(decide(snap(prs=[pr(20)]), CONFIG)), [("review", 20)])

    def test_pending_review_without_job_is_restarted(self):
        self.assertEqual(kinds(decide(snap(prs=[pr(20, review_state="pending")]), CONFIG)), [("review", 20)])

    def test_busy_pr_is_skipped(self):
        self.assertEqual(decide(snap(prs=[pr(20)], jobs=["review.pr20"]), CONFIG), [])

    def test_red_review_starts_fix_until_round_limit(self):
        self.assertEqual(kinds(decide(snap(prs=[pr(20, review_state="failure")]), CONFIG)), [("review-fix", 20)])
        exhausted = pr(20, review_state="failure", marker={"review_rounds": 2})
        self.assertEqual(kinds(decide(snap(prs=[exhausted]), CONFIG)), [("needs-human", 20)])

    def test_conflict_runs_resolver_then_discards_then_needs_human(self):
        dirty = dict(mergeable_state="dirty")
        self.assertEqual(kinds(decide(snap(prs=[pr(20, **dirty)]), CONFIG)), [("resolve", 20)])
        twice = pr(20, **dirty, marker={"resolver_attempts": 2})
        self.assertEqual(kinds(decide(snap(prs=[twice]), CONFIG)), [("discard", 20)])
        restarted = pr(20, **dirty, marker={"resolver_attempts": 2, "restarts": 1})
        self.assertEqual(kinds(decide(snap(prs=[restarted]), CONFIG)), [("needs-human", 20)])

    def test_green_epic_sub_pr_needs_nothing_auto_merge_is_armed(self):
        self.assertEqual(decide(snap(prs=[pr(20, review_state="success")]), CONFIG), [])

    def test_needs_human_pr_is_left_alone(self):
        self.assertEqual(decide(snap(prs=[pr(20, labels=frozenset({NEEDS_HUMAN}))]), CONFIG), [])


def standalone(**kw) -> PullRequest:
    values = dict(head="fix/20-x", base="develop", auto_merge=False)
    values.update(kw)
    return pr(20, **values)


class StandalonePullRequests(unittest.TestCase):
    """A ticket straight into develop: review → branch-review → CI with fix rounds → description → live verification → a human merges."""

    reviewed = {"review": "pass"}
    finished = {"review": "pass", "finished": True}

    def test_unjudged_pr_gets_reviewed_even_when_behind(self):
        self.assertEqual(kinds(decide(snap(prs=[standalone(behind_base=True)]), CONFIG)), [("review", 20)])

    def test_red_review_starts_fix_until_round_limit(self):
        self.assertEqual(kinds(decide(snap(prs=[standalone(review_state="failure")]), CONFIG)), [("review-fix", 20)])
        exhausted = standalone(review_state="failure", marker={"review_rounds": 2})
        self.assertEqual(kinds(decide(snap(prs=[exhausted]), CONFIG)), [("needs-human", 20)])

    def test_green_review_starts_branch_review_once(self):
        self.assertEqual(kinds(decide(snap(prs=[standalone(review_state="success")]), CONFIG)), [("pr-finish", 20)])
        died = standalone(marker={**self.reviewed, "finish_attempts": 2})
        self.assertEqual(kinds(decide(snap(prs=[died]), CONFIG)), [("needs-human", 20)])

    def test_the_verdict_survives_new_commits(self):
        # branch-review and CI fixes push new heads without an agent-review status.
        after_finish = standalone(review_state=None, marker=self.finished, checks={"Playwright E2E": "success"})
        self.assertEqual(kinds(decide(snap(prs=[after_finish]), CONFIG)), [("pr-describe", 20)])

    def test_green_pr_is_described_then_verified_live_then_handed_to_a_human(self):
        green = dict(checks={"Quality": "success"})
        for marker, expected in [
            ({}, "pr-describe"),
            ({"described": True}, "pr-live-verify"),
            ({"described": True, "live": {"abc": "pass"}}, "needs-human"),
            ({"described": True, "live": {"abc": "fail"}}, "needs-human"),
        ]:
            with self.subTest(marker=marker):
                done = standalone(marker={**self.finished, **marker}, **green)
                self.assertEqual(kinds(decide(snap(prs=[done]), CONFIG)), [(expected, 20)])

    def test_pending_checks_wait(self):
        waiting = standalone(marker=self.finished, checks={"Playwright E2E": "pending", "lint": "success"})
        self.assertEqual(decide(snap(prs=[waiting]), CONFIG), [])
        self.assertEqual(decide(snap(prs=[standalone(marker=self.finished, checks={})]), CONFIG), [])

    def test_red_checks_start_fix_rounds_until_the_limit(self):
        red = standalone(marker=self.finished, checks={"Backend Quality Checks": "failure", "Playwright E2E": "success"})
        actions = decide(snap(prs=[red]), CONFIG)
        self.assertEqual(kinds(actions), [("pr-fix", 20)])
        self.assertEqual(actions[0].extra, {"red": ["Backend Quality Checks"]})
        spent = dataclasses.replace(red, marker={**self.finished, "fix_rounds": [{"red": ["x"]}] * 5})
        self.assertEqual(kinds(decide(snap(prs=[spent]), CONFIG)), [("needs-human", 20)])

    def test_finished_pr_behind_develop_is_updated_first(self):
        behind = standalone(marker=self.finished, behind_base=True, checks={"Playwright E2E": "failure"})
        self.assertEqual(kinds(decide(snap(prs=[behind]), CONFIG)), [("update-branch", 20)])

    def test_pr_armed_before_the_fix_loop_is_only_kept_current(self):
        armed = standalone(auto_merge=True, review_state="success", behind_base=True)
        self.assertEqual(kinds(decide(snap(prs=[armed]), CONFIG)), [("update-branch", 20)])
        self.assertEqual(decide(snap(prs=[standalone(auto_merge=True)]), CONFIG), [])

    def test_busy_or_human_pr_is_left_alone(self):
        red = standalone(marker=self.finished, checks={"x": "failure"})
        self.assertEqual(decide(snap(prs=[red], jobs=["pr-fix.pr20"]), CONFIG), [])
        self.assertEqual(decide(snap(prs=[dataclasses.replace(red, labels=frozenset({NEEDS_HUMAN}))]), CONFIG), [])


class EpicEnd(unittest.TestCase):
    epic_pr = pr(30, head="epic/x", base="develop", head_sha="sha1")

    def test_epic_with_open_tickets_waits(self):
        self.assertEqual(decide(snap(epics=[epic(open_sub_issues=1)]), CONFIG), [])

    def test_finished_epic_without_pr_starts_finish(self):
        self.assertEqual(kinds(decide(snap(epics=[epic()]), CONFIG)), [("epic-finish", 1)])

    def test_pending_checks_wait(self):
        waiting = epic(pr=self.epic_pr, checks={"Playwright E2E": "pending", "lint": "success"})
        self.assertEqual(decide(snap(epics=[waiting]), CONFIG), [])

    def test_red_checks_start_fix_round(self):
        red = epic(pr=self.epic_pr, checks={"Playwright E2E": "failure"})
        actions = decide(snap(epics=[red]), CONFIG)
        self.assertEqual(kinds(actions), [("epic-fix", 1)])
        self.assertEqual(actions[0].extra, {"red": ["Playwright E2E"]})

    def test_no_progress_and_preexisting_are_left_to_the_fix_job(self):
        # Judged on failing test cases by the runner (runner/ci.py), not on check names here.
        red = epic(pr=self.epic_pr, checks={"e2e": "failure"}, marker={"fix_rounds": [{"red": ["e2e"]}, {"red": ["e2e"]}]})
        self.assertEqual(kinds(decide(snap(epics=[red]), CONFIG)), [("epic-fix", 1)])

    def test_round_limit_stops(self):
        rounds = [["a"], ["b"], {"red": ["c"]}, {"red": ["d"], "digest": "x"}, {"red": ["e"]}]
        red = epic(pr=self.epic_pr, checks={"f": "failure"}, marker={"fix_rounds": rounds})
        self.assertEqual(kinds(decide(snap(epics=[red]), CONFIG)), [("needs-human", 1)])

    def test_green_ci_starts_live_verification_then_merges(self):
        green = epic(pr=self.epic_pr, checks={"Playwright E2E": "success"})
        self.assertEqual(kinds(decide(snap(epics=[green]), CONFIG)), [("epic-describe", 1)])
        described = dataclasses.replace(green, marker={"described": True})
        self.assertEqual(kinds(decide(snap(epics=[described]), CONFIG)), [("live-verify", 1)])
        verified = dataclasses.replace(green, marker={"described": True, "live": {"sha1": "pass"}})
        self.assertEqual(kinds(decide(snap(epics=[verified]), CONFIG)), [("needs-human", 1)])

    def test_red_live_verification_goes_to_a_human_too(self):
        red = epic(pr=self.epic_pr, checks={"x": "success"}, marker={"described": True, "live": {"sha1": "fail"}})
        self.assertEqual(kinds(decide(snap(epics=[red]), CONFIG)), [("needs-human", 1)])

    def test_merged_epic_pr_closes_the_epic_even_with_the_human_label(self):
        merged = epic(issue=Issue(number=1, title="Epic", body="", labels=frozenset({NEEDS_HUMAN})), pr_merged=True)
        self.assertEqual(kinds(decide(snap(epics=[merged]), CONFIG)), [("close-epic", 1)])

    def test_epic_pr_behind_develop_is_synced_instead_of_merged(self):
        behind = dataclasses.replace(self.epic_pr, behind_base=True)
        verified = epic(pr=behind, checks={"Playwright E2E": "success"}, marker={"described": True, "live": {"sha1": "pass"}})
        self.assertEqual(kinds(decide(snap(epics=[verified]), CONFIG)), [("epic-sync", 1)])

    def test_epic_pr_behind_develop_is_synced_before_fixing_red_checks(self):
        behind = dataclasses.replace(self.epic_pr, behind_base=True)
        red = epic(pr=behind, checks={"Playwright E2E": "failure"})
        self.assertEqual(kinds(decide(snap(epics=[red]), CONFIG)), [("epic-sync", 1)])

    def test_live_verification_of_an_older_head_does_not_count(self):
        stale = epic(pr=self.epic_pr, checks={"x": "success"}, marker={"described": True, "live": {"old": "pass"}})
        self.assertEqual(kinds(decide(snap(epics=[stale]), CONFIG)), [("live-verify", 1)])

    def test_epic_finish_that_died_twice_is_not_restarted(self):
        self.assertEqual(kinds(decide(snap(epics=[epic(marker={"finish_attempts": 1})]), CONFIG)), [("epic-finish", 1)])
        died = epic(marker={"finish_attempts": 2})
        self.assertEqual(kinds(decide(snap(epics=[died]), CONFIG)), [("needs-human", 1)])

    def test_live_verification_that_died_twice_on_this_head_is_not_restarted(self):
        died = epic(
            pr=self.epic_pr, checks={"x": "success"}, marker={"described": True, "live": {"sha1": "running"}, "live_attempts": {"sha1": 2}}
        )
        self.assertEqual(kinds(decide(snap(epics=[died]), CONFIG)), [("needs-human", 1)])
        new_head = dataclasses.replace(died, pr=dataclasses.replace(self.epic_pr, head_sha="sha2"))
        self.assertEqual(kinds(decide(snap(epics=[new_head]), CONFIG)), [("live-verify", 1)])

    def test_epic_contract_violation_needs_human(self):
        broken = epic(branch=None, branch_error="epic fehlt")
        self.assertEqual(kinds(decide(snap(epics=[broken]), CONFIG)), [("needs-human", 1)])


class NextStep(unittest.TestCase):
    """A chained step runs only when decide() would start exactly it next, on the same fixtures."""

    finished = StandalonePullRequests.finished

    def chained(self, after, target):
        action = next_step(after, target, CONFIG, now=1000.0)
        return action.kind if action else None

    def test_agrees_with_decide_wherever_the_chained_step_is_next(self):
        cases = [
            ("review", pr(20, review_state="failure")),
            ("review", pr(20, review_state="failure", marker={"review_rounds": 2})),
            ("review", pr(20, review_state="success")),
            ("review", standalone(review_state="failure")),
            ("pr-describe", standalone(marker={**self.finished, "described": True}, checks={"Quality": "success"})),
            (
                "pr-describe",
                standalone(marker={**self.finished, "described": True, "live": {"abc": "pass"}}, checks={"Quality": "success"}),
            ),
            (
                "pr-describe",
                standalone(marker={**self.finished, "described": True, "live_attempts": {"abc": 2}}, checks={"Quality": "success"}),
            ),
        ]
        for after, target in cases:
            with self.subTest(after=after, marker=target.marker, review=target.review_state):
                decided = [kind for kind, _ in kinds(decide(snap(prs=[target]), CONFIG))]
                expected = CHAINS[after] if decided == [CHAINS[after]] else None
                self.assertEqual(self.chained(after, target), expected)

    def test_review_never_inherits_a_container(self):
        # ADR-0042, Nachtrag: the reviewer is the one step that must not run where the author was root.
        self.assertNotIn("review", CHAINS.values())

    def test_red_review_with_rounds_left_chains_the_fix(self):
        self.assertEqual(self.chained("review", pr(20, review_state="failure")), "review-fix")

    def test_no_fix_without_rounds_left_or_on_a_green_review(self):
        self.assertIsNone(self.chained("review", pr(20, review_state="failure", marker={"review_rounds": 2})))
        self.assertIsNone(self.chained("review", pr(20, review_state="success")))

    def test_description_chains_the_live_verification_of_its_head(self):
        described = standalone(marker={**self.finished, "described": True}, checks={"Quality": "success"})
        self.assertEqual(self.chained("pr-describe", described), "pr-live-verify")
        judged = dataclasses.replace(described, marker={**described.marker, "live": {"abc": "fail"}})
        self.assertIsNone(self.chained("pr-describe", judged))

    def test_epic_description_chains_the_live_verification(self):
        green = epic(pr=EpicEnd.epic_pr, checks={"e2e": "success"}, marker={"described": True})
        self.assertEqual(self.chained("epic-describe", green), "live-verify")
        self.assertIsNone(self.chained("epic-describe", dataclasses.replace(green, marker={})))

    def test_a_human_label_stops_the_chain(self):
        self.assertIsNone(self.chained("review", pr(20, review_state="failure", labels=frozenset({NEEDS_HUMAN}))))

    def test_kinds_outside_a_chain_never_continue(self):
        for after in ("implement", "review-fix", "pr-fix", "epic-fix", "pr-finish", "live-verify"):
            with self.subTest(after=after):
                self.assertIsNone(self.chained(after, pr(20, review_state="failure")))


class SubPrMerge(unittest.TestCase):
    def config(self, merge: str):
        return dataclasses.replace(CONFIG, spec=dataclasses.replace(REQ_SPEC, sub_pr_merge=merge))

    def test_auto_merge_leaves_a_green_sub_pr_to_github(self):
        green = pr(20, review_state="success", mergeable_state="clean")
        self.assertEqual(decide_in_pool(snap(prs=[green]), self.config("auto-merge"), free=3), [])

    def test_the_supervisor_merges_a_green_sub_pr_bound_to_its_head(self):
        green = pr(20, review_state="success", mergeable_state="unstable")
        actions = decide_in_pool(snap(prs=[green]), self.config("supervisor"), free=0)
        self.assertEqual([(a.kind, a.target) for a in actions], [("merge-sub-pr", 20)])
        self.assertEqual(actions[0].extra, {"sha": green.head_sha})

    def test_a_blocked_sub_pr_is_not_merged(self):
        blocked = pr(20, review_state="success", mergeable_state="blocked")
        self.assertEqual(decide_in_pool(snap(prs=[blocked]), self.config("supervisor"), free=3), [])


if __name__ == "__main__":
    unittest.main()
