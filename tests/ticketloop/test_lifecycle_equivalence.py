"""The declarative lifecycles decide exactly what the step-1 decide decided.

Thousands of random snapshots, each decided by both: the frozen reference (legacy_decide.py)
and the declarations (decide.py over lifecycles.py). One intended difference: a standalone PR
with auto-merge armed before the fix loop existed was only kept current; that case is gone
(docs/design.md §5), so the generator never arms auto-merge on a standalone PR.
"""

from __future__ import annotations

import dataclasses
import random
import unittest

from tests.ticketloop import legacy_decide
from tests.ticketloop.test_decide import CONFIG, REQ_SPEC
from ticketloop import decide
from ticketloop.contract import TicketContract
from ticketloop.model import BLOCKED, CHAINS, NEEDS_HUMAN, READY, RUNNING, Epic, Issue, PullRequest, Snapshot, Ticket

SHA = "abc"
CHECK_SETS = [
    {},
    {"a": "pending"},
    {"a": "success"},
    {"a": "success", "b": "failure"},
    {"a": "cancelled"},
    {"a": "success", "b": "pending"},
]


def labels(rng: random.Random) -> frozenset[str]:
    return frozenset(label for label in (READY, RUNNING, BLOCKED, NEEDS_HUMAN) if rng.random() < 0.3)


def marker(rng: random.Random) -> dict:
    values: dict = {}
    for key, choices in {
        "resolver_attempts": [0, 1, 2, 3],
        "restarts": [0, 1, 2],
        "review_rounds": [0, 1, 2, 3],
        "finish_attempts": [0, 1, 2, 3],
        "review": [None, "pass"],
        "finished": [False, True],
        "described": [False, True],
        "merged": [False, True],
        "retry_after": [0, 500.0, 5000.0],
    }.items():
        if rng.random() < 0.5:
            values[key] = rng.choice(choices)
    if rng.random() < 0.5:
        values["fix_rounds"] = [{"red": ["x"]}] * rng.choice([0, 2, 5, 6])
    if rng.random() < 0.5:
        values["live"] = {SHA: rng.choice(["pass", "fail", "running"])}
    if rng.random() < 0.5:
        values["live_attempts"] = {SHA: rng.choice([0, 1, 2, 3])}
    return values


def ticket(rng: random.Random, number: int) -> Ticket:
    epic = rng.choice([None, 1])
    broken = rng.random() < 0.2
    return Ticket(
        issue=Issue(number=number, title=f"T{number}", body="", labels=labels(rng)),
        contract=None if broken else TicketContract(type="impl", reqs=("REQ-A-1-S1",)),
        contract_error="bad" if broken else None,
        epic_number=epic,
        epic_branch=rng.choice(["epic/x", None]) if epic else None,
        open_blockers=rng.choice([(), (9,)]),
        has_open_pr=rng.random() < 0.2,
        marker=marker(rng),
    )


def pull_request(rng: random.Random, number: int) -> PullRequest:
    standalone = rng.random() < 0.5
    return PullRequest(
        number=number,
        head=f"task/{number}-x",
        base="develop" if standalone else "epic/x",
        head_sha=SHA,
        mergeable_state=rng.choice(["clean", "dirty", "unstable", "blocked", "behind", "unknown", "has_hooks"]),
        labels=labels(rng),
        auto_merge=False if standalone else rng.random() < 0.5,
        review_state=rng.choice([None, "pending", "failure", "error", "success"]),
        issue_number=number,
        marker=marker(rng),
        behind_base=rng.random() < 0.3,
        checks=rng.choice(CHECK_SETS),
    )


def epic(rng: random.Random, number: int) -> Epic:
    total = rng.choice([0, 2])
    pr = None
    if rng.random() < 0.6:
        pr = PullRequest(
            number=number + 100, head="epic/x", base="develop", head_sha=SHA, mergeable_state="unknown", labels=frozenset(),
            auto_merge=False, review_state=None, issue_number=None, behind_base=rng.random() < 0.3,
        )  # fmt: skip
    return Epic(
        issue=Issue(number=number, title="E", body="", labels=labels(rng)),
        branch=rng.choice(["epic/x", "epic/x", None]),
        branch_error="bad branch",
        open_sub_issues=rng.choice([0, 0, 1]) if total else 0,
        total_sub_issues=total,
        pr=pr,
        checks=rng.choice(CHECK_SETS),
        marker=marker(rng),
        pr_merged=rng.random() < 0.1,
    )


def snapshot(rng: random.Random) -> Snapshot:
    tickets = tuple(ticket(rng, n) for n in rng.sample(range(10, 30), rng.randint(0, 4)))
    prs = tuple(pull_request(rng, n) for n in rng.sample(range(40, 60), rng.randint(0, 4)))
    epics = tuple(epic(rng, n) for n in rng.sample(range(1, 9), rng.randint(0, 2)))
    keys = [f"issue{t.number}" for t in tickets] + [f"pr{p.number}" for p in prs] + [f"epic{e.number}" for e in epics]
    live = frozenset(f"job.{key}" for key in keys if rng.random() < 0.2)
    return Snapshot(
        tickets=tickets,
        pull_requests=prs,
        epics=epics,
        merged_open_issues=tuple(rng.sample(range(70, 80), rng.randint(0, 2))),
        live_jobs=live,
        now=1000.0,
    )


CONFIGS = [CONFIG, dataclasses.replace(CONFIG, spec=dataclasses.replace(REQ_SPEC, sub_pr_merge="supervisor"))]


class Equivalence(unittest.TestCase):
    def test_random_snapshots_decide_the_same(self):
        rng = random.Random(20261020)
        for index in range(12000):
            snap = snapshot(rng)
            config = CONFIGS[index % 2]
            with self.subTest(index=index):
                self.assertEqual(decide.candidates(snap, config), legacy_decide.candidates(snap, config))

    def test_chained_steps_are_the_same(self):
        rng = random.Random(7)
        for index in range(2000):
            config = CONFIGS[index % 2]
            target: PullRequest | Epic = pull_request(rng, 50) if index % 3 else epic(rng, 5)
            for after in CHAINS:
                with self.subTest(index=index, after=after):
                    self.assertEqual(
                        decide.next_step(after, target, config, now=1000.0),
                        legacy_decide.next_step(after, target, config, now=1000.0),
                    )


if __name__ == "__main__":
    unittest.main()
