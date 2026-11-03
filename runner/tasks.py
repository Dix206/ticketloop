"""The agent tasks: which agent runs with which prompt, rendered from the context and the step's input.

One task per kind of agent call. The supervisor's flows decide when a task runs and what its
result leads to; a task only renders its prompt, starts the agent and reports what it saw.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from runner import ci, contracts, gate, skills, work
from runner import findings as F
from runner.agents import AgentResult, last_json_block
from runner.context import Job
from runner.findings import Finding
from runner.templates import prompt


@dataclass(frozen=True)
class Ran:
    """An agent call, and what the task read from it besides the output (a verdict, a written file)."""

    agent: AgentResult
    extra: dict[str, Any] = field(default_factory=dict)


def _section(body: str, heading: str) -> str:
    match = re.search(rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)", body or "", re.MULTILINE | re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else ""


def workflow_rule(job: Job) -> str:
    """The rule every agent that changes code gets: the workflow files are a human's (work.hold_workflows)."""
    return (
        f"Do not change anything under `{work.WORKFLOWS}/`: the loop may not push it, and the push of all your work would "
        "fail. If the task needs a workflow change, do everything else, leave the workflow files as they are, and write "
        f"into `{job.job_dir / work.WORKFLOW_NOTE}` which workflow file needs which change and why. The supervisor pushes "
        "your work without it and hands the change to a human."
    )


def _epic_prd(body: str) -> str:
    """The epic body without the `## Agent` section the supervisor reads."""
    text = re.sub(r"^##\s+Agent\s*$.*?(?=^##\s|\Z)", "", body or "", flags=re.MULTILINE | re.DOTALL).strip()
    return text[-30_000:] or "(none)"


# ── implement ────────────────────────────────────────────────────────────────


def implement(job: Job, payload: dict[str, Any]) -> Ran:
    return Ran(job.agents.opencode(agent=job.settings["implementer_agent"], prompt=implement_prompt(job), workspace=job.work))


def implement_prompt(job: Job) -> str:
    i = job.inputs
    if job.project.contract == "req-ids":
        claims_line = f"- REQ-IDs: {_reqs_line(i.get('reqs') or [], i.get('e2e_reqs') or [])}\n"
        context_note = " and, for epic tickets, the epic's journey list"
        epic_context = f"The epic's journey list (`## Journeys`):\n\n{_section(i.get('epic_body', ''), 'Journeys') or '(none)'}\n"
    else:
        claims_line = ""
        context_note = " and, for epic tickets, the epic's PRD"
        epic_context = f"The epic's PRD, for context (implement only this ticket):\n\n{_epic_prd(i.get('epic_body', ''))}\n"
    epic_line = "- No epic: this ticket goes straight to the integration branch."
    if i.get("epic_branch"):
        epic_line = (
            f"- Epic branch: `{i['epic_branch']}`"
            + (f" (epic #{i['epic_number']})" if i.get("epic_number") else "")
            + f"\n\n{epic_context}"
        )
    e2e_note = ""
    if "journey" in job.project.ticket_types:
        e2e_note = (
            " End-to-end journeys: this ticket is the exception, run the epic's journeys."
            if i["type"] == "journey"
            else " End-to-end journeys: do not run them; they run only at the end of the epic."
        )
    return prompt(
        "implement",
        repo=job.repo,
        issue=i["issue"],
        type=i["type"],
        claims_line=claims_line,
        branch=i["branch"],
        base=i["base"],
        epic_line=epic_line,
        title=i["title"],
        body=i.get("body") or "",
        context_note=context_note,
        e2e_note=e2e_note,
        skill=skills.instruction(job, "implement", i["type"]),
        workflow_rule=workflow_rule(job),
    )


def _reqs_line(reqs: list[str], e2e_reqs: list[str]) -> str:
    line = ", ".join(reqs)
    if e2e_reqs:
        line += f"{'. ' if line else ''}Proven by the epic's journey (implement, no test of their own): {', '.join(e2e_reqs)}"
    return line or "(none listed)"


# ── review and its fix ───────────────────────────────────────────────────────


def review(job: Job, payload: dict[str, Any]) -> Ran:
    """The read-only reviewer; `verdict` is its JSON verdict when it gave a usable one."""
    i = job.inputs
    output = job.agents.opencode(
        agent=job.settings["reviewer_agent"],
        prompt=prompt(
            "review",
            repo=job.repo,
            pr=i["pr"],
            head=i["head"],
            sha=i["sha"],
            base=i["base"],
            issue=i["issue"],
            type=i.get("type") or "impl",
            claims_line=_review_claims(job),
            issue_text=i["issue_text"],
            pr_text=i["pr_text"],
            skill=skills.instruction(job, "review", i.get("type") or "impl"),
        ),
        workspace=job.work,
        read_only=True,
    )
    verdict = last_json_block(output.output)
    usable = verdict is not None and verdict.get("verdict") in ("pass", "fail")
    return Ran(output, {"verdict": verdict if usable else None})


def _review_claims(job: Job) -> str:
    if job.project.contract == "req-ids":
        return f"REQ-IDs the ticket claims: {job.inputs.get('claims') or '(see the issue)'}"
    return "Its acceptance criteria are in the issue body below."


def review_fix(job: Job, payload: dict[str, Any]) -> Ran:
    """Work off the PR's open review comments; `answers` is what the fixer says became of each thread."""
    i = job.inputs
    output = job.agents.opencode(
        agent=job.settings["implementer_agent"],
        prompt=prompt(
            "review-fix",
            repo=job.repo,
            pr=i["pr"],
            issue_line=f" (issue #{i['issue']})" if i.get("issue") else "",
            commit_suffix=f" ending in `(#{i['issue']})`" if i.get("issue") else "",
            branch=i["head"],
            base=i["base"],
            claims_line=f" REQ-IDs: {i.get('claims') or '(see the issue)'}" if job.project.contract == "req-ids" else "",
            findings=i["findings"],
            skill=skills.instruction(job, "review-fix"),
            workflow_rule=workflow_rule(job),
        ),
        workspace=job.work,
    )
    block = last_json_block(output.output) or {}
    threads = block.get("threads")
    return Ran(output, {"answers": [item for item in threads if isinstance(item, dict)] if isinstance(threads, list) else []})


# ── resolve ──────────────────────────────────────────────────────────────────


def resolve(job: Job, payload: dict[str, Any]) -> Ran:
    i = job.inputs
    conflicts = [str(name) for name in payload.get("conflicts") or []]
    return Ran(
        job.agents.opencode(
            agent=job.settings["resolver_agent"],
            prompt=prompt(
                "resolve",
                branch=i.get("head") or i["branch"],
                subject=f"pull request #{i['pr']}, issue #{i['issue']}" if "pr" in i else i["subject"],
                base=i.get("base") or job.develop,
                conflicts="\n".join(f"- `{name}`" for name in conflicts),
                skill=skills.instruction(job, "resolve"),
            ),
            workspace=job.work,
        )
    )


# ── branch-review ────────────────────────────────────────────────────────────


def branch_review(job: Job, payload: dict[str, Any]) -> Ran:
    """The refactoring pass over the branch's diff (epic end, standalone ticket), Claude Code."""
    i = job.inputs
    return Ran(
        job.agents.claude(
            role="branch_reviewer",
            prompt=prompt(
                "branch-review",
                branch=i["branch"],
                base=job.develop,
                subject=i["subject"],
                slug=i["slug"],
                skill=skills.instruction(job, "branch-review"),
                workflow_rule=workflow_rule(job),
            ),
            workspace=job.work,
        )
    )


# ── CI fix ───────────────────────────────────────────────────────────────────


def pr_fix(job: Job, payload: dict[str, Any]) -> Ran:
    """Fix exactly what CI found red (read from /job/ci again: the same findings ci-findings reported)."""
    i = job.inputs
    branch, base = i["branch"], i.get("base") or job.develop
    red = ci.findings(job.job_dir / "ci")
    previous = ""
    if payload.get("same_as_before") and i.get("previous_diff"):
        previous = (
            "\nThe previous round tried this and left the same findings red. Take a different route:\n\n"
            f"```diff\n{str(i['previous_diff'])[-20_000:]}\n```\n"
        )
    return Ran(
        job.agents.opencode(
            agent=job.settings["implementer_agent"],
            prompt=prompt(
                "pr-fix",
                repo=job.repo,
                pr=i["pr"],
                branch=branch,
                base=base,
                round=i["round"],
                red=", ".join(i["red"]),
                count=len(red),
                summary=F.summary(red),
                report=gate.report_block(
                    red,
                    workspace=job.work,
                    job_dir=job.job_dir,
                    name=f"pr-fix-round-{i['round']}.md",
                    title=f"Red CI checks on PR #{i['pr']}",
                ),
                previous=previous,
                skill=skills.instruction(job, "pr-fix"),
                workflow_rule=workflow_rule(job),
            ),
            workspace=job.work,
        )
    )


# ── the gate's fixer ─────────────────────────────────────────────────────────


def fix(job: Job, payload: dict[str, Any]) -> Ran:
    """One fixer call with every finding of the round."""
    found = [Finding(**raw) for raw in payload["findings"]]
    fix_round, rounds = int(payload["round"]), int(payload["rounds"])
    block = gate.report_block(
        found,
        workspace=job.work,
        job_dir=job.job_dir,
        name=f"gate-round-{fix_round}.md",
        title=f"Gate findings before fix round {fix_round}",
    )
    previous = ""
    if payload.get("previous_diff"):
        previous = (
            "\nThe previous round changed the code like this and left the same findings red. "
            f"Take a different route:\n\n```diff\n{str(payload['previous_diff'])[-20_000:]}\n```\n"
        )
    text = prompt(
        "fix",
        context=str(payload["context"]),
        round=fix_round,
        rounds=rounds,
        count=len(found),
        summary=F.summary(found),
        report=block,
        previous=previous,
        skill=skills.instruction(job, "fix"),
        workflow_rule=workflow_rule(job),
    )
    agent = str(job.settings.get("fixer_agent") or "ticketloop-fixer")
    return Ran(job.agents.opencode(agent=agent, model=job.settings.get("fixer_model"), prompt=text, workspace=job.work))


# ── after CI: description and live verification ──────────────────────────────


def live_verify(job: Job, payload: dict[str, Any]) -> Ran:
    i = job.inputs
    evidence_dir = job.job_dir / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    texts = contracts.texts(job.project.contract)
    result = job.agents.claude(
        role="verifier",
        prompt=prompt(
            "live-verify",
            repo=job.repo,
            subject=i["subject"],
            branch=i["branch"],
            sha=i["sha"],
            pr=i["pr"],
            base=job.develop,
            skill=skills.instruction(job, "live-verify"),
            unit=texts.unit,
            deliverables_intro=texts.deliverables_intro,
            deliverables=i["deliverables"],
            plan_intro=texts.plan_intro.format(subject=i["subject"]),
            plan=i["plan"],
            step_key=texts.step_key,
            step_example=texts.step_example,
            ui_coverage=_ui_coverage(job),
            evidence_dir=evidence_dir,
        ),
        workspace=job.work,
        evidence_dir=evidence_dir,
    )
    verdict = last_json_block(result.output)
    detail = "" if verdict else result.output[-2000:]
    return Ran(result, {"verdict": verdict or {}, "detail": detail})


def _ui_coverage(job: Job) -> str:
    paths = job.project.live_ui_paths
    if not paths:
        return 'UI coverage: this project names no UI paths; report `"ui_coverage": []`.'
    listed = " ".join(paths)
    return (
        "UI coverage — after the flows and scenarios, show the changed UI so a human sees it without opening the branch:\n\n"
        f"- List the changed files: `git diff --name-only origin/{job.develop}...HEAD -- {listed}`, without tests "
        "(`*.test.*`, `*.spec.*`, `src/test/`). Every one of them gets an entry in `ui_coverage`, also files without any visible effect.\n"
        "- Per file, either a screenshot in the evidence directory that shows its change, or the reason there is none "
        "(e.g. `no visible change`, `not reachable: <state>`). Which screenshots to take and how to name them is the skill's.\n"
        "- A file without screenshot and without reason caps the verdict at `PASS+NOTES`; UI coverage never makes it `FAIL`."
    )


def pr_describe(job: Job, payload: dict[str, Any]) -> Ran:
    """The PR text, written by Claude to a file the supervisor reads; the checkout stays untouched."""
    i = job.inputs
    body_file = job.job_dir / "pr-body.md"
    body_file.unlink(missing_ok=True)
    result = job.agents.claude(
        role="describer",
        prompt=prompt(
            "pr-describe",
            repo=job.repo,
            subject=i["subject"],
            branch=i["branch"],
            sha=i["sha"],
            pr=i["pr"],
            base=job.develop,
            deliverables_note=contracts.texts(job.project.contract).deliverables_note,
            deliverables=i["deliverables"],
            checks=i["checks"],
            body_file=body_file,
            skill=skills.instruction(job, "pr-describe"),
        ),
        workspace=job.work,
    )
    written = body_file.is_file() and bool(body_file.read_text(encoding="utf-8").strip())
    return Ran(result, {"written": written, "verdict": last_json_block(result.output) or {}})


TASKS: dict[str, Callable[[Job, dict[str, Any]], Ran]] = {
    "implement": implement,
    "review": review,
    "review-fix": review_fix,
    "resolve": resolve,
    "branch-review": branch_review,
    "pr-fix": pr_fix,
    "fix": fix,
    "live-verify": live_verify,
    "pr-describe": pr_describe,
}
