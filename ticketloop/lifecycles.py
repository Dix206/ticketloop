"""The lifecycles of the loop's items, declared (docs/design.md §5).

Each tick derives every item's state from GitHub and takes the first transition that holds.
Order matters twice: the first state whose condition holds is the item's state, and within a
state the first transition whose guard holds wins. `leads_to` only feeds the pictures.
"""

from __future__ import annotations

from typing import Any

from ticketloop.lifecycle import WAIT, Env, Guard, Lifecycle, Then, always, lifecycle, on, state
from ticketloop.model import (
    BLOCKED,
    FAILED_CONCLUSIONS,
    FLOWS_FILES,
    LIVE_CONTEXT,
    NEEDS_HUMAN,
    READY,
    RUNNING,
    Epic,
    FlowsPullRequest,
    PullRequest,
    Ticket,
    epic_key,
    issue_key,
    pr_key,
)

# A job killed from outside (OOM, RuntimeMaxSec) leaves no verdict; without a cap the next
# tick would start the same expensive Opus run again, forever.
MAX_JOB_ATTEMPTS = 2
ATTEMPTS = f"{MAX_JOB_ATTEMPTS} attempts"

# Strategy `merge.sub_pr: supervisor` (no rulesets, nothing on GitHub waits for agent-review):
# mergeable states of a sub-PR the supervisor squashes into its epic once agent-review is
# green on the head. `unstable` is a red check nobody requires; on epic/** only agent-review
# decides (CI judges the epic PR into the integration branch).
SUB_PR_MERGEABLE = frozenset({"clean", "unstable", "has_hooks", "behind"})


# What outside the loop moves an item, as the pictures show it.
PARKED = "a human (or a spent limit) sets needs-human, or a job starts"
MOVED_ON = "the integration branch moves on"
CI_RED = "CI reports a failed check"
CI_GREEN = "CI turns green"


def _marker(item: Any, key: str, default: Any = 0) -> Any:
    return item.marker.get(key, default)


def _red(checks: dict[str, str]) -> list[str]:
    return sorted(name for name, conclusion in checks.items() if conclusion in FAILED_CONCLUSIONS)


def _pending(checks: dict[str, str]) -> bool:
    return not checks or "pending" in checks.values()


# ── ticket ───────────────────────────────────────────────────────────────────


def _pullable(ticket: Ticket, env: Env) -> bool:
    labels = ticket.issue.labels
    return (
        READY in labels
        and not labels & {RUNNING, BLOCKED, NEEDS_HUMAN}
        and ticket.contract is not None
        and not ticket.open_blockers
        and not ticket.has_open_pr
        and not (ticket.epic_number is not None and ticket.epic_branch is None)
        and not env.snapshot.busy(issue_key(ticket.number))
        # A run that hit a model rate limit waits, instead of hammering the provider every tick.
        and float(ticket.marker.get("retry_after", 0) or 0) <= env.snapshot.now
    )


TICKET = lifecycle(
    "ticket",
    "Ticket",
    [
        state(
            "crashed",
            Guard("agent:running, no live job", lambda t, env: RUNNING in t.issue.labels and not env.snapshot.busy(issue_key(t.number))),
            always(Then("recover-crashed", detail=lambda t, env: t.branch, leads_to=("pullable",))),
            note="its branch is discarded",
            entered_by="the run's process died (crash, OOM, reboot)",
        ),
        state(
            "contract-invalid",
            Guard("agent:ready, contract violated", lambda t, env: READY in t.issue.labels and t.contract_error is not None),
            always(Then("reject-contract", detail=lambda t, env: t.contract_error or "", leads_to=("waiting",))),
        ),
        state(
            "pullable",
            Guard("agent:ready, valid, no open blocker, no open PR, not paused", _pullable),
            always(
                Then(
                    "implement",
                    leads_to=(("Sub-PR", "sub-pr:unreviewed"), ("Standalone", "standalone-pr:unreviewed"), ("stays", "waiting")),
                )
            ),
        ),
        state("waiting", Guard("otherwise", lambda t, env: True), always(WAIT), note="blocked, needs-human, a blocker or a pause"),
    ],
    target=lambda t: t.number,
    entry=("pullable", "contract-invalid", "waiting"),
    new_work=True,
)


# ── merged issue ─────────────────────────────────────────────────────────────

MERGED_ISSUE = lifecycle(
    "merged-issue",
    "Issue whose PR was merged",
    [state("merged", Guard("its PR merged, the issue still open", lambda n, env: True), always(Then("close-merged")))],
    target=lambda number: number,
    entry=("merged",),
    entered_by="a human merged its PR, the issue is still open",
)


# ── pull requests ────────────────────────────────────────────────────────────


def _parked_pr(pr: PullRequest, env: Env) -> bool:
    return NEEDS_HUMAN in pr.labels or env.snapshot.busy(pr_key(pr.number))


def _conflicted() -> Any:
    return state(
        "conflicted",
        Guard("mergeable state dirty", lambda pr, env: pr.mergeable_state == "dirty"),
        on(
            Guard("resolver attempts left", lambda pr, env: _marker(pr, "resolver_attempts") < env.config.resolver_attempts),
            Then("resolve", leads_to=(("fixed", "unreviewed"), ("still dirty", "conflicted"))),
            limit="resolver_attempts",
        ),
        on(
            Guard("restarts left", lambda pr, env: _marker(pr, "restarts") < env.config.restarts),
            Then("discard", detail="resolver failed twice", leads_to=("ticket:pullable",)),
            limit="restarts",
        ),
        always(Then("needs-human", detail="conflict still unresolvable after a restart")),
        entered_by="the base branch moves and conflicts with the head",
    )


def _review_rounds_left(pr: PullRequest, env: Env) -> bool:
    return _marker(pr, "review_rounds") < env.config.review_rounds


def _review_exhausted(pr: Any, env: Env) -> str:
    return f"agent-review red after {env.config.review_rounds} review fixes"


SUB_PR = lifecycle(
    "sub-pr",
    "Sub-PR (task branch into its epic)",
    [
        state("parked", Guard("needs-human, or a job runs on it", _parked_pr), always(WAIT), entered_by=PARKED),
        _conflicted(),
        state(
            "unreviewed",
            Guard("no agent-review on the head", lambda pr, env: pr.review_state in (None, "pending")),
            always(Then("review", leads_to=(("red", "review-red"), ("green", "review-green")))),
        ),
        state(
            "review-red",
            Guard("agent-review red", lambda pr, env: pr.review_state in ("failure", "error")),
            on(
                Guard("review rounds left", _review_rounds_left),
                Then("review-fix", leads_to=(("fixed", "unreviewed"), ("not fixed", "review-red"))),
                limit="review_rounds",
            ),
            always(Then("needs-human", detail=_review_exhausted)),
        ),
        state(
            "review-green",
            Guard("agent-review green", lambda pr, env: pr.review_state == "success"),
            on(
                Guard("mergeable", lambda pr, env: pr.mergeable_state in SUB_PR_MERGEABLE),
                # The verdict is the head's status: a push after it leaves the new head without one.
                Then("merge-sub-pr", extra=lambda pr, env: {"sha": pr.head_sha}, leads_to=("epic:in-progress",)),
                strategy=("merge.sub_pr", "supervisor"),
            ),
            always(WAIT),
            note="with rulesets (merge.sub_pr = auto-merge), GitHub merges it",
        ),
        state("other", Guard("otherwise", lambda pr, env: True), always(WAIT), entered_by="agent-review in a state the loop does not know"),
    ],
    target=lambda pr: pr.number,
    entry=("unreviewed",),
)


def _live_states(verify: str, *, head: Any) -> list[Any]:
    """The last gate, enforced by the supervisor only. Green or red, the answer is a human's."""

    def verdict(item: Any) -> Any:
        return item.marker.get("live", {}).get(head(item))

    return [
        state(
            "verified-green",
            Guard("live verification passed on the head", lambda i, env: verdict(i) == "pass"),
            always(
                Then(
                    "needs-human", detail="CI and live verification green. The merge risk is in the PR description; the decision is yours."
                )
            ),
        ),
        state(
            "verified-red",
            Guard("live verification failed on the head", lambda i, env: verdict(i) == "fail"),
            always(Then("needs-human", detail="live verification red")),
        ),
        state(
            "live-unverifiable",
            Guard(
                f"{MAX_JOB_ATTEMPTS} live verifications on the head ended without a verdict",
                lambda i, env: i.marker.get("live_attempts", {}).get(head(i), 0) >= MAX_JOB_ATTEMPTS,
            ),
            always(Then("needs-human", detail="live verification aborted twice without a verdict"), limit=ATTEMPTS),
        ),
        state(
            "unverified",
            Guard("otherwise", lambda i, env: True),
            always(Then(verify, leads_to=(("green", "verified-green"), ("red", "verified-red"), ("no verdict", "live-unverifiable")))),
        ),
    ]


STANDALONE_PR = lifecycle(
    "standalone-pr",
    "Standalone PR (a ticket straight into the integration branch)",
    [
        state("parked", Guard("needs-human, or a job runs on it", _parked_pr), always(WAIT), entered_by=PARKED),
        _conflicted(),
        state(
            "unreviewed",
            Guard(
                "not judged yet, no agent-review on the head",
                lambda pr, env: pr.marker.get("review") != "pass" and pr.review_state != "success" and pr.review_state in (None, "pending"),
            ),
            always(Then("review", leads_to=(("red", "review-red"), ("passed", "unfinished")))),
            note="the verdict belongs to the ticket (marker `review: pass`), not to a head",
        ),
        state(
            "review-red",
            Guard("not judged green", lambda pr, env: pr.marker.get("review") != "pass" and pr.review_state != "success"),
            on(
                Guard("review rounds left", _review_rounds_left),
                Then("review-fix", leads_to=(("fixed", "unreviewed"), ("not fixed", "review-red"))),
                limit="review_rounds",
            ),
            always(Then("needs-human", detail=_review_exhausted)),
        ),
        state(
            "unfinished",
            Guard("no branch-review yet", lambda pr, env: not pr.marker.get("finished")),
            on(
                Guard(
                    f"{MAX_JOB_ATTEMPTS} branch-reviews ended without a result",
                    lambda pr, env: _marker(pr, "finish_attempts") >= MAX_JOB_ATTEMPTS,
                ),
                Then("needs-human", detail="branch-review finished twice without a result"),
                limit=ATTEMPTS,
            ),
            always(Then("pr-finish", leads_to=(("pushed", "ci-pending"),))),
        ),
        state(
            "behind",
            Guard("behind the integration branch", lambda pr, env: pr.behind_base),
            always(Then("update-branch", leads_to=("ci-pending",))),
            entered_by=MOVED_ON,
        ),
        state("ci-pending", Guard("CI not done", lambda pr, env: _pending(pr.checks)), always(WAIT)),
        state(
            "ci-red",
            Guard("a check failed", lambda pr, env: bool(_red(pr.checks))),
            on(
                Guard("fix rounds spent", lambda pr, env: len(pr.marker.get("fix_rounds", [])) >= env.config.pr_fix_rounds),
                Then("needs-human", detail=lambda pr, env: f"PR still red after {env.config.pr_fix_rounds} fix rounds"),
                limit="pr_fix_rounds",
            ),
            always(Then("pr-fix", extra=lambda pr, env: {"red": _red(pr.checks)}, leads_to=(("pushed", "ci-pending"),))),
            entered_by=CI_RED,
        ),
        state(
            "undescribed",
            Guard("CI green, no description yet", lambda pr, env: not pr.marker.get("described")),
            always(Then("pr-describe", leads_to=("unverified",))),
            entered_by=CI_GREEN,
        ),
        *_live_states("pr-live-verify", head=lambda pr: pr.head_sha),
    ],
    target=lambda pr: pr.number,
    entry=("unreviewed",),
    note="the supervisor never merges here: a human reads the description and merges",
)


# ── epic ─────────────────────────────────────────────────────────────────────


def _epic_pr(epic: Epic) -> PullRequest:
    assert epic.pr is not None
    return epic.pr


EPIC = lifecycle(
    "epic",
    "Epic",
    [
        state(
            "closed",
            Guard("its PR was merged", lambda e, env: e.pr_merged),
            always(Then("close-epic")),
            entered_by="a human merges the epic PR",
        ),
        state(
            "parked",
            Guard(
                "needs-human, or a job runs on it", lambda e, env: NEEDS_HUMAN in e.issue.labels or env.snapshot.busy(epic_key(e.number))
            ),
            always(WAIT),
            entered_by=PARKED,
        ),
        state(
            "contract-invalid",
            Guard("no valid epic branch", lambda e, env: e.branch is None),
            always(Then("needs-human", detail=lambda e, env: f"epic contract violated: {e.branch_error}")),
        ),
        state(
            "in-progress",
            Guard("sub-issues open (or none yet)", lambda e, env: e.total_sub_issues == 0 or e.open_sub_issues > 0),
            always(WAIT),
            note="its tickets go through their own lifecycle",
        ),
        state(
            "unfinished",
            Guard("all sub-issues closed, no epic PR", lambda e, env: e.pr is None),
            on(Guard("already merged", lambda e, env: bool(e.marker.get("merged"))), WAIT),
            on(
                Guard(f"{MAX_JOB_ATTEMPTS} epic ends without a PR", lambda e, env: _marker(e, "finish_attempts") >= MAX_JOB_ATTEMPTS),
                Then("needs-human", detail="epic end finished twice without a PR"),
                limit=ATTEMPTS,
            ),
            always(Then("epic-finish", leads_to=(("pushed", "ci-pending"),))),
            note="the journey ticket, if any, is the last sub-issue",
            entered_by="the last sub-issue closes",
        ),
        # A PR behind the integration branch proves nothing about what would be merged: sync, then judge anew.
        state(
            "behind",
            Guard("epic PR behind the integration branch", lambda e, env: _epic_pr(e).behind_base),
            always(Then("epic-sync", leads_to=(("ok", "ci-pending"),))),
            entered_by=MOVED_ON,
        ),
        state("ci-pending", Guard("CI not done", lambda e, env: _pending(e.checks)), always(WAIT)),
        state(
            "ci-red",
            Guard("a check failed", lambda e, env: bool(_red(e.checks))),
            on(
                Guard("fix rounds spent", lambda e, env: len(e.marker.get("fix_rounds", [])) >= env.config.pr_fix_rounds),
                Then("needs-human", detail=lambda e, env: f"epic PR still red after {len(e.marker.get('fix_rounds', []))} fix rounds"),
                limit="pr_fix_rounds",
            ),
            # No progress and failures the integration branch has too are judged by the fix job itself.
            always(Then("epic-fix", extra=lambda e, env: {"red": _red(e.checks)}, leads_to=(("pushed", "ci-pending"),))),
            entered_by=CI_RED,
        ),
        state(
            "undescribed",
            Guard("CI green, no description yet", lambda e, env: not e.marker.get("described")),
            always(Then("epic-describe", leads_to=("unverified",))),
            entered_by=CI_GREEN,
        ),
        *_live_states("live-verify", head=lambda e: _epic_pr(e).head_sha),
    ],
    target=lambda e: e.number,
    entry=("in-progress", "contract-invalid"),
)

# ── flows PR ─────────────────────────────────────────────────────────────────

FLOWS_NOT_APPLICABLE = "not applicable: generated flow diagram only"


def _only_flows_files(pr: FlowsPullRequest, env: Env) -> bool:
    return pr.live_state == "success" or (bool(pr.files) and set(pr.files) <= FLOWS_FILES)


FLOWS_PR = lifecycle(
    "flows-pr",
    "Flows-PR (the generated .ticketloop/FLOWS.md)",
    [
        state(
            "parked", Guard("needs-human", lambda pr, env: NEEDS_HUMAN in pr.labels), always(WAIT), entered_by="a human sets needs-human"
        ),
        state(
            "foreign-changes",
            Guard("changes more than the flow picture files", lambda pr, env: not _only_flows_files(pr, env)),
            always(
                Then(
                    "needs-human",
                    detail="this PR changes more than the generated flow picture; the supervisor only proposes FLOWS.md, FLOWS.html and mermaid.min.js",
                    leads_to=("parked",),
                )
            ),
            entered_by="someone pushes other files to the branch",
        ),
        state(
            "unmarked",
            Guard(f"{LIVE_CONTEXT} not set on the head", lambda pr, env: pr.live_state != "success"),
            always(Then("mark-flows-pr", detail=FLOWS_NOT_APPLICABLE, extra=lambda pr, env: {"sha": pr.head_sha}, leads_to=("ready",))),
            note="rulesets that require live verification must not block a PR that only changes the picture",
        ),
        state("ready", Guard("otherwise", lambda pr, env: True), always(WAIT), note="a human merges it"),
    ],
    target=lambda pr: pr.number,
    entry=("unmarked",),
    note="the supervisor proposes the project's picture on a branch of its own; a human merges it",
    entered_by="the supervisor proposes only the generated picture files on its own branch",
)


LIFECYCLES: tuple[Lifecycle, ...] = (TICKET, SUB_PR, STANDALONE_PR, EPIC, MERGED_ISSUE, FLOWS_PR)


def by_name(name: str) -> Lifecycle:
    return next(lc for lc in LIFECYCLES if lc.name == name)


def for_pull_request(pr: PullRequest, env: Env) -> Lifecycle:
    return STANDALONE_PR if pr.base == env.config.develop else SUB_PR
