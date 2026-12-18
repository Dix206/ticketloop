"""The runner's primitives: the single steps a container offers, called one by one by the supervisor.

`python3 -m runner <primitive> --input <file> --output <file>`; both files under /job. The input
is the step's own JSON, the context (/job/context.json) is the container run's. The output is
JSON; container output is never trusted beyond its types on the supervisor's side.

A primitive holds no control flow beyond its single step: what happens next is the supervisor's
flow (ticketloop/jobflows.py). What must survive from one primitive to the next lives on disk:
the workspace in /vol/work, the gate's measured coverage and output numbering in /job/gate.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from runner import ci, gate, tasks, work
from runner import findings as F
from runner.agents import hit_rate_limit
from runner.checks import Checker, GateTimeout
from runner.context import Job
from runner.findings import Finding
from runner.shell import log, run

# What an agent's output contributes to the result: enough for a failure's detail.
OUTPUT_TAIL = 4000

Primitive = Callable[[Job, dict[str, Any]], dict[str, Any]]


def _findings(raw: Any) -> list[Finding]:
    return [Finding(**item) for item in raw or []]


def _dump(found: list[Finding]) -> list[dict[str, Any]]:
    return [{"app": f.app, "check": f.check, "file": f.file, "name": f.name, "message": f.message, "flaky": f.flaky} for f in found]


def _found(found: list[Finding], **extra: Any) -> dict[str, Any]:
    return {
        "findings": _dump(found),
        "digest": F.digest(found),
        "red": len(found),
        "flaky": sum(1 for f in found if f.flaky),
        **extra,
    }


# ── the gate's checker, kept across primitives ───────────────────────────────


def _state_path(job: Job, payload: dict[str, Any]) -> Path:
    return job.job_dir / "gate" / f"{payload.get('checker') or 'gate'}.state.json"


def _checker(job: Job, payload: dict[str, Any]) -> Checker:
    """The gate's checker as the step before left it: coverage measured so far, output numbering."""
    checker = Checker(
        job.work,
        job.job_dir / "gate",
        compare_ref=str(payload["compare_ref"]),
        deadline=time.monotonic() + float(payload["budget_sec"]),
    )
    path = _state_path(job, payload)
    if path.is_file():
        state = json.loads(path.read_text(encoding="utf-8"))
        checker.coverage = {
            app: {file: {int(line): int(hits) for line, hits in lines.items()} for file, lines in files.items()}
            for app, files in (state.get("coverage") or {}).items()
        }
        checker._calls = int(state.get("calls") or 0)
    return checker


def _keep(job: Job, payload: dict[str, Any], checker: Checker) -> None:
    path = _state_path(job, payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"coverage": checker.coverage, "calls": checker._calls}), encoding="utf-8")


# ── container and workspace ──────────────────────────────────────────────────


def setup(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    work.setup(
        models=job.settings.get("models") or {},
        protected=job.project.protected,
        develop=job.develop,
        git_name=str(job.settings.get("git_name") or ""),
        git_email=str(job.settings.get("git_email") or ""),
    )
    return {}


def prepare(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    took = work.prepare(
        branch=payload.get("branch"),
        start=str(payload["start"]),
        install=bool(payload.get("install", True)),
        services=bool(payload.get("services", False)),
    )
    return {"prepare_sec": took}


def commit(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """Commit everything; with `base`, also how many commits HEAD is ahead of it."""
    committed = work.commit_all(str(payload["message"]))
    base = payload.get("base")
    return {"committed": committed, "ahead": work.commits_ahead(str(base)) if base else None}


def hold_workflows(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """Changes to the workflow files out of the run's commits (work.hold_workflows), and what the agent wrote
    about a workflow change it needs (`workflow-change.md` in the job directory, as its prompt says)."""
    files, patch = work.hold_workflows(str(payload["upstream"]))
    note = job.job_dir / work.WORKFLOW_NOTE
    text = note.read_text(encoding="utf-8").strip() if note.is_file() else ""
    return {"files": files, "patch": patch[-20_000:], "note": text[-8_000:]}


def ahead(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    return {"ahead": work.commits_ahead(str(payload["base"]))}


def head(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    return {"sha": gate.head(job.work)}


def merge_base(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    return {"sha": gate.merge_base(job.work, str(payload["ref"]))}


def merge(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """Merge `ref`; on a conflict name the files, and with `abort` leave no merge in progress."""
    if work.merge(str(payload["ref"])):
        return {"merged": True, "conflicts": []}
    conflicts = work.conflicts()
    if payload.get("abort"):
        work.abort_merge()
    return {"merged": False, "conflicts": conflicts}


def merge_problem(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    return {"problem": work.merge_problem(str(payload["base"]))}


def changed(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    return {"files": gate.changed_between(job.work, str(payload["before"]))}


def diff(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    return {"diff": work.diff(str(payload["before"]))[-20_000:]}


def epic_journeys(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    return {"files": work.epic_journeys(job.develop)}


# ── agents ───────────────────────────────────────────────────────────────────


def agent(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """One agent task (tasks.py): its exit, whether a quota stopped it, and what the task read from it."""
    started = time.monotonic()
    ran = tasks.TASKS[str(payload["task"])](job, payload)
    return {
        "exit_code": ran.agent.exit_code,
        "rate_limited": hit_rate_limit(ran.agent),
        "output": ran.agent.output[-OUTPUT_TAIL:],
        "sec": round(time.monotonic() - started),
        # For the monitoring stack (ADR-0009): the supervisor reads them, the flow does not.
        "usage": ran.agent.usage,
        "transcript": ran.agent.transcript,
        **ran.extra,
    }


# ── the gate ─────────────────────────────────────────────────────────────────


def preflight(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    return {"problem": gate.preflight(job.work, clear=bool(payload.get("clear", True)))}


def autofix(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """Formatter and `eslint --fix` on the change (`files`, else everything since compare_ref), committed."""
    checker = _checker(job, payload)
    files = payload.get("files")
    try:
        checker.autofix(list(files) if files is not None else gate.changed_between(job.work, checker.compare_ref))
    except GateTimeout:
        return {"timeout": True, "steps": checker.take_steps()}
    finally:
        _keep(job, payload, checker)
    gate.commit(job.work, str(payload["commit"]))
    return {"timeout": False, "steps": checker.take_steps()}


def verify(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """The full pass over the change. Without a `scope`, the gate's own for `base` (gate.scope_for)."""
    checker = _checker(job, payload)
    raw_scope = payload.get("scope")
    if isinstance(raw_scope, dict):
        scope = gate.Scope.from_dict(raw_scope)
    else:
        scope = gate.scope_for(str(payload.get("base") or ""), tuple(payload.get("e2e_files") or ()), str(payload.get("ticket_type") or ""))
        if payload.get("tests_since"):
            # The tickets of this branch passed their own gates, diff coverage included: only the tests of what changed since run.
            scope = replace(scope, coverage=False, tests_since=str(payload["tests_since"]))
    checks = gate.Checks(checker=checker, workspace=job.work, scope=scope)
    try:
        found = checks.verify()
    except GateTimeout:
        return {"timeout": True, "steps": checker.take_steps(), "scope": scope.to_dict()}
    finally:
        _keep(job, payload, checker)
    return _found(
        found,
        timeout=False,
        steps=checker.take_steps(),
        coverage_open=sorted(checks.coverage_open),
        scope=scope.to_dict(),
        unverified=checks.unverified,
        deferred=sorted(checks.deferred),
    )


def recheck(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """The targeted pass after a fixer round: what was red, what the fixer touched."""
    checker = _checker(job, payload)
    checks = gate.Checks(
        checker=checker,
        workspace=job.work,
        scope=gate.Scope.from_dict(payload["scope"]),
        coverage_open=set(payload.get("coverage_open") or ()),
    )
    try:
        found = checks.recheck(_findings(payload.get("previous")), list(payload.get("changed") or []))
    except GateTimeout:
        return {"timeout": True, "steps": checker.take_steps()}
    finally:
        _keep(job, payload, checker)
    return _found(
        found,
        timeout=False,
        steps=checker.take_steps(),
        coverage_open=sorted(checks.coverage_open),
        unverified=checks.unverified,
        deferred=sorted(checks.deferred),
    )


def verdict(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """How the gate ends: green with flaky notes, red with what is left, or out of time."""
    found = _findings(payload.get("findings"))
    if payload.get("timeout"):
        return gate.timeout_verdict(found)
    return gate.verdict(found, stalled=bool(payload.get("stalled")), rounds=int(payload.get("rounds") or 0))


# ── CI fixes ─────────────────────────────────────────────────────────────────


def ci_findings(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """The red checks' logs and reports in /job/ci as findings, and what of them can be re-checked here."""
    red = ci.findings(job.job_dir / "ci")
    return {**_found(red), "summary": F.summary(red), "local": _dump(ci.to_local(red))}


def preexisting(job: Job, payload: dict[str, Any]) -> dict[str, Any]:
    """Run exactly the failed tests and script checks on the PR's base; what is red there too is not the PR's."""
    red = _findings(payload.get("findings"))
    project = job.project
    base = str(payload.get("base") or job.develop)
    apps = sorted({f.app for f in red if f.check == "test" and f.app in project.test_apps and f.file})
    scripts = any(project.script(f.check) is not None or f.check == "specs-coverage" for f in red)
    if not apps and not scripts:
        return {"timeout": False, "findings": [], "summary": ""}
    log(f"pr-fix: checking {base} for the same failures ({', '.join(apps) or 'scripts'})")
    deadline = time.monotonic() + float(payload["budget_sec"])
    try:
        run(["rm", "-rf", "--", str(work.DEVELOP_TREE)])
        work.git("worktree", "add", "--force", "--detach", str(work.DEVELOP_TREE), f"origin/{base}")
        work.copy_env_files(work.DEVELOP_TREE)
        work.install_dependencies(work.DEVELOP_TREE, apps)
        develop = Checker(work.DEVELOP_TREE, job.job_dir / "develop", compare_ref=f"origin/{base}", deadline=deadline)
        found = ci.preexisting(red, develop)
    except GateTimeout:
        return {"timeout": True, "findings": [], "summary": ""}
    return {"timeout": False, "findings": _dump(found), "summary": F.summary(found)}


PRIMITIVES: dict[str, Primitive] = {
    "setup": setup,
    "prepare": prepare,
    "commit": commit,
    "hold-workflows": hold_workflows,
    "ahead": ahead,
    "head": head,
    "merge-base": merge_base,
    "merge": merge,
    "merge-problem": merge_problem,
    "changed": changed,
    "diff": diff,
    "epic-journeys": epic_journeys,
    "agent": agent,
    "preflight": preflight,
    "autofix": autofix,
    "verify": verify,
    "recheck": recheck,
    "verdict": verdict,
    "ci-findings": ci_findings,
    "preexisting": preexisting,
}
