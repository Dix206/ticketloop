"""What one job does on the supervisor's side. Each function runs inside its own systemd unit.

The split: the supervisor decides *when* and talks to GitHub; what a job does in its
container is a declared flow (jobflows.py), run step by step from here, each step that needs
the workspace a runner primitive in the container (runner/: prompts, roles, checks). A job here
reads GitHub, hands the container a context.json, runs its flow, takes the commits out as a
bundle, pushes them and writes the outcome back to GitHub (labels, statuses, the marker
comment). A job that dies half-way leaves state the next tick can recover from.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ticketloop import contract, decide, evidence, jobflows, jobs, observe, pool, provenance, sandbox, segment, snapshot, workspace
from ticketloop.config import FIXER_AGENT, Config
from ticketloop.github import GitHub
from ticketloop.model import (
    BLOCKED,
    LIVE_CONTEXT,
    NEEDS_HUMAN,
    READY,
    REVIEW_CONTEXT,
    RUNNING,
    epic_key,
    issue_key,
    pr_key,
)
from ticketloop.shell import CommandError, log, run, tail

REVIEW_HEADER_FAIL = "**agent-review: red**"
REVIEW_HEADER_PASS = "**agent-review: green**"


@dataclass
class Context:
    config: Config
    github: GitHub
    run_id: str
    # Every container run of this job (its step and outcome), and what the job came to.
    runs: list[dict[str, Any]] = field(default_factory=list)
    result: str = ""
    # Every agent call of this job as it reported itself (segment.Segment.agents): for its provenance.
    agents: list[dict[str, Any]] = field(default_factory=list)
    # time.monotonic() at which systemd stops the job's unit (RuntimeMaxSec); None: no limit.
    deadline: float | None = None
    # The job's kind and the core commit it runs: for the commits' trailers.
    kind: str = ""
    core: str = ""

    def has_time_for_step(self) -> bool:
        """A chained step starts only if the unit's limit leaves it its full timeout."""
        return self.deadline is None or self.deadline - time.monotonic() >= self.config.agent_timeout_sec * 3

    def log_path(self, key: str) -> Path:
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        return self.config.logs_dir / f"{key}.{self.run_id}.log"

    def job_dir(self, key: str) -> Path:
        return self.config.runs_dir / f"{key}.{self.run_id}"


@dataclass(frozen=True)
class Outcome:
    """A container run's outcome (jobflows.run), normalised. Container output: never trusted beyond its types."""

    ok: bool
    kind: str
    detail: str
    commits: int
    gate_ok: bool
    verdict: dict[str, Any] | None
    sha: str | None
    job_dir: Path
    # gate: time table and flaky tests; pr-fix: digest of the CI findings it started from.
    extra: dict[str, Any] = field(default_factory=dict)


def _fence(text: str, limit: int = 6000) -> str:
    return "```text\n" + text[-limit:].replace("```", "'''") + "\n```"


def _settings(config: Config) -> dict[str, Any]:
    return {
        "implementer_agent": config.implementer_agent,
        "reviewer_agent": config.reviewer_agent,
        "resolver_agent": config.resolver_agent,
        "fixer_model": config.fixer_model,
        "claude_model": config.claude_model,
        "gate_rounds": config.gate_rounds,
        "gate_timeout_sec": config.gate_timeout_sec,
        "test_timeout_factor": config.test_timeout_factor,
        "pr_fix_local_rounds": config.pr_fix_local_rounds,
        "agent_timeout_sec": config.agent_timeout_sec,
        "git_name": config.git_name,
        "git_email": config.git_email,
        "gate_env": dict(config.spec.gate.env),
        "fixer_agent": FIXER_AGENT,
        "models": {
            "implementer": config.spec.models.implementer,
            "reviewer": config.spec.models.reviewer,
            "resolver": config.spec.models.resolver,
            "fixer": config.spec.models.fixer,
        },
    }


def normalise(raw: dict[str, Any] | None, *, exit_code: int, log_path: Path, job_dir: Path) -> Outcome:
    if raw is None:
        return Outcome(
            ok=False,
            kind="infra",
            detail=f"runner exited {exit_code} without a result\n{tail(log_path, 4000)}",
            commits=0,
            gate_ok=False,
            verdict=None,
            sha=None,
            job_dir=job_dir,
        )
    verdict = raw.get("verdict")
    commits = raw.get("commits")
    extra = raw.get("extra")
    return Outcome(
        ok=raw.get("ok") is True,
        kind=str(raw.get("kind") or ""),
        detail=str(raw.get("detail") or ""),
        commits=commits if isinstance(commits, int) and commits > 0 else 0,
        gate_ok=raw.get("gate_ok") is not False,
        verdict=verdict if isinstance(verdict, dict) else None,
        sha=None,
        job_dir=job_dir,
        extra=extra if isinstance(extra, dict) else {},
    )


def run_in_container(
    ctx: Context,
    *,
    kind: str,
    key: str,
    job_id: str,
    inputs: dict[str, Any],
    log_path: Path,
    take_commits: bool = True,
    ci_dir: Path | None = None,
) -> Outcome:
    """The job's step in a fresh run container of its own."""
    with sandbox.container(ctx.config, job_id) as box:
        return run_step(ctx, box, kind=kind, key=key, inputs=inputs, log_path=log_path, take_commits=take_commits, ci_dir=ci_dir)


def run_step(
    ctx: Context,
    box: sandbox.Box,
    *,
    kind: str,
    key: str,
    inputs: dict[str, Any],
    log_path: Path,
    step: str = "",
    take_commits: bool = True,
    ci_dir: Path | None = None,
) -> Outcome:
    """One container run of `kind` in `box`: its flow (jobflows.py), step by step; with take_commits, import its HEAD.

    `step` names a step besides the job's own (`sync` before `implement`): its own job
    directory, next to the job's.

    A box may run several steps of one job, one after the other (a chain, see
    docs/design.md §6.1): each step clones /vol/work afresh and
    gets its own /job. `ci_dir` (pr-fix) goes into the container as /job/ci: the red checks'
    logs and test reports.
    """
    config = ctx.config
    job_dir = ctx.job_dir(f"{key}-{step}" if step else key)
    job_dir.mkdir(parents=True, exist_ok=True)
    context_path = job_dir / "context.json"
    context_path.write_text(
        json.dumps(
            {
                "kind": kind,
                "run_id": ctx.run_id,
                "repo": config.repo,
                "develop": config.develop,
                "settings": _settings(config),
                # What the run checks and how: the project's configuration from the integration branch.
                "project": config.spec.runner_view(),
                "prompt_slots": config.prompt_slots,
                "inputs": inputs,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    started = time.monotonic()
    # Leftovers of the step before: /job is per step, /vol/work is cloned afresh by `prepare`.
    # A stale output under /job/steps would pass for this step's, should a primitive end without one.
    sandbox.exec_(box, ["find", sandbox.CONTAINER_JOB_DIR, "-mindepth", "1", "-delete"])
    sandbox.exec_(box, ["mkdir", "-p", f"{sandbox.CONTAINER_JOB_DIR}/steps"])
    sandbox.put_file(box, context_path, f"{sandbox.CONTAINER_JOB_DIR}/context.json")
    if ci_dir is not None and ci_dir.is_dir():
        sandbox.put_dir(box, ci_dir, f"{sandbox.CONTAINER_JOB_DIR}/ci")
    container_run = segment.Segment(
        box=box,
        job_dir=job_dir,
        log_path=log_path,
        deadline=time.monotonic() + config.agent_timeout_sec * 3,
        project=config.project,
        transcripts=config.spec.monitoring_transcripts,
    )
    observe.emit("segment.started", config.project, kind=kind, key=key, run_id=ctx.run_id)
    raw = jobflows.run(kind, container_run, config, inputs)
    sandbox.collect(box, job_dir)
    outcome = normalise(raw, exit_code=0, log_path=log_path, job_dir=job_dir)
    if take_commits and outcome.commits > 0:
        sha = workspace.import_head(config, box, trailers=provenance_trailers(ctx, kind, container_run.agents))
        outcome = Outcome(**{**outcome.__dict__, "sha": sha})
    ctx.runs.append({"step": step or kind, "ok": outcome.ok, "kind": outcome.kind})
    ctx.agents.extend(container_run.agents)
    observe.emit(
        "segment.ended",
        config.project,
        kind=kind,
        key=key,
        run_id=ctx.run_id,
        ok=outcome.ok,
        outcome="ok" if outcome.ok else outcome.kind,
        seconds=time.monotonic() - started,
    )
    return outcome


def provenance_trailers(ctx: Context, kind: str, agents: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """What every commit of a container run says about where it came from (workspace.add_trailers)."""
    trailers = [(workspace.TRAILER_RUN, ctx.run_id), ("Ticketloop-Job", ctx.kind or kind)]
    seen = []
    for usage in agents:
        role, model = str(usage.get("role") or "?"), str(usage.get("model") or "?")
        if (role, model) not in seen:
            seen.append((role, model))
    trailers += [("Ticketloop-Agent", f"{role} {model}") for role, model in seen]
    if ctx.core:
        trailers.append(("Ticketloop-Core", ctx.core[:12]))
    return trailers


def _run(ctx: Context, box: sandbox.Box | None, *, job_id: str, step: str, **kw: Any) -> Outcome:
    """A step in `box` when chained to the job's own (as `step`), else in a container of its own."""
    if box is None:
        return run_in_container(ctx, job_id=job_id, **kw)
    return run_step(ctx, box, step=step, **kw)


def _continue(ctx: Context, after: str, read: Callable[[], Any], then: Callable[[], None]) -> None:
    """Run the step chained to `after` in the job's container, if decide() would start exactly it next.

    `read` reads the target afresh (snapshot.pull_request / snapshot.epic), `then` runs the step.
    A chain is only a shortcut: whatever stops it here, the next tick starts
    the step on its own, in a fresh container.

    Unlike a job on its own, a CommandError (container, infrastructure) in the chained step does
    not end in needs-human: the step gets one more try as a job of its own, and only a failure
    there parks the target. The step must not count that try against its limit (review_fix
    gives its round back; live verification counts attempts per head, capped at two).
    """
    if not ctx.has_time_for_step():
        log(f"no time left for the step after {after}; the next tick starts it")
        return
    try:
        action = decide.next_step(after, read(), ctx.config, now=time.time())
    except Exception as error:  # noqa: BLE001 - the next tick reads the target again
        log(f"step after {after} not chained: {error!r}")
        return
    if action is None:
        return
    first = ctx.result
    try:
        then()
    except CommandError as error:
        # Container or infrastructure: never retried in this container.
        log(f"chained {action.kind} failed: {error}")
        ctx.result = f"⚠️ {action.kind} aborted, runs again"
    if first:
        ctx.result = f"{first} → {ctx.result}"


def _parse(config: Config, body: str) -> contract.TicketContract:
    return contract.parse_ticket(body, config.spec.contract, config.spec.ticket_types)


def _ticket_of(
    config: Config, github: GitHub, number: int
) -> tuple[dict[str, Any], contract.TicketContract, str | None, dict[str, Any] | None]:
    raw = github.issue(number)
    parsed = _parse(config, raw.get("body") or "")
    parent = github.parent(number)
    epic = github.issue(parent["number"]) if parent else None
    epic_branch = contract.parse_epic_branch(epic.get("body") or "") if epic else None
    return raw, parsed, epic_branch, epic


# ── implement ────────────────────────────────────────────────────────────────


def implement(ctx: Context, number: int) -> None:
    config, github = ctx.config, ctx.github
    raw, parsed, epic_branch, epic = _ticket_of(config, github, number)
    base = epic_branch or config.develop
    branch = contract.task_branch(number, raw["title"], parsed.type, epic_branch)
    key = issue_key(number)
    job_id = f"implement.{key}"
    log_path = ctx.log_path(key)
    _, issue_state = github.read_marker(number)

    github.remove_label(number, READY)
    github.add_labels(number, RUNNING)
    github.comment(
        number,
        f"🤖 Run `{ctx.run_id}` started: unit `{jobs.unit_prefix(config.project)}{job_id}`, container `{sandbox.container_name(config, job_id)}`, "
        f"branch `{branch}` (base `{base}`), log `{log_path}`.",
    )

    outcome: Outcome | None = None
    try:
        workspace.fetch(config)
        if epic_branch:
            workspace.ensure_branch(config, github, epic_branch, from_ref=config.develop)

        inputs = {
            "issue": number,
            "title": raw["title"],
            "body": raw.get("body") or "",
            "type": parsed.type,
            "reqs": list(parsed.reqs),
            "e2e_reqs": list(parsed.e2e_reqs),
            "criteria": list(parsed.criteria),
            "branch": branch,
            "base": base,
            "epic_branch": epic_branch,
            "epic_number": epic["number"] if epic else None,
            "epic_body": (epic.get("body") or "") if epic else "",
        }

        def attempt_in_container() -> Outcome:
            # A chain: sync (a git merge, no agent) and implement share one container. Every
            # attempt syncs: a retry after the container failed to start would otherwise branch
            # off an epic without develop. A second sync after a pushed one merges nothing.
            with sandbox.container(config, job_id) as box:
                if epic_branch:
                    _sync_with_develop(ctx, box, epic_branch)
                return run_step(ctx, box, kind="implement", key=key, inputs=inputs, log_path=log_path)

        for attempt in range(config.infra_retries + 1):
            # Infrastructure: restart the run in a fresh container, do not re-prompt.
            try:
                outcome = attempt_in_container()
            except CommandError as error:
                outcome = normalise(
                    {"ok": False, "kind": "infra", "detail": str(error)}, exit_code=1, log_path=log_path, job_dir=ctx.job_dir(key)
                )
            if outcome.kind != "infra":
                break
            log(f"infra failure on attempt {attempt + 1}: {outcome.detail[:300]}")

        assert outcome is not None
        if outcome.kind == "rate-limit":
            _pause_for_rate_limit(ctx, number, outcome=outcome, log_path=log_path)
            return
        if not outcome.ok:
            _block(ctx, number, outcome=outcome, log_path=log_path, branch=branch)
            return

        assert outcome.sha is not None
        workspace.push(config, outcome.sha, branch, force=True)
        pr = github.find_pull_request(head=branch, base=base) or github.create_pull_request(
            head=branch,
            base=base,
            title=f"{raw['title']} (#{number})",
            body=_pr_body(number, parsed, ctx.run_id),
        )
        github.write_marker(pr, {"run_id": ctx.run_id, "restarts": issue_state.get("restarts", 0)})
        if epic_branch and config.spec.sub_pr_merge == "auto-merge":
            # Strategy `merge.sub_pr: supervisor` merges in the tick instead (decide: merge-sub-pr).
            github.merge(pr, method="squash", auto=True)
        github.remove_label(number, RUNNING)
        ctx.result = f"✅ gate green, PR #{pr} into `{base}`"
        _note_flaky(github, pr, outcome)
    except Exception as error:
        _block(
            ctx,
            number,
            outcome=normalise(
                {"ok": False, "kind": "crash", "detail": repr(error)}, exit_code=1, log_path=log_path, job_dir=ctx.job_dir(key)
            ),
            log_path=log_path,
            branch=branch,
        )
        raise


def _note_flaky(github: GitHub, pr: int, outcome: Outcome) -> None:
    """Gate green with flaky tests left: say so on the PR, where CI judges them again."""
    raw_gate = outcome.extra.get("gate")
    gate = raw_gate if isinstance(raw_gate, dict) else {}
    flaky = [str(key) for key in gate.get("flaky") or []]
    if flaky:
        listing = "\n".join(f"- `{key}`" for key in flaky[:30])
        github.comment(
            pr,
            "⚠️ Hard gate green, but these tests are flaky: red in the run, green when re-run unchanged, "
            f"and the fixer could not make them stable.\n\n{listing}",
        )


def _pr_body(number: int, parsed: contract.TicketContract, run_id: str) -> str:
    if parsed.criteria:
        listing = "Acceptance criteria:\n" + "\n".join(f"- {criterion}" for criterion in parsed.criteria)
    else:
        reqs = "\n".join(f"- `{req}`" for req in parsed.reqs) or "- (none)"
        e2e = "".join(f"\n- `{req}` (proven by the epic's journey)" for req in parsed.e2e_reqs)
        listing = f"REQ-IDs:\n{reqs}{e2e}"
    return f"Closes #{number}\n\nType: `{parsed.type}`\n\n{listing}\n\nRun: `{run_id}` (ticketloop)"


def _sync_with_develop(ctx: Context, box: sandbox.Box, epic_branch: str) -> None:
    """Merge develop into the epic before a ticket branches off. Conflicts are left to the epic end."""
    try:
        if not _merge_develop_into(ctx, box, epic_branch):
            log(f"{ctx.config.develop} → {epic_branch}: conflict, sync skipped")
    except CommandError as error:
        log(f"sync {epic_branch} skipped: {error}")


def _merge_develop_into(ctx: Context, box: sandbox.Box, epic_branch: str) -> bool:
    """Merge develop into the protected epic branch and push it. False on a conflict, nothing pushed.

    The push updates the trusted clone, which `box` sees as /mirror: a step after it in the same
    box starts from the merged branch."""
    config = ctx.config
    key = f"sync-{epic_branch.replace('/', '-')}"
    workspace.fetch(config)
    outcome = run_step(ctx, box, kind="sync", key=key, inputs={"branch": epic_branch}, log_path=ctx.log_path(key), step="sync")
    if outcome.kind == "conflict":
        return False
    if not outcome.ok:
        raise CommandError(["runner", "sync"], 1, outcome.detail)
    if outcome.sha is not None:
        workspace.push_protected(config, outcome.sha, epic_branch, ctx.github, f"{config.develop} merged")
        workspace.fetch(config)
    return True


def _pause_for_rate_limit(ctx: Context, number: int, *, outcome: Outcome, log_path: Path) -> None:
    """Model quota exhausted: not the ticket's fault. Back to the queue, pulled again after a pause."""
    github = ctx.github
    retry_after = int(time.time()) + ctx.config.rate_limit_pause_sec
    if ctx.config.core_state_dir is not None:
        # The quota is the model's, not the ticket's: no project starts a job that needs it meanwhile.
        pool.pause(ctx.config.core_state_dir, pool.models_of("implement", ctx.config), seconds=ctx.config.rate_limit_pause_sec)
    github.update_marker(number, retry_after=retry_after)
    github.remove_label(number, RUNNING)
    github.add_labels(number, READY)
    ctx.result = "⏸️ model quota exhausted"
    github.comment(
        number,
        f"⏸️ Run `{ctx.run_id}`: model quota exhausted, not the ticket's fault. Next attempt no earlier than "
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(retry_after))}. Log: `{log_path}`\n\n{_fence(outcome.detail, 1500)}",
    )


def _block(ctx: Context, number: int, *, outcome: Outcome, log_path: Path, branch: str) -> None:
    """Postmortem. The blocked run's state is pushed when the runner left commits worth looking at."""
    github = ctx.github
    pushed = ""
    if outcome.sha is not None:
        try:
            workspace.push(ctx.config, outcome.sha, branch, force=True)
            pushed = f" The state is on `{branch}` for a look."
        except CommandError:
            pass
    github.remove_label(number, RUNNING)
    github.add_labels(number, BLOCKED)
    ctx.result = f"🛑 blocked (`{outcome.kind}`)"
    github.comment(
        number,
        f"🛑 **Postmortem** run `{ctx.run_id}`: self-repair exhausted (`{outcome.kind}`).{pushed} "
        "Every step with its time and the agents' transcripts: the run's trace (Grafana › ticketloop · History › Recent jobs).\n\n"
        f"Log on the agent server: `{log_path}` (output: `{outcome.job_dir}`)\n\n{_fence(outcome.detail)}\n\n"
        f"It continues once a human removes `{BLOCKED}` and sets `{READY}`.",
    )


# ── review ───────────────────────────────────────────────────────────────────


def _review_subject(config: Config, github: GitHub, issue: int | None) -> tuple[str, str, str]:
    """Ticket type, what it claims (REQ-IDs; nothing extra for acceptance criteria, they are in
    the issue text) and the issue text for the reviewer; unknown types are judged as `impl`.

    An impl ticket's journey-proven scenarios are named apart: the reviewer checks they are
    implemented but demands no test. A journey ticket is judged against the epic's journey
    list, so the reviewer gets it with the issue text.
    """
    if issue is None:
        return "impl", "(see the issue)", "(no issue found for the branch)"
    raw_issue = github.issue(issue)
    issue_text = f"{raw_issue.get('title', '')}\n\n{raw_issue.get('body') or ''}"
    try:
        parsed = _parse(config, raw_issue.get("body") or "")
    except contract.ContractError:
        return "impl", "(see the issue)", issue_text
    reqs = ", ".join(parsed.reqs)
    if parsed.e2e_reqs:
        reqs += f"{'. ' if reqs else ''}Proven by the epic's journey, implement only: {', '.join(parsed.e2e_reqs)}"
    if parsed.type == "journey":
        parent = github.parent(issue)
        journeys = contract.section(github.issue(parent["number"]).get("body") or "", "Journeys") if parent else ""
        issue_text += f"\n\n## The epic's journey list\n\n{journeys or '(none found)'}"
    return parsed.type, reqs or "(see the issue)", issue_text


def review(ctx: Context, number: int) -> None:
    """The review, and on a red verdict with rounds left the fix, in one container: the reviewer runs first."""
    with sandbox.container(ctx.config, f"review.{pr_key(number)}") as box:
        _review(ctx, number, box)
        _continue(
            ctx,
            "review",
            lambda: snapshot.pull_request(ctx.github, ctx.config, number),
            lambda: review_fix(ctx, number, box=box),
        )


def _review(ctx: Context, number: int, box: sandbox.Box) -> None:
    config, github = ctx.config, ctx.github
    pr = github.pull_request(number)
    sha, head, base = pr["head"]["sha"], pr["head"]["ref"], pr["base"]["ref"]
    issue = contract.issue_number_of_branch(head)
    key = f"review-{pr_key(number)}"
    log_path = ctx.log_path(key)
    github.set_status(sha, context=REVIEW_CONTEXT, state="pending", description="Reviewer running")

    # The container has no GitHub access: everything the reviewer reads from GitHub is in its prompt.
    ticket_type, claims, issue_text = _review_subject(config, github, issue)

    workspace.fetch(config)
    outcome = run_step(
        ctx,
        box,
        kind="review",
        key=key,
        inputs={
            "pr": number,
            "head": head,
            "sha": sha,
            "base": base,
            "issue": issue,
            "type": ticket_type,
            "claims": claims,
            "issue_text": issue_text,
            "pr_text": f"{pr.get('title', '')}\n\n{pr.get('body') or ''}",
        },
        log_path=log_path,
        take_commits=False,
    )
    verdict = outcome.verdict
    if verdict is None or verdict.get("verdict") not in ("pass", "fail"):
        github.set_status(sha, context=REVIEW_CONTEXT, state="error", description="Reviewer gave no verdict")
        github.add_labels(number, NEEDS_HUMAN)
        github.comment(number, f"⚠️ The reviewer gave no usable verdict twice. Log: `{log_path}`")
        ctx.result = "⚠️ no verdict"
        return

    findings = [f for f in verdict.get("findings") or [] if isinstance(f, dict) and f.get("path") and f.get("body")]
    if verdict["verdict"] == "pass":
        passed = "Every REQ scenario proven" if config.spec.contract == contract.REQ_IDS else "Every acceptance criterion met"
        github.set_status(sha, context=REVIEW_CONTEXT, state="success", description=passed)
        github.post_review(number, sha=sha, body=f"{REVIEW_HEADER_PASS}\n\n{verdict.get('summary', '')}", comments=[])
        ctx.result = f"✅ green (PR #{number})"
        if base == config.develop:
            # Into develop the verdict belongs to the ticket: branch-review and CI fixes after it
            # are not judged again (decide._decide_standalone).
            github.update_marker(number, review="pass")
        return

    comments = [{"path": str(f["path"]), "line": _line(f.get("line")), "side": "RIGHT", "body": str(f["body"])} for f in findings]
    github.post_review(number, sha=sha, body=f"{REVIEW_HEADER_FAIL}\n\n{verdict.get('summary', '')}", comments=comments)
    github.set_status(sha, context=REVIEW_CONTEXT, state="failure", description=f"{len(findings)} findings")
    ctx.result = f"❌ red, {len(findings)} findings (PR #{number})"


def _line(value: Any) -> int:
    try:
        return max(1, int(value or 1))
    except (TypeError, ValueError):
        return 1


def _latest_findings(github: GitHub, number: int) -> str:
    reviews = github.api(f"repos/{{repo}}/pulls/{number}/reviews?per_page=100", paginate=True) or []
    failed = [r for r in reviews if (r.get("body") or "").startswith(REVIEW_HEADER_FAIL)]
    if not failed:
        return "(no findings recorded)"
    latest = failed[-1]
    comments = github.api(f"repos/{{repo}}/pulls/{number}/reviews/{latest['id']}/comments?per_page=100") or []
    lines = [latest.get("body", "")]
    lines += [f"- `{c.get('path')}:{c.get('line') or c.get('original_line')}`: {c.get('body')}" for c in comments]
    return "\n".join(lines)


def _claims_of(config: Config, github: GitHub, issue: int | None) -> str:
    """The REQ-IDs a ticket claims (req-ids); acceptance criteria travel with the findings' issue."""
    if issue is None:
        return ""
    return ", ".join(_parse(config, github.issue(issue).get("body") or "").scenarios)


# ── review-fix ───────────────────────────────────────────────────────────────


def review_fix(ctx: Context, number: int, *, box: sandbox.Box | None = None) -> None:
    """`box`: the container of the review before it (a chain), else one of its own."""
    config, github = ctx.config, ctx.github
    state = github.read_marker(number)[1]
    rounds = state.get("review_rounds", 0)
    # Counted before the run: a job killed from outside still used its round.
    github.update_marker(number, review_rounds=rounds + 1)
    pr = github.pull_request(number)
    head, base = pr["head"]["ref"], pr["base"]["ref"]
    issue = contract.issue_number_of_branch(head)
    key = pr_key(number)
    log_path = ctx.log_path(f"review-fix-{key}")

    workspace.fetch(config)
    try:
        outcome = _run(
            ctx,
            box,
            job_id=f"review-fix.{key}",
            step="review-fix",
            kind="review-fix",
            key=f"review-fix-{key}",
            inputs={
                "pr": number,
                "issue": issue,
                "head": head,
                "base": base,
                "claims": _claims_of(config, github, issue),
                "findings": _latest_findings(github, number),
            },
            log_path=log_path,
        )
    except CommandError:
        # Container or infrastructure, nothing was fixed: the round is not used up. Otherwise two
        # such failures in a chain would end in needs-human "red after 2 review fixes".
        github.update_marker(number, review_rounds=rounds)
        raise
    if not outcome.ok:
        github.add_labels(number, NEEDS_HUMAN)
        github.comment(
            number,
            f"🛑 Review fix: hard gate red (`{outcome.kind}`). Log: `{log_path}`\n\n{_fence(outcome.detail)}",
        )
        ctx.result = f"🛑 gate red (`{outcome.kind}`)"
        if issue is not None:
            github.add_labels(issue, BLOCKED)
        return
    if outcome.sha is not None:
        workspace.push(config, outcome.sha, head)
    ctx.result = "✅ findings addressed, review runs again"


# ── resolve ──────────────────────────────────────────────────────────────────


def resolve(ctx: Context, number: int) -> None:
    config, github = ctx.config, ctx.github
    state = github.read_marker(number)[1]
    attempt = state.get("resolver_attempts", 0) + 1
    github.update_marker(number, resolver_attempts=attempt)
    pr = github.pull_request(number)
    head, base = pr["head"]["ref"], pr["base"]["ref"]
    key = pr_key(number)
    log_path = ctx.log_path(f"resolve-{key}")

    workspace.fetch(config)
    outcome = run_in_container(
        ctx,
        kind="resolve",
        key=f"resolve-{key}",
        job_id=f"resolve.{key}",
        inputs={"pr": number, "issue": contract.issue_number_of_branch(head), "head": head, "base": base},
        log_path=log_path,
    )
    if outcome.kind == "unresolved":
        github.comment(number, f"⚠️ Resolver attempt {attempt}: {outcome.detail}. Log: `{log_path}`")
        ctx.result = f"⚠️ attempt {attempt} not resolved"
        return
    if not outcome.ok:
        github.comment(number, f"⚠️ Resolver attempt {attempt}: gate red (`{outcome.kind}`).\n\n{_fence(outcome.detail)}")
        ctx.result = f"⚠️ attempt {attempt}: gate red (`{outcome.kind}`)"
        return
    if outcome.sha is not None:
        workspace.push(config, outcome.sha, head)
    if base == config.develop:
        # A resolved conflict can change what the ticket does: judged again, unlike CI fixes.
        github.update_marker(number, review=None)
    ctx.result = f"🔀 conflict with `{base}` resolved (attempt {attempt})"


# ── epic end ─────────────────────────────────────────────────────────────────


def _epic(github: GitHub, number: int) -> tuple[dict[str, Any], str]:
    raw = github.issue(number)
    return raw, contract.parse_epic_branch(raw.get("body") or "")


def _epic_pr(github: GitHub, number: int, branch: str, develop: str) -> int:
    """The epic's PR into develop: from the marker, else found by its branch."""
    pr = github.read_marker(number)[1].get("pr") or github.find_pull_request(head=branch, base=develop)
    if pr is None:
        raise CommandError(["epic-pr", str(number)], 1, f"epic #{number} has no PR from `{branch}` into `{develop}`")
    return int(pr)


def epic_finish(ctx: Context, number: int) -> None:
    config, github = ctx.config, ctx.github
    raw, branch = _epic(github, number)
    state = github.read_marker(number)[1]
    github.update_marker(number, finish_attempts=state.get("finish_attempts", 0) + 1)
    slug = branch.removeprefix("epic/")
    key = epic_key(number)
    log_path = ctx.log_path(f"epic-finish-{key}")

    workspace.fetch(config)
    outcome = run_in_container(
        ctx,
        kind="branch-review",
        key=f"epic-finish-{key}",
        job_id=f"epic-finish.{key}",
        inputs={"branch": branch, "subject": f"epic #{number}", "slug": slug},
        log_path=log_path,
    )
    if outcome.kind == "conflict":
        github.add_labels(number, NEEDS_HUMAN)
        github.comment(number, f"🛑 `{config.develop}` does not merge into `{branch}` without conflicts.")
        ctx.result = f"🛑 conflict with `{config.develop}`"
        return
    if not outcome.ok:
        raise CommandError(["runner", "epic-finish"], 1, f"{outcome.kind}: {outcome.detail}")
    if outcome.sha is not None:
        workspace.push_protected(config, outcome.sha, branch, github, "branch-review")

    subs = github.sub_issues(number)
    heading = "Journeys" if config.spec.contract == contract.REQ_IDS else "Live verification"
    body = (
        f"Epic #{number}\n\n"
        + "\n".join(f"- #{sub['number']} {sub.get('title', '')}" for sub in subs)
        + f"\n\n## {heading}\n\n{contract.epic_plan(raw.get('body') or '', config.spec.contract) or '(none)'}\n\n"
        "No auto-merge: a human merges after green CI, the description and the live verification."
    )
    pr = github.find_pull_request(head=branch, base=config.develop) or github.create_pull_request(
        head=branch, base=config.develop, title=raw["title"], body=body
    )
    github.update_marker(number, pr=pr, fix_rounds=[], live={})
    ctx.result = f"📦 PR #{pr} into `{config.develop}` open"


def _collect_ci(github: GitHub, pr: int, red: list[str], ci_dir: Path) -> None:
    """For the pr-fix job: per red check its failed-step log, per run its test-report artifacts.

    Laid out as runner/ci.py reads it. The container has no GitHub access.
    """
    ci_dir.mkdir(parents=True, exist_ok=True)
    links = github.check_links(pr)
    checks: list[dict[str, Any]] = []
    runs: set[str] = set()
    for name in red:
        entry: dict[str, Any] = {"name": name}
        match = re.search(r"/actions/runs/(\d+)/job/(\d+)", links.get(name, ""))
        if match:
            run_id, job_id = match.groups()
            (ci_dir / "logs").mkdir(exist_ok=True)
            (ci_dir / "logs" / f"{job_id}.log").write_text(github.failed_log(run_id, job_id)[-2_000_000:], encoding="utf-8")
            entry.update(run_id=int(run_id), job_id=int(job_id), log=f"logs/{job_id}.log")
            runs.add(run_id)
        checks.append(entry)
    for run_id in sorted(runs):
        github.download_test_reports(run_id, ci_dir / "artifacts" / run_id)
    (ci_dir / "checks.json").write_text(json.dumps(checks, indent=2), encoding="utf-8")


def _fix_pull_request(
    ctx: Context,
    *,
    owner: int,
    pr: int,
    branch: str,
    red: list[str],
    job_key: str,
    protected: bool,
    humans: list[int],
) -> None:
    """One CI fix round on a PR into develop (the epic PR, or a standalone ticket's PR).

    `owner` keeps the round counter (the epic issue, or the PR itself); `humans` get
    `needs-human` when the job finds no progress or a failure develop has too.
    """
    config, github = ctx.config, ctx.github
    state = github.read_marker(owner)[1]
    rounds = [*state.get("fix_rounds", []), {"red": red}]
    github.update_marker(owner, fix_rounds=rounds)
    history = [entry["digest"] for entry in rounds[:-1] if isinstance(entry, dict) and entry.get("digest")]
    previous_diff = ""
    if state.get("last_fix_range"):
        previous_diff = run(["git", "-C", str(config.repo_dir), "diff", state["last_fix_range"]], check=False).stdout[-20_000:]

    key = f"pr-fix-{job_key}"
    log_path = ctx.log_path(key)
    _collect_ci(github, pr, red, ctx.job_dir(key) / "ci")
    workspace.fetch(config)
    before = workspace.rev(config, f"origin/{branch}")
    outcome = run_in_container(
        ctx,
        kind="pr-fix",
        key=key,
        job_id=f"{'epic-fix' if protected else 'pr-fix'}.{job_key}",
        inputs={
            "pr": pr,
            "branch": branch,
            "base": config.develop,
            "round": len(rounds),
            "red": red,
            "history": history,
            "previous_diff": previous_diff,
        },
        log_path=log_path,
        ci_dir=ctx.job_dir(key) / "ci",
    )
    if outcome.extra.get("digest"):
        rounds[-1] = {**rounds[-1], "digest": str(outcome.extra["digest"])}
        github.update_marker(owner, fix_rounds=rounds)

    if outcome.kind in ("no-progress", "preexisting"):
        reason = (
            "Two fix rounds in a row left the same findings."
            if outcome.kind == "no-progress"
            else f"Pre-existing: these findings are red on `{config.develop}` too and do not belong in this PR."
        )
        for number in humans:
            github.add_labels(number, NEEDS_HUMAN)
        github.comment(owner, f"🙋 `{NEEDS_HUMAN}`: {reason} Log: `{log_path}`\n\n{_fence(outcome.detail)}")
        ctx.result = f"🙋 round {len(rounds)}: {'no progress' if outcome.kind == 'no-progress' else 'pre-existing'}"
        return
    if outcome.kind == "empty" or (outcome.ok and outcome.sha is None):
        ctx.result = f"⚠️ round {len(rounds)} ({', '.join(red)}) changed nothing"
        return
    if not outcome.ok:
        raise CommandError(["runner", "pr-fix"], 1, f"{outcome.kind}: {outcome.detail}")
    assert outcome.sha is not None
    if protected:
        workspace.push_protected(config, outcome.sha, branch, github, f"fix round {len(rounds)}")
    else:
        workspace.push(config, outcome.sha, branch)
    github.update_marker(owner, last_fix_range=f"{before}..{outcome.sha}")
    local = "green" if outcome.gate_ok else f"red (`{outcome.detail}`)"
    ctx.result = (
        f"🔧 round {len(rounds)} pushed: {outcome.extra.get('findings', '?')} findings from {', '.join(red)}, local re-check {local}"
    )


def epic_fix(ctx: Context, number: int, red: list[str]) -> None:
    config, github = ctx.config, ctx.github
    _, branch = _epic(github, number)
    pr = _epic_pr(github, number, branch, config.develop)
    _fix_pull_request(ctx, owner=number, pr=pr, branch=branch, red=red, job_key=epic_key(number), protected=True, humans=[number, pr])


# ── standalone ticket into develop ───────────────────────────────────────────


def pr_finish(ctx: Context, number: int) -> None:
    """After a green review: merge develop in and run the branch-review refactoring, once."""
    config, github = ctx.config, ctx.github
    state = github.read_marker(number)[1]
    github.update_marker(number, finish_attempts=state.get("finish_attempts", 0) + 1)
    head = github.pull_request(number)["head"]["ref"]
    issue = contract.issue_number_of_branch(head)
    key = pr_key(number)
    log_path = ctx.log_path(f"pr-finish-{key}")

    workspace.fetch(config)
    outcome = run_in_container(
        ctx,
        kind="branch-review",
        key=f"pr-finish-{key}",
        job_id=f"pr-finish.{key}",
        inputs={
            "branch": head,
            "subject": f"ticket #{issue}" if issue is not None else f"PR #{number}",
            "slug": head.split("/", 1)[-1],
        },
        log_path=log_path,
    )
    if outcome.kind == "conflict":
        for target in (number, issue):
            if target is not None:
                github.add_labels(target, NEEDS_HUMAN)
        github.comment(number, f"🛑 `{config.develop}` does not merge into `{head}` without conflicts.")
        ctx.result = f"🛑 conflict with `{config.develop}`"
        return
    if not outcome.ok:
        raise CommandError(["runner", "branch-review"], 1, f"{outcome.kind}: {outcome.detail}")
    if outcome.sha is not None:
        workspace.push(config, outcome.sha, head)
    github.update_marker(number, finished=True)
    ctx.result = f"🧹 `{config.develop}` merged, refactored"


def pr_fix(ctx: Context, number: int, red: list[str]) -> None:
    head = ctx.github.pull_request(number)["head"]["ref"]
    issue = contract.issue_number_of_branch(head)
    _fix_pull_request(
        ctx,
        owner=number,
        pr=number,
        branch=head,
        red=red,
        job_key=pr_key(number),
        protected=False,
        humans=[number, *([issue] if issue is not None else [])],
    )


def epic_sync(ctx: Context, number: int) -> None:
    """The epic PR fell behind develop (strict ruleset): merge develop in, so CI and live run anew."""
    github, develop = ctx.github, ctx.config.develop
    _, branch = _epic(github, number)
    with sandbox.container(ctx.config, f"epic-sync.{epic_key(number)}") as box:
        merged = _merge_develop_into(ctx, box, branch)
    if not merged:
        github.add_labels(number, NEEDS_HUMAN)
        github.comment(number, f"🛑 `{develop}` moved on and does not merge into `{branch}` without conflicts.")
        ctx.result = f"🛑 conflict with `{develop}`"
        return
    ctx.result = f"🔄 `{develop}` merged, CI and live verification run again"


def _deliverables_of_subs(config: Config, github: GitHub, epic: int) -> list[str]:
    """What the epic's tickets had to deliver: their scenarios, or their criteria prefixed with the ticket."""
    items: list[str] = []
    for sub in github.sub_issues(epic):
        try:
            parsed = _parse(config, sub.get("body") or "")
        except contract.ContractError:
            continue
        items += list(parsed.scenarios) or [f"#{sub['number']}: {criterion}" for criterion in parsed.criteria]
    return items


def _deliverable_lines(config: Config, items: list[str]) -> str:
    if config.spec.contract == contract.REQ_IDS:
        return "\n".join(f"- `{item}`" for item in dict.fromkeys(items)) or "- (no REQ-IDs)"
    return "\n".join(f"- {item}" for item in dict.fromkeys(items)) or "- (none)"


def _checks_lines(checks: dict[str, str]) -> str:
    return "\n".join(f"- {name}: {conclusion}" for name, conclusion in sorted(checks.items())) or "- (none)"


def _describe(
    ctx: Context,
    box: sandbox.Box,
    *,
    marker_number: int,
    pr_number: int,
    subject: str,
    key: str,
    deliverables: list[str],
    owner: int,
    epic: bool = False,
) -> None:
    """Have the `pr` skill write the PR text once CI is green; the issue link line stays on top."""
    config, github = ctx.config, ctx.github
    pr = github.pull_request(pr_number)
    sha = pr["head"]["sha"]
    log_path = ctx.log_path(f"describe-{key}")
    workspace.fetch(config)
    outcome = run_step(
        ctx,
        box,
        kind="pr-describe",
        key=f"describe-{key}-{sha[:8]}",
        inputs={
            "subject": subject,
            "branch": pr["head"]["ref"],
            "sha": sha,
            "pr": pr_number,
            "deliverables": _deliverable_lines(config, deliverables),
            "checks": _checks_lines(github.pr_checks(pr_number)),
        },
        log_path=log_path,
        take_commits=False,
    )
    if not outcome.ok:
        raise CommandError(["runner", "pr-describe"], 1, f"{outcome.kind}: {outcome.detail}")
    text = (outcome.job_dir / "pr-body.md").read_text(encoding="utf-8").strip()
    lines = (pr.get("body") or "").splitlines()
    head = lines[0] if lines and re.match(r"(Closes|Epic) #\d+", lines[0]) else ""
    # The provenance block survives the new description (provenance.py).
    block = provenance.block_for(github, owner, grafana_url=config.grafana_url, epic=epic)
    github.set_pull_request_body(pr_number, provenance.with_block(f"{head}\n\n{text}\n".lstrip(), block))
    github.update_marker(marker_number, described=True)
    recommendation = str((outcome.verdict or {}).get("recommendation", ""))
    ctx.result = f"📝 written, recommendation `{recommendation or 'unknown'}`"


def epic_describe(ctx: Context, number: int) -> None:
    """The description, then the live verification in the same container (describe judges nothing of it)."""
    github = ctx.github
    _, branch = _epic(github, number)
    pr_number = _epic_pr(github, number, branch, ctx.config.develop)
    with sandbox.container(ctx.config, f"epic-describe.{epic_key(number)}") as box:
        _epic_describe(ctx, box, number, pr_number)
        _continue(
            ctx,
            "epic-describe",
            lambda: snapshot.epic(github, ctx.config, number),
            lambda: live_verify(ctx, number, box=box),
        )


def _epic_describe(ctx: Context, box: sandbox.Box, number: int, pr_number: int) -> None:
    github = ctx.github
    _describe(
        ctx,
        box,
        marker_number=number,
        pr_number=pr_number,
        epic=True,
        subject=f"epic #{number}",
        key=epic_key(number),
        deliverables=_deliverables_of_subs(ctx.config, github, number),
        owner=number,
    )


def _ticket_deliverables(config: Config, github: GitHub, issue: int | None) -> tuple[list[str], str]:
    """What the ticket behind a standalone PR had to deliver, and its body."""
    if issue is None:
        return [], ""
    body = github.issue(issue).get("body") or ""
    try:
        return list(_parse(config, body).deliverables), body
    except contract.ContractError:
        return [], body


def pr_describe(ctx: Context, number: int) -> None:
    """The description, then the live verification in the same container (describe judges nothing of it)."""
    with sandbox.container(ctx.config, f"pr-describe.{pr_key(number)}") as box:
        _pr_describe(ctx, box, number)
        _continue(
            ctx,
            "pr-describe",
            lambda: snapshot.pull_request(ctx.github, ctx.config, number),
            lambda: pr_live_verify(ctx, number, box=box),
        )


def _pr_describe(ctx: Context, box: sandbox.Box, number: int) -> None:
    github = ctx.github
    issue = contract.issue_number_of_branch(github.pull_request(number)["head"]["ref"])
    deliverables, _ = _ticket_deliverables(ctx.config, github, issue)
    _describe(
        ctx,
        box,
        marker_number=number,
        pr_number=number,
        subject=f"ticket #{issue}" if issue is not None else f"PR #{number}",
        key=pr_key(number),
        deliverables=deliverables,
        owner=issue if issue is not None else number,
    )


def _live_row(step: dict, urls: dict[str, str] | None = None) -> str:
    """One table row of the live verdict; `ok: null` is a step the epic marks as not verifiable live."""
    ok = step.get("ok")
    symbol = "⏭️" if "ok" in step and ok is None else "✅" if ok is True else "❌"
    proves = f"`{step['req']}`" if step.get("req") else str(step.get("criterion", ""))
    return (
        f"| {symbol} | {proves} | {step.get('step', '')} | {step.get('expected', '')} | {step.get('observed', '')} "
        f"| {evidence.links(step.get('evidence'), urls or {})} |"
    )


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _status_reason(verdict: dict[str, Any]) -> str:
    """The verdict's reason for the commit status, in one line (GitHub caps it at 140 characters)."""
    if not verdict:
        return ""
    summary = _one_line(verdict.get("summary") or "")
    if summary:
        return summary
    for step in verdict.get("steps") or []:
        if not isinstance(step, dict) or step.get("ok") is not False:
            continue
        reason = _one_line(step.get("observed") or step.get("unreachable_reason") or "")
        if reason:
            label = _one_line(step.get("req") or step.get("criterion") or "")
            return f"{label}: {reason}" if label else reason
        name = _one_line(step.get("step") or "")
        if name:
            return name
    return ""


def _proposal_note(evidence_dir: Path) -> str:
    """A comment line pointing at the verifier's feature-map proposals, if it wrote any."""
    proposals = evidence_dir / "map-proposals.md"
    if not proposals.exists():
        return ""
    note = f"\n🗺️ Proposals for the feature map: `{proposals}` (take them over with the next `/maintain-verification-skill`)"
    try:
        content = proposals.read_text(encoding="utf-8")
    except OSError:
        return note
    if not content:
        return note
    if len(content) > 60_000:
        content = content[:60_000] + "\n… (cut)\n"
    return f"{note}\n\n<details><summary>Content</summary>\n\n{content}\n\n</details>"


def _live(
    ctx: Context,
    *,
    marker_number: int,
    pr_number: int,
    subject: str,
    key: str,
    deliverables: list[str],
    plan: str,
    labelled: list[int],
    box: sandbox.Box | None,
) -> None:
    """The independent live verification of one head; the verdict is a PR comment and a status.

    `box`: the container of the description before it (a chain), else one of its own."""
    config, github = ctx.config, ctx.github
    pr = github.pull_request(pr_number)
    branch, sha = pr["head"]["ref"], pr["head"]["sha"]
    state = github.read_marker(marker_number)[1]
    live = {**state.get("live", {}), sha: "running"}
    attempts = state.get("live_attempts", {})
    github.update_marker(marker_number, live=live, live_attempts={**attempts, sha: attempts.get(sha, 0) + 1})

    log_path = ctx.log_path(f"live-verify-{key}")
    workspace.fetch(config)
    outcome = _run(
        ctx,
        box,
        job_id=f"{'live-verify' if key.startswith('epic') else 'pr-live-verify'}.{key}",
        step="live-verify",
        kind="live-verify",
        key=f"live-verify-{key}-{sha[:8]}",
        inputs={
            "subject": subject,
            "branch": branch,
            "sha": sha,
            "pr": pr_number,
            "deliverables": _deliverable_lines(config, deliverables),
            "plan": plan or "(none)",
        },
        log_path=log_path,
        take_commits=False,
    )
    verdict = outcome.verdict or {}
    evidence_dir = outcome.job_dir / "evidence"
    shots = evidence.images(evidence_dir, verdict)
    coverage = evidence.coverage(verdict, {path.name for path in shots}) if verdict else None
    outcome_label = str(verdict.get("verdict", "")).upper()
    if verdict:
        outcome_label = evidence.judged(outcome_label, coverage)
    passed = outcome_label in ("PASS", "PASS+NOTES")
    reason = _status_reason(verdict)
    summary = str(verdict.get("summary") or "").strip()
    if not verdict and outcome.detail.strip():
        summary = f"The verifier gave no verdict. Tail of its output:\n\n{_fence(outcome.detail.strip(), 1800)}"
    urls = evidence.upload(github, config.evidence_repo, shots, f"pr-{pr_number}/{sha[:8]}-{ctx.run_id}") if config.evidence_repo else {}
    missing = len(shots) - len(urls) if config.evidence_repo else 0

    rows = [_live_row(step, urls) for step in verdict.get("steps") or [] if isinstance(step, dict)]
    proves = "REQ" if config.spec.contract == contract.REQ_IDS else "Criterion"
    table = f"| | {proves} | Step | Expected | Observed | Evidence |\n|---|---|---|---|---|---|\n" + "\n".join(rows) if rows else ""
    ui = f"{evidence.coverage_table(coverage, urls)}\n\n" if verdict else ""
    gallery = f"{evidence.gallery(urls)}\n\n" if urls else ""
    failed_uploads = f"⚠️ {missing} screenshot(s) not uploaded to `{config.evidence_repo}` (see the log).\n\n" if missing else ""
    comment = github.comment(
        pr_number,
        f"🔎 **Live verification `{outcome_label or 'NO VERDICT'}`** for `{sha[:8]}`\n\n{summary}\n\n{table}\n\n"
        f"{ui}{gallery}{failed_uploads}"
        f"Evidence on the agent server: `{evidence_dir}` · log: `{log_path}`"
        f"{_proposal_note(evidence_dir)}",
    )
    if verdict:
        comment_url = comment.get("html_url", "") if isinstance(comment, dict) else ""
        section = evidence.body_section(coverage, urls, sha=sha, comment_url=comment_url, verdict=verdict)
        github.set_pull_request_body(pr_number, evidence.with_section(github.pull_request(pr_number).get("body") or "", section))
    github.set_status(
        sha,
        context=LIVE_CONTEXT,
        state="success" if passed else "failure",
        description=reason or (_one_line(outcome.detail)[:140] if outcome.detail else outcome_label) or "no usable verdict",
    )
    github.update_marker(marker_number, live={**live, sha: "pass" if passed else "fail"})
    ctx.result = f"{'✅' if passed else '❌'} `{outcome_label or 'NO VERDICT'}` for `{sha[:8]}`"
    if not passed:
        for target in labelled:
            github.add_labels(target, NEEDS_HUMAN)


def live_verify(ctx: Context, number: int, *, box: sandbox.Box | None = None) -> None:
    github = ctx.github
    raw, branch = _epic(github, number)
    pr_number = _epic_pr(github, number, branch, ctx.config.develop)
    _live(
        ctx,
        marker_number=number,
        pr_number=pr_number,
        subject=f"epic #{number}",
        key=epic_key(number),
        deliverables=_deliverables_of_subs(ctx.config, github, number),
        plan=contract.epic_plan(raw.get("body") or "", ctx.config.spec.contract),
        labelled=[number, pr_number],
        box=box,
    )


def pr_live_verify(ctx: Context, number: int, *, box: sandbox.Box | None = None) -> None:
    """A standalone PR into develop gets the same gate as an epic PR."""
    github = ctx.github
    issue = contract.issue_number_of_branch(github.pull_request(number)["head"]["ref"])
    deliverables, body = _ticket_deliverables(ctx.config, github, issue)
    _live(
        ctx,
        marker_number=number,
        pr_number=number,
        subject=f"ticket #{issue}" if issue is not None else f"PR #{number}",
        key=pr_key(number),
        deliverables=deliverables,
        # A standalone ticket has no plan of its own; its whole text says what must hold.
        plan=contract.epic_plan(body, ctx.config.spec.contract) or body,
        labelled=[number, *([issue] if issue is not None else [])],
        box=box,
    )
