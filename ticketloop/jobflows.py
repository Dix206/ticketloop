"""The flows inside a job's container run, declared (docs/architecture.md, "Flows inside a job").

One flow per kind of container run: `implement`, `review`, `review-fix`, `resolve`, `sync`,
`branch-review`, `pr-fix`, `live-verify`, `pr-describe`, `sentry-triage`, plus two that others run as a step:
`gate` (the hard gate's fix loop) and `pr-fix-recheck` (its local rounds after a CI fix).
A job (model.JOB_KINDS) runs one or two of them (JOB_FLOWS); what it writes to GitHub
afterwards is flows.py's.

Every step runs on the supervisor; what needs the workspace is a runner primitive in the
container (segment.py), an agent call is the primitive `agent`. The steps share one `Job`
state; `run` returns what flows.py reads as the run's outcome (`ok`, `kind`, `detail`,
`commits`, `gate_ok`, `verdict`, `extra`), as the runner's result.json was before.
"""

from __future__ import annotations

import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Protocol

from ticketloop.config import Config
from ticketloop.flow import AGENT, HOST, Flow, end, execute, flow, step, sub
from ticketloop.segment import PrimitiveError
from ticketloop.shell import CommandError

# A job's limit on the reviewer: a second try when the first gave no usable verdict.
REVIEW_ATTEMPTS = 2


class Calls(Protocol):
    """What a flow needs of a container run (segment.Segment; a fake in tests)."""

    def call(self, primitive: str, **payload: Any) -> dict[str, Any]: ...

    def note(self, message: str) -> None: ...


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _steps(raw: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in _list(raw.get("steps")) if isinstance(item, dict)]


def _round(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: round(value) if isinstance(value, float) else value for key, value in entry.items()}


@dataclass
class GateRun:
    """The state of one gate (or of the local re-check after a CI fix) across its steps."""

    base: str
    context: str
    rounds: int
    budget_sec: int
    e2e_files: list[str] = field(default_factory=list)
    # The ticket's type: a maintenance type (security) skips specs coverage.
    ticket_type: str = ""
    # Set: the tests follow only what changed since this commit (see runner/gate.py `Scope.tests_since`).
    tests_since: str = ""
    # None: the gate's own for `base`, which `verify` reports back.
    scope: dict[str, Any] | None = None
    budget_end: float = 0.0
    compare_ref: str = ""
    found: list[dict[str, Any]] = field(default_factory=list)
    digest: str = ""
    # The findings of the last complete pass: what a timeout reports.
    last: list[dict[str, Any]] = field(default_factory=list)
    coverage_open: list[str] = field(default_factory=list)
    # Left to CI on the PR: checks a spent budget cut off, and apps whose suite-wide change ran only in part.
    unverified: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    history: list[str] = field(default_factory=list)
    fix_round: int = 0
    previous_diff: str = ""
    stalled: bool = False
    timings: list[dict[str, Any]] = field(default_factory=list)
    # Check times since the last row of the time table.
    pending_steps: list[dict[str, Any]] = field(default_factory=list)
    before: str = ""
    changed: list[str] = field(default_factory=list)
    round_started: float = 0.0
    fixed_at: float = 0.0
    verdict: dict[str, Any] = field(default_factory=dict)

    def checker(self) -> dict[str, Any]:
        return {"checker": "gate", "compare_ref": self.compare_ref, "budget_sec": max(0.0, self.budget_end - time.monotonic())}

    def take(self, raw: dict[str, Any]) -> None:
        self.found = [item for item in _list(raw.get("findings")) if isinstance(item, dict)]
        self.digest = str(raw.get("digest") or "")
        self.last = self.found
        self.coverage_open = [str(app) for app in _list(raw.get("coverage_open"))]
        self.unverified = [str(label) for label in _list(raw.get("unverified"))]
        self.deferred = sorted({*self.deferred, *(str(app) for app in _list(raw.get("deferred")))})

    def record(self, entry: dict[str, Any]) -> None:
        """A row of the time table: what the round took, what is red, every check's time."""
        flaky = sum(1 for item in self.found if item.get("flaky"))
        self.timings.append(_round({**entry, "red": len(self.found), "flaky": flaky, "steps": self.pending_steps}))
        self.pending_steps = []

    def report(self) -> dict[str, Any]:
        return {
            "rounds": self.timings,
            "flaky": [str(key) for key in _list(self.verdict.get("flaky"))],
            "unverified": self.unverified,
            "deferred": self.deferred,
        }


@dataclass
class Job:
    """What a job's flow works on: the container run, the inputs, and what it has found so far."""

    kind: str
    config: Config
    inputs: dict[str, Any]
    box: Calls
    result: dict[str, Any] = field(
        default_factory=lambda: {"ok": False, "kind": "", "detail": "", "commits": 0, "gate_ok": True, "verdict": None, "extra": {}}
    )
    agent: dict[str, Any] = field(default_factory=dict)
    agent_sec: int = 0
    attempts: int = 0
    gate: GateRun | None = None
    prepare_sec: dict[str, float] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)

    def fail(self, kind: str, detail: str = "", **more: Any) -> None:
        self.result.update(ok=False, kind=kind, detail=detail, **more)

    def succeed(self, **more: Any) -> None:
        self.result.update(ok=True, **more)

    @property
    def output(self) -> str:
        return str(self.agent.get("output") or "")

    @property
    def g(self) -> GateRun:
        assert self.gate is not None
        return self.gate


# ── shared steps ─────────────────────────────────────────────────────────────


def _prepare(j: Job, *, branch: str | None, start: str, install: bool = True, services: bool = False) -> str:
    """Fresh checkout; `services`: also the test services, for a job whose agent writes code and runs its tests."""
    raw = j.box.call("prepare", branch=branch, start=start, install=install, services=services)
    took = raw.get("prepare_sec")
    for phase, sec in (took if isinstance(took, dict) else {}).items():
        if isinstance(sec, (int, float)):
            j.prepare_sec[str(phase)] = j.prepare_sec.get(str(phase), 0.0) + sec
    return "done"


def _agent(j: Job, task: str, **payload: Any) -> dict[str, Any]:
    j.agent = j.box.call("agent", task=task, **payload)
    j.agent_sec = _int(j.agent.get("sec"))
    return j.agent


def _ahead(j: Job, base: str) -> int:
    return _int(j.box.call("ahead", base=base).get("ahead"))


def _hold_workflows(j: Job, upstream: str) -> None:
    """Workflow changes out of the run's commits before they leave (runner work.hold_workflows): the loop's token
    may not push them. What was held back and what the agent wrote it needs go to flows.py as `workflow_change`,
    which hands them to a human after the push."""
    raw = j.box.call("hold-workflows", upstream=upstream)
    files = [str(name) for name in _list(raw.get("files"))]
    note = str(raw.get("note") or "")
    if files or note:
        j.result["extra"]["workflow_change"] = {"files": files, "patch": str(raw.get("patch") or ""), "note": note}


def _upstream(j: Job) -> str:
    """What the run's commits sit on: the base for a new ticket branch, else the branch as it is on GitHub."""
    i = j.inputs
    return f"origin/{i['base']}" if j.kind == "implement" else f"origin/{i.get('head') or i['branch']}"


# ── the gate ─────────────────────────────────────────────────────────────────
# Steps both the gate and the local re-check after a CI fix run.


def _gate_preflight(j: Job) -> str:
    problem = j.box.call("preflight").get("problem")
    if problem:
        j.g.verdict = {"ok": False, "kind": "infra", "detail": str(problem), "flaky": []}
        return "broken"
    return "ok"


def _gate_postflight(j: Job) -> str:
    """Red because the stack died? Starts the services as the preflight does, but removes nothing."""
    problem = j.box.call("preflight", clear=False).get("problem")
    if problem:
        j.g.verdict = {"ok": False, "kind": "infra", "detail": str(problem), "flaky": []}
        return "broken"
    return "ok"


def _gate_autofix(j: Job) -> str:
    g = j.g
    g.compare_ref = str(j.box.call("merge-base", ref=f"origin/{g.base}").get("sha") or "")
    # The budget starts once the services are up, as the gate's checker did.
    g.budget_end = time.monotonic() + g.budget_sec
    g.round_started = time.monotonic()
    raw = j.box.call("autofix", **g.checker(), commit="style(quality): gate autofix")
    g.pending_steps += _steps(raw)
    return "timeout" if raw.get("timeout") else "done"


def _gate_verify(j: Job) -> str:
    g = j.g
    raw = j.box.call(
        "verify",
        **g.checker(),
        base=g.base,
        e2e_files=g.e2e_files,
        ticket_type=g.ticket_type,
        scope=g.scope,
        tests_since=g.tests_since,
    )
    g.pending_steps += _steps(raw)
    if isinstance(raw.get("scope"), dict):
        g.scope = raw["scope"]
    if raw.get("timeout"):
        return "timeout"
    g.take(raw)
    g.record({"round": 0, "check_sec": time.monotonic() - g.round_started})
    g.history = [g.digest]
    return "red" if g.found else "green"


def _local_autofix(j: Job) -> str:
    """After the CI fix: autofix what the fixer changed, before the first local re-check."""
    g = j.g
    g.compare_ref = str(j.box.call("merge-base", ref=f"origin/{g.base}").get("sha") or "")
    g.changed = [str(path) for path in _list(j.box.call("changed", before=g.before).get("files"))]
    raw = j.box.call("autofix", **g.checker(), files=g.changed, commit="style(quality): autofix after PR fix")
    g.pending_steps += _steps(raw)
    return "timeout" if raw.get("timeout") else "done"


def _local_recheck(j: Job) -> str:
    """Re-check locally what CI found red and the container can check (ci-findings' `local`)."""
    g = j.g
    raw = j.box.call("recheck", **g.checker(), scope=g.scope, previous=j.data["local"], changed=g.changed, coverage_open=g.coverage_open)
    g.pending_steps += _steps(raw)
    if raw.get("timeout"):
        return "timeout"
    g.take(raw)
    g.record({"round": 0, "fix_sec": g.fixed_at - g.round_started, "check_sec": time.monotonic() - g.fixed_at})
    g.history = [g.digest]
    return "red" if g.found else "green"


def _gate_round(j: Job) -> str:
    g = j.g
    g.stalled = len(g.history) >= 3 and g.history[-1] == g.history[-2] == g.history[-3]
    return "stop" if g.fix_round >= g.rounds or g.stalled else "fix"


def _end_round(j: Job) -> None:
    g = j.g
    g.record({"round": g.fix_round, "fix_sec": g.fixed_at - g.round_started, "check_sec": time.monotonic() - g.fixed_at})
    g.history.append(g.digest)
    g.previous_diff = ""
    if g.history[-1] == g.history[-2]:
        g.previous_diff = str(j.box.call("diff", before=g.before).get("diff") or "")


def _gate_fix(j: Job) -> str:
    g = j.g
    g.fix_round += 1
    g.before = str(j.box.call("head").get("sha") or "")
    g.round_started = time.monotonic()
    j.box.note(f"gate: fix round {g.fix_round}/{g.rounds}, {len(g.found)} finding(s)")
    raw = j.box.call(
        "agent", task="fix", findings=g.found, round=g.fix_round, rounds=g.rounds, context=g.context, previous_diff=g.previous_diff
    )
    if raw.get("rate_limited"):
        g.verdict = {"ok": False, "kind": "rate-limit", "detail": str(raw.get("output") or "")[-2000:], "flaky": []}
        return "rate-limit"
    j.box.call("commit", message=f"fix(quality): gate round {g.fix_round}")
    g.fixed_at = time.monotonic()
    g.changed = [str(path) for path in _list(j.box.call("changed", before=g.before).get("files"))]
    if not g.changed:
        j.box.note("gate: the fixer changed nothing; the findings stand")
        _end_round(j)
        return "unchanged"
    return "changed"


def _gate_recheck(j: Job) -> str:
    g = j.g
    raw = j.box.call("autofix", **g.checker(), files=g.changed, commit=f"style(quality): autofix after gate round {g.fix_round}")
    g.pending_steps += _steps(raw)
    if raw.get("timeout"):
        return "timeout"
    raw = j.box.call("recheck", **g.checker(), scope=g.scope, previous=g.found, changed=g.changed, coverage_open=g.coverage_open)
    g.pending_steps += _steps(raw)
    if raw.get("timeout"):
        return "timeout"
    g.take(raw)
    _end_round(j)
    return "red" if g.found else "green"


def _gate_verdict(j: Job) -> str:
    g = j.g
    g.verdict = j.box.call("verdict", findings=g.found, stalled=g.stalled, rounds=g.rounds)
    return "green" if g.verdict.get("ok") is True else "red"


def _gate_timed_out(j: Job) -> str:
    j.g.verdict = j.box.call("verdict", findings=j.g.last, timeout=True)
    return "done"


def _green(j: Job) -> str:
    j.g.verdict = {"ok": True, "kind": "", "detail": "", "flaky": []}
    return "done"


GATE = flow(
    "gate",
    "Hard gate",
    [
        step("preflight", _gate_preflight, {"ok": "autofix", "broken": end("infra")}, label="clear the way, services and tools up"),
        step("autofix", _gate_autofix, {"done": "verify", "timeout": "timed-out"}, label="prettier and eslint --fix, committed"),
        step(
            "verify",
            _gate_verify,
            {"green": "clean", "red": "round", "timeout": "timed-out"},
            label="static checks, related tests, coverage; failed files once more (flaky)",
        ),
        step("round", _gate_round, {"fix": "fix", "stop": "verdict"}, does=HOST, label="rounds left, progress made?"),
        step(
            "fix",
            _gate_fix,
            {"changed": "recheck", "unchanged": "round", "rate-limit": end("rate-limit")},
            does=AGENT,
            label="fixer with every finding, committed",
            limit="gate_rounds",
        ),
        step(
            "recheck",
            _gate_recheck,
            {"green": "clean", "red": "round", "timeout": "timed-out"},
            label="autofix, then what was red and what the fixer touched",
        ),
        step("verdict", _gate_verdict, {"green": end("green"), "red": "postflight"}, label="only flaky left: green"),
        step("postflight", _gate_postflight, {"ok": end("red"), "broken": end("infra")}, label="red because the stack died?"),
        step("clean", _green, {"done": end("green")}, does=HOST, label="nothing red"),
        step("timed-out", _gate_timed_out, {"done": end("timeout")}, label="gate_timeout_sec spent"),
    ],
    note="the loop every code-changing job runs before its commits leave the container",
)

LOCAL_RECHECK = flow(
    "pr-fix-recheck",
    "Local re-check after a CI fix",
    [
        step("autofix", _local_autofix, {"done": "recheck-ci", "timeout": "timed-out"}, label="autofix what the CI fix changed"),
        step(
            "recheck-ci",
            _local_recheck,
            {"green": "clean", "red": "round", "timeout": "timed-out"},
            label="re-check what CI found red, where it can run locally",
        ),
        step("round", _gate_round, {"fix": "fix", "stop": "verdict"}, does=HOST, label="rounds left, progress made?"),
        step(
            "fix",
            _gate_fix,
            {"changed": "recheck", "unchanged": "round", "rate-limit": end("rate-limit")},
            does=AGENT,
            label="fixer with every finding, committed",
            limit="pr_fix_local_rounds",
        ),
        step(
            "recheck",
            _gate_recheck,
            {"green": "clean", "red": "round", "timeout": "timed-out"},
            label="autofix, then what was red and what the fixer touched",
        ),
        step("verdict", _gate_verdict, {"green": end("green"), "red": end("red")}, label="only flaky left: green"),
        step("clean", _green, {"done": end("green")}, does=HOST, label="nothing red"),
        step("timed-out", _gate_timed_out, {"done": end("timeout")}, label="gate_timeout_sec spent"),
    ],
    note="CI judges the pushed state; this only catches what can be seen before the push",
)


def _gate(j: Job, *, base: str, context: str, e2e_files: list[str] | None = None, ticket_type: str = "", tests_since: str = "") -> None:
    e2e = e2e_files or []
    # A journey run boots the whole stack; the journey ticket gets twice the budget.
    budget = j.config.gate_timeout_sec * (2 if e2e else 1)
    j.gate = GateRun(
        base=base,
        context=context,
        rounds=j.config.gate_rounds,
        budget_sec=budget,
        e2e_files=e2e,
        ticket_type=ticket_type,
        tests_since=tests_since,
    )


def _leave_gate(j: Job, outcome: str) -> None:
    """The run's outcome from its gate: green with its commits, or the gate's failure."""
    g = j.g
    _hold_workflows(j, _upstream(j))
    extra = {"gate": g.report(), "agent_sec": j.agent_sec}
    commits = _ahead(j, f"origin/{g.base}")
    if g.verdict.get("ok") is True:
        j.succeed(commits=commits, extra={**j.result["extra"], **extra})
    else:
        j.fail(
            str(g.verdict.get("kind") or outcome), str(g.verdict.get("detail") or ""), commits=commits, extra={**j.result["extra"], **extra}
        )


GATE_ENDS = {"green": end("ok"), "red": end("red"), "infra": end("infra"), "timeout": end("timeout"), "rate-limit": end("rate-limit")}


# ── implement ────────────────────────────────────────────────────────────────


def _implement_prepare(j: Job) -> str:
    # A released suspected fix (`start`) continues on its pushed branch; every other ticket starts at its base.
    return _prepare(j, branch=j.inputs["branch"], start=j.inputs.get("start") or f"origin/{j.inputs['base']}", services=True)


def _implement_agent(j: Job) -> str:
    _agent(j, "implement")
    return "done"


def _implement_commit(j: Job) -> str:
    i = j.inputs
    raw = j.box.call("commit", message=f"feat: {i['title']} (#{i['issue']})", base=f"origin/{i['base']}")
    if _int(raw.get("ahead")) > 0:
        return "commits"
    if j.agent.get("rate_limited"):
        j.fail("rate-limit", j.output[-2000:])
        return "rate-limit"
    kind = "infra" if _int(j.agent.get("exit_code")) != 0 else "empty"
    j.fail(kind, j.output[-4000:])
    return kind


def _implement_gate(j: Job) -> None:
    i = j.inputs
    journey = i["type"] == "journey"
    e2e = [str(path) for path in _list(j.box.call("epic-journeys").get("files"))] if journey else []
    claims = f", REQ-IDs: {', '.join(i.get('reqs') or []) or '(none)'}" if j.config.spec.contract == "req-ids" else ""
    context = f"Ticket #{i['issue']} ({i['type']}): {i['title']}. Branch `{i['branch']}`, base `{i['base']}`{claims}."
    _gate(j, base=i["base"], context=context, e2e_files=e2e, ticket_type=str(i["type"]))


IMPLEMENT = flow(
    "implement",
    "Implementation",
    [
        step(
            "prepare",
            _implement_prepare,
            {"done": "implementer"},
            label="clone at the base (a released fix: its branch), install, test services up",
        ),
        step("implementer", _implement_agent, {"done": "commit"}, does=AGENT, label="implementer agent"),
        step(
            "commit",
            _implement_commit,
            {"commits": "gate", "rate-limit": end("rate-limit"), "infra": end("infra"), "empty": end("empty")},
            label="commit; nothing committed: why",
        ),
        step("gate", sub(GATE, enter=_implement_gate, leave=_leave_gate), GATE_ENDS, label="hard gate"),
    ],
)


# ── review ───────────────────────────────────────────────────────────────────


def _review_prepare(j: Job) -> str:
    return _prepare(j, branch=None, start=j.inputs["sha"], install=False)


def _review_agent(j: Job) -> str:
    j.attempts += 1
    raw = _agent(j, "review")
    if isinstance(raw.get("verdict"), dict):
        j.succeed(verdict=raw["verdict"])
        return "verdict"
    if j.attempts < REVIEW_ATTEMPTS:
        return "no-verdict"
    j.fail("no-verdict", "The reviewer gave no usable verdict twice")
    return "gave-up"


REVIEW = flow(
    "review",
    "Review",
    [
        step("prepare", _review_prepare, {"done": "reviewer"}, label="checkout of the head, no install"),
        step(
            "reviewer",
            _review_agent,
            {"verdict": end("ok"), "no-verdict": "reviewer", "gave-up": end("no-verdict")},
            does=AGENT,
            label="read-only reviewer, JSON verdict",
            limit=f"{REVIEW_ATTEMPTS} attempts",
        ),
    ],
    note="the supervisor turns the verdict into the agent-review status and a PR review",
)


# ── review fix ───────────────────────────────────────────────────────────────


def _review_fix_prepare(j: Job) -> str:
    return _prepare(j, branch=j.inputs["head"], start=f"origin/{j.inputs['head']}", services=True)


def _review_fix_agent(j: Job) -> str:
    raw = _agent(j, "review-fix")
    answers = raw.get("answers")
    if isinstance(answers, list):
        # What became of each review thread: the supervisor replies on it and resolves the fixed ones.
        j.result["extra"]["answers"] = [item for item in answers if isinstance(item, dict)]
    j.box.call("commit", message=f"fix: address review findings (#{j.inputs['issue']})")
    return "done"


def _review_fix_gate(j: Job) -> None:
    i = j.inputs
    context = f"Review fix on PR #{i['pr']} (ticket #{i['issue']}): branch `{i['head']}`, base `{i['base']}`." + (
        f" REQ-IDs: {i.get('claims')}." if i.get("claims") else ""
    )
    _gate(j, base=i["base"], context=context, ticket_type=str(i.get("type") or ""))


REVIEW_FIX = flow(
    "review-fix",
    "Review fix",
    [
        step("prepare", _review_fix_prepare, {"done": "implementer"}, label="clone at the PR head, install, test services up"),
        step("implementer", _review_fix_agent, {"done": "gate"}, does=AGENT, label="implementer on the findings, committed"),
        step("gate", sub(GATE, enter=_review_fix_gate, leave=_leave_gate), GATE_ENDS, label="hard gate"),
    ],
)


# ── resolve ──────────────────────────────────────────────────────────────────


def _resolve_merge(j: Job) -> str:
    raw = j.box.call("merge", ref=f"origin/{j.inputs['base']}")
    if raw.get("merged") is True:
        return "clean"
    j.data["conflicts"] = [str(name) for name in _list(raw.get("conflicts"))]
    return "conflict"


def _resolve_agent(j: Job) -> str:
    _agent(j, "resolve", conflicts=j.data.get("conflicts") or [])
    return "done"


def _resolve_check(j: Job) -> str:
    problem = j.box.call("merge-problem", base=j.inputs["base"]).get("problem")
    if problem:
        j.fail("unresolved", str(problem))
        return "problem"
    return "ok"


def _resolve_gate(j: Job) -> None:
    i = j.inputs
    _gate(
        j,
        base=i["base"],
        context=f"PR #{i['pr']} after merging `{i['base']}` into `{i['head']}` (conflicts resolved).",
        ticket_type=str(i.get("type") or ""),
    )


RESOLVE = flow(
    "resolve",
    "Conflict resolution",
    [
        step("prepare", _review_fix_prepare, {"done": "merge"}, label="clone at the PR head, install, test services up"),
        step("merge", _resolve_merge, {"clean": "gate", "conflict": "resolver"}, label="merge the base"),
        step("resolver", _resolve_agent, {"done": "check"}, does=AGENT, label="resolver agent on the conflicts"),
        step(
            "check",
            _resolve_check,
            {"ok": "gate", "problem": end("unresolved")},
            label="merge concluded, no markers, no commits of the base lost",
        ),
        step("gate", sub(GATE, enter=_resolve_gate, leave=_leave_gate), GATE_ENDS, label="hard gate"),
    ],
)


# ── sync ─────────────────────────────────────────────────────────────────────


def _sync_prepare(j: Job) -> str:
    return _prepare(j, branch=j.inputs["branch"], start=f"origin/{j.inputs['branch']}", install=False)


def _sync_merge(j: Job) -> str:
    if j.box.call("merge", ref=f"origin/{j.config.develop}", abort=True).get("merged") is not True:
        j.fail("conflict")
        return "conflict"
    j.succeed(commits=_ahead(j, f"origin/{j.inputs['branch']}"))
    return "merged"


SYNC = flow(
    "sync",
    "Sync with the integration branch",
    [
        step("prepare", _sync_prepare, {"done": "merge"}, label="clone at the epic branch, no install"),
        step("merge", _sync_merge, {"merged": end("ok"), "conflict": end("conflict")}, label="merge the integration branch"),
    ],
    note="a git merge, no agent; conflicts are left to the epic end",
)


# ── branch-review ────────────────────────────────────────────────────────────


def _branch_review_prepare(j: Job) -> str:
    return _prepare(j, branch=j.inputs["branch"], start=f"origin/{j.inputs['branch']}", services=True)


def _branch_review_merge(j: Job) -> str:
    base = str(j.inputs.get("base") or j.config.develop)
    raw = j.box.call("merge", ref=f"origin/{base}")
    if raw.get("merged") is not True:
        # The merge stays in progress: the resolver finishes it, the same one as for a PR.
        j.data["conflicts"] = [str(name) for name in _list(raw.get("conflicts"))]
        return "conflict"
    # The tickets of the branch passed their own gates; the gate after the refactoring runs the tests of what the refactoring changed.
    j.data["tests_since"] = str(j.box.call("head").get("sha") or "")
    return "merged"


def _branch_review_resolver(j: Job) -> str:
    _agent(j, "resolve", conflicts=j.data.get("conflicts") or [])
    return "done"


def _branch_review_resolved(j: Job) -> str:
    base = str(j.inputs.get("base") or j.config.develop)
    problem = j.box.call("merge-problem", base=base).get("problem")
    if problem:
        # Still a conflict the loop cannot settle: the container is dropped, nothing is pushed; a human looks at it.
        j.fail("conflict", str(problem))
        return "problem"
    j.data["tests_since"] = str(j.box.call("head").get("sha") or "")
    return "ok"


def _branch_review_agent(j: Job) -> str:
    raw = _agent(j, "branch-review")
    if _int(raw.get("exit_code")) != 0:
        # An agent that never ran (e.g. 401 invalid token) must not pass as "branch-review done".
        if raw.get("rate_limited"):
            j.fail("rate-limit", j.output[-2000:])
            return "rate-limit"
        j.fail("infra", j.output[-4000:])
        return "infra"
    return "done"


def _branch_review_commit(j: Job) -> str:
    i = j.inputs
    raw = j.box.call("commit", message=f"refactor({i['slug']}): branch-review", base=f"origin/{i['branch']}")
    j.succeed(commits=_int(raw.get("ahead")))
    return "done"


def _branch_review_gate(j: Job) -> None:
    i = j.inputs
    base = str(i.get("base") or j.config.develop)
    _gate(
        j,
        base=base,
        context=f"Refactoring of {i['subject']} on branch `{i['branch']}` (base `{base}`).",
        ticket_type=str(i.get("type") or ""),
        tests_since=str(j.data.get("tests_since") or ""),
    )


BRANCH_REVIEW = flow(
    "branch-review",
    "branch-review",
    [
        step("prepare", _branch_review_prepare, {"done": "merge"}, label="clone at the branch, install, test services up"),
        step("merge", _branch_review_merge, {"merged": "reviewer", "conflict": "resolver"}, label="merge the integration branch"),
        step(
            "resolver",
            _branch_review_resolver,
            {"done": "resolved"},
            does=AGENT,
            label="resolver agent on the conflicts with the integration branch",
        ),
        step(
            "resolved",
            _branch_review_resolved,
            {"ok": "reviewer", "problem": end("conflict")},
            label="merge concluded, no markers, no commits lost",
        ),
        step(
            "reviewer",
            _branch_review_agent,
            {"done": "commit", "rate-limit": end("rate-limit"), "infra": end("infra")},
            does=AGENT,
            label="Claude Code: the refactoring pass over the branch's diff",
        ),
        step("commit", _branch_review_commit, {"done": "gate"}, label="commit"),
        step("gate", sub(GATE, enter=_branch_review_gate, leave=_leave_gate), GATE_ENDS, label="hard gate"),
    ],
    note="the refactoring changes code: it passes the gate again before it leaves the container",
)


# ── CI fix ───────────────────────────────────────────────────────────────────


def _pr_fix_findings(j: Job) -> str:
    raw = j.box.call("ci-findings")
    digest = str(raw.get("digest") or "")
    j.data.update(digest=digest, red=_list(raw.get("findings")), local=_list(raw.get("local")))
    j.result["extra"].update(digest=digest, findings=_int(raw.get("red")))
    history = [str(value) for value in j.inputs.get("history") or []]
    j.data["history"] = history
    if len(history) >= 2 and history[-1] == history[-2] == digest:
        # Decided before the checkout: no clone, no install for a round that will not run.
        j.fail("no-progress", f"Two fix rounds in a row left these red:\n{raw.get('summary') or ''}")
        return "stuck"
    return "new"


def _pr_fix_prepare(j: Job) -> str:
    return _prepare(j, branch=j.inputs["branch"], start=f"origin/{j.inputs['branch']}", services=True)


def _pr_fix_preflight(j: Job) -> str:
    problem = j.box.call("preflight").get("problem")
    if problem:
        j.fail("infra", str(problem))
        return "broken"
    # One budget for the check on the base and the local re-check.
    j.data["budget_end"] = time.monotonic() + j.config.gate_timeout_sec
    return "ok"


def _pr_fix_preexisting(j: Job) -> str:
    raw = j.box.call(
        "preexisting",
        findings=j.data["red"],
        base=str(j.inputs.get("base") or j.config.develop),
        budget_sec=max(0.0, j.data["budget_end"] - time.monotonic()),
    )
    if raw.get("timeout"):
        j.fail("timeout", "Budget spent while checking the base for the same failures.")
        return "timeout"
    if _list(raw.get("findings")):
        j.fail("preexisting", str(raw.get("summary") or ""))
        return "found"
    return "none"


def _pr_fix_agent(j: Job) -> str:
    j.data["before"] = str(j.box.call("head").get("sha") or "")
    j.data["started"] = time.monotonic()
    history = j.data["history"]
    _agent(j, "pr-fix", same_as_before=bool(history) and history[-1] == j.data["digest"])
    return "done"


def _pr_fix_commit(j: Job) -> str:
    i = j.inputs
    branch = i["branch"]
    raw = j.box.call("commit", message=f"fix({branch.split('/', 1)[-1]}): red checks round {i['round']}", base=f"origin/{branch}")
    if _int(raw.get("ahead")) == 0:
        if j.agent.get("rate_limited"):
            j.fail("rate-limit", j.output[-2000:])
            return "rate-limit"
        j.fail("empty")
        return "empty"
    j.data["fixed_at"] = time.monotonic()
    return "commits"


def _pr_fix_recheck(j: Job) -> None:
    i = j.inputs
    base = i.get("base") or j.config.develop
    j.gate = GateRun(
        base=base,
        context=f"Local re-check after fixing red CI on PR #{i['pr']} (`{i['branch']}` → `{base}`).",
        rounds=j.config.pr_fix_local_rounds,
        budget_sec=0,
        scope={"coverage": False, "specs": False, "e2e_files": []},
        budget_end=j.data["budget_end"],
        before=j.data["before"],
        round_started=j.data["started"],
        fixed_at=j.data["fixed_at"],
    )


def _pr_fix_leave(j: Job, outcome: str) -> None:
    """Pushed whatever the local re-check says: CI on the PR judges."""
    g = j.g
    _hold_workflows(j, _upstream(j))
    j.succeed(
        commits=_ahead(j, f"origin/{j.inputs['branch']}"),
        gate_ok=g.verdict.get("ok") is True,
        detail=str(g.verdict.get("kind") or ""),
        extra={**j.result["extra"], "gate": g.report()},
    )


PR_FIX = flow(
    "pr-fix",
    "CI fix round",
    [
        step(
            "ci-findings",
            _pr_fix_findings,
            {"new": "prepare", "stuck": end("no-progress")},
            label="red checks' logs and reports as findings; same as the two rounds before?",
            limit="pr_fix_rounds",
        ),
        step("prepare", _pr_fix_prepare, {"done": "preflight"}, label="clone at the PR head, install, test services up"),
        step("preflight", _pr_fix_preflight, {"ok": "preexisting", "broken": end("infra")}, label="services and tools up"),
        step(
            "preexisting",
            _pr_fix_preexisting,
            {"none": "fixer", "found": end("preexisting"), "timeout": end("timeout")},
            label="the same failures on the integration branch?",
        ),
        step("fixer", _pr_fix_agent, {"done": "commit"}, does=AGENT, label="implementer on the red checks"),
        step(
            "commit",
            _pr_fix_commit,
            {"commits": "recheck", "rate-limit": end("rate-limit"), "empty": end("empty")},
            label="commit; nothing committed: why",
        ),
        step(
            "recheck",
            sub(LOCAL_RECHECK, enter=_pr_fix_recheck, leave=_pr_fix_leave),
            {"green": end("ok"), "red": end("ok"), "timeout": end("ok"), "rate-limit": end("ok")},
            label="local re-check (pushed whatever it says)",
        ),
    ],
    note="one round per job; the round counter and its limit are the lifecycle's",
)


# ── after CI: description and live verification ──────────────────────────────


def _head_prepare(j: Job) -> str:
    return _prepare(j, branch=None, start=j.inputs["sha"])


def _head_prepare_no_install(j: Job) -> str:
    return _prepare(j, branch=None, start=j.inputs["sha"], install=False)


def _live_agent(j: Job) -> str:
    raw = _agent(j, "live-verify")
    if raw.get("rate_limited"):
        j.fail("rate-limit", j.output[-2000:])
        return "rate-limit"
    verdict = raw.get("verdict")
    detail = str(raw.get("detail") or "")
    j.succeed(verdict=verdict if isinstance(verdict, dict) else {}, detail=detail)
    return "done"


LIVE_VERIFY = flow(
    "live-verify",
    "Live verification",
    [
        step("prepare", _head_prepare, {"done": "verifier"}, label="checkout of the head, install"),
        step(
            "verifier",
            _live_agent,
            {"done": end("ok"), "rate-limit": end("rate-limit")},
            does=AGENT,
            label="Claude Code with Playwright and the project's verify skill",
        ),
    ],
    note="the supervisor posts the verdict table, uploads the screenshots and sets live-verification",
)


def _describe_agent(j: Job) -> str:
    raw = _agent(j, "pr-describe")
    if raw.get("written") is True:
        verdict = raw.get("verdict")
        j.succeed(verdict=verdict if isinstance(verdict, dict) else {})
        return "written"
    if raw.get("rate_limited"):
        j.fail("rate-limit", j.output[-2000:])
        return "rate-limit"
    j.fail("empty", "no PR description written")
    return "empty"


PR_DESCRIBE = flow(
    "pr-describe",
    "PR description",
    [
        step("prepare", _head_prepare_no_install, {"done": "describer"}, label="checkout of the head, no install"),
        step(
            "describer",
            _describe_agent,
            {"written": end("ok"), "rate-limit": end("rate-limit"), "empty": end("empty")},
            does=AGENT,
            label="Claude Code with the project's pr skill writes the PR text",
        ),
    ],
)


def _triage_prepare(j: Job) -> str:
    return _prepare(j, branch=None, start=f"origin/{j.config.develop}", install=False)


def _triage_agent(j: Job) -> str:
    raw = _agent(j, "sentry-triage")
    if raw.get("rate_limited"):
        j.fail("rate-limit", j.output[-2000:])
        return "rate-limit"
    verdict = raw.get("verdict")
    if not isinstance(verdict, dict) or verdict.get("verdict") not in ("defect", "noise"):
        j.fail("empty", "the triage agent gave no verdict")
        return "empty"
    j.succeed(verdict=verdict)
    return "done"


SENTRY_TRIAGE = flow(
    "sentry-triage",
    "Sentry triage",
    [
        step("prepare", _triage_prepare, {"done": "triager"}, label="checkout of the integration branch, no install"),
        step(
            "triager",
            _triage_agent,
            {"done": end("ok"), "rate-limit": end("rate-limit"), "empty": end("empty")},
            does=AGENT,
            label="the triager reads the scrubbed event and the code: defect or noise",
        ),
    ],
    note="the supervisor turns a defect into a fix ticket and archives noise in Sentry",
)


# ── registry ─────────────────────────────────────────────────────────────────

# By the kind of container run flows.py starts.
FLOWS: dict[str, Flow] = {
    flow_.name: flow_
    for flow_ in (IMPLEMENT, REVIEW, REVIEW_FIX, RESOLVE, SYNC, BRANCH_REVIEW, PR_FIX, LIVE_VERIFY, PR_DESCRIBE, SENTRY_TRIAGE)
}
# Flows that run as a step of another.
SUB_FLOWS: tuple[Flow, ...] = (GATE, LOCAL_RECHECK)
ALL_FLOWS: tuple[Flow, ...] = (*FLOWS.values(), *SUB_FLOWS)

# Which flows a job (model.JOB_KINDS) runs, in order; a chained step (model.CHAINS) is its own job.
JOB_FLOWS: dict[str, tuple[str, ...]] = {
    "implement-subissue": ("sync", "implement"),
    "implement-issue": ("implement", "branch-review"),
    "epic-finish": ("branch-review",),
    "resolve": ("resolve",),
    "pipeline-error-fix": ("pr-fix",),
    "fix-comments": ("review-fix",),
    "review": ("review",),
    "pr-describe": ("pr-describe",),
    "live-review": ("live-verify",),
    "sentry-triage": ("sentry-triage",),
}


def run(kind: str, box: Calls, config: Config, inputs: dict[str, Any]) -> dict[str, Any]:
    """One container run of `kind`: set the container up, run its flow, return the run's outcome."""
    j = Job(kind=kind, config=config, inputs=inputs, box=box)
    try:
        box.call("setup")
        execute(FLOWS[kind], j, project=config.project, log_path=getattr(box, "log_path", None))
    except PrimitiveError as error:
        j.result = {**j.result, "ok": False, "kind": error.kind, "detail": error.detail, "commits": 0}
    except CommandError:
        # Docker itself (the container is gone, exec failed): the job decides (a retry, needs-human).
        raise
    except Exception:
        # A bug in a step or a flow (flow.FlowError): reported like the runner's crash was.
        j.result = {**j.result, "ok": False, "kind": "crash", "detail": traceback.format_exc()[-8000:], "commits": 0}
    if j.prepare_sec:
        j.result["extra"] = {**j.result["extra"], "prepare_sec": {phase: round(sec) for phase, sec in j.prepare_sec.items()}}
    return j.result
