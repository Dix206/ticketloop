"""The agent tasks: which agent runs with which prompt, rendered from the context and the step's input.

One task per kind of agent call. The supervisor's flows decide when a task runs and what its
result leads to; a task only renders its prompt, starts the agent and reports what it saw.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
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


# The step every agent that changes code ends its work with; the gate (or CI) runs every suite after it.
CHECK_RULE = (
    "Check your change with lint and typecheck of every app you touched and the tests related to your change, filtered to "
    "their files, with the commands `AGENTS.md` and the app guides name. Never a whole suite and never an unfiltered test "
    "command; the gate runs the complete check after you."
)

# A fixer of red findings verifies exactly what they name: the report's `re-run` command, or its failing file.
FIX_CHECK_RULE = (
    "Verify with each finding's `re-run` command from the report — or with exactly its failing file when it has none — and "
    "lint the files you changed. Nothing else: never a whole suite and never an unfiltered test command."
)


def workflow_rule(job: Job) -> str:
    """The rule every agent that changes code gets: the workflow files are a human's (work.hold_workflows)."""
    return (
        f"`{work.WORKFLOWS}/` stays as it is: the loop's token cannot push a change there, and one would block the push of "
        "all your work. When the task needs a workflow change, finish everything else and write into "
        f"`{job.job_dir / work.WORKFLOW_NOTE}` which workflow file needs which change, and why; the supervisor hands it to a human."
    )


def _paragraph(text: str) -> str:
    """An optional paragraph of a template, placed right after a line: empty, or the text between blank lines."""
    return f"\n{text}\n" if text else ""


def _deliverable_docs(job: Job, claims: Sequence[str] | str) -> str:
    """Where the ticket's deliverables are written down, so no agent has to search for them (project `contract_sources`).

    The project names the globs of its deliverable docs; the supervisor greps them once here and
    names the files that hold the deliverables of this ticket. `claims` are the deliverable IDs,
    as the supervisor has them (a list, or the comma-joined claims string of a review). Without
    `contract_sources`, without IDs, or without a match, this is empty and nothing changes.
    """
    if job.project.contract != "req-ids" or not job.project.contract_sources or not job.work:
        return ""
    parts = str(claims).split(",") if isinstance(claims, str) else [str(item) for item in claims]
    # An ID is the last word of a claim; a word without a digit is prose ("(see the issue)", "journey").
    needles = {part.strip().split()[-1] for part in parts if part.strip()}
    needles = {name for name in needles if any(char.isdigit() for char in name)}
    # A doc may write the requirement (`REQ-…-003`) while the claim names its scenario (`REQ-…-003-S2`).
    needles |= {name.rsplit("-", 1)[0] for name in needles}
    if not needles:
        return ""
    found: list[Path] = []
    for pattern in job.project.contract_sources:
        for path in sorted(job.work.glob(pattern)):
            if not path.is_file() or path in found:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:300_000]
            except OSError:
                continue
            if any(needle in text for needle in needles):
                found.append(path)
    if not found:
        return ""
    listed = ", ".join(f"`{path.relative_to(job.work)}`" for path in found[:12])
    return f"The deliverables are written down in: {listed}{' …' if len(found) > 12 else ''}."


def _epic_prd(body: str) -> str:
    """The epic body without the `## Agent` section the supervisor reads."""
    text = re.sub(r"^##\s+Agent\s*$.*?(?=^##\s|\Z)", "", body or "", flags=re.MULTILINE | re.DOTALL).strip()
    return text[-30_000:] or "(none)"


# ── implement ────────────────────────────────────────────────────────────────


# What the implementer of a `fix` ticket leaves for the supervisor (ticketloop/diagnosis.py reads it).
DIAGNOSIS_FILE = "diagnosis.md"


def implement(job: Job, payload: dict[str, Any]) -> Ran:
    # A defect is reproduced in the running app where it can be: the implementer gets the Playwright MCP browser.
    evidence_dir = job.job_dir / "evidence" if job.inputs.get("type") == "fix" else None
    if evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=True)
    return Ran(job.agents.run(role="implementer", prompt=implement_prompt(job), workspace=job.work, evidence_dir=evidence_dir))


def _defect(job: Job) -> str:
    """The rules of a `fix` ticket: reproduce first, then write the diagnosis the supervisor reads; a released fix resumes."""
    i = job.inputs
    if i.get("type") != "fix":
        return ""
    path = job.job_dir / DIAGNOSIS_FILE
    text = (
        "\n## Defect\n\n"
        "The skill says how a defect is reproduced and proven here; with the Playwright MCP browser tools, if you have them, "
        "you can drive the running app. What you found goes to the supervisor as a diagnosis.\n\n"
        f"Write `{path}`. Its first line is exactly one of:\n\n"
        "- `Evidence: reproduced`: you saw the defect in the running app, and a test was red before your fix and is green after it.\n"
        "- `Evidence: test`: a test was red before your fix and is green after it; the running app did not show the defect.\n"
        "- `Evidence: suspected`: you could reproduce it neither way. Build the fix you suspect all the same and commit it: "
        "the supervisor pushes it without a pull request and hands your diagnosis to a human.\n\n"
        "Then, in this order: how you tried to reproduce it (steps, commands, what you saw); the cause; your fix and why it "
        "removes the cause; the acceptance criteria you derived from the ticket; the failing output of the test before your "
        "fix, or why there is none; the steps a verifier drives in the running app to see that the defect is gone, or "
        "`Live: not verifiable: <reason>` when the defect has no surface in the running app at all.\n"
    )
    if i.get("resume"):
        text += (
            "\n## Released suspected fix\n\n"
            f"An earlier run could not reproduce this defect and left its suspected fix on `{i['branch']}`, where you are now. "
            "A human released it: finish it. Take the answers below into account, try once more to reproduce the defect, and "
            "write the diagnosis again with the evidence you have now.\n\n"
            f"---\n\n{i['resume']}\n\n---\n"
        )
    return text


def implement_prompt(job: Job) -> str:
    i = job.inputs
    facts = [f"- Type: `{i['type']}`"]
    if job.project.contract == "req-ids":
        facts.append(f"- REQ-IDs: {', '.join(i.get('reqs') or []) or '(none listed)'}")
        if i.get("e2e_reqs"):
            facts.append(f"- e2e-reqs, proven by the epic's journey: {', '.join(i['e2e_reqs'])}")
        written_down = _deliverable_docs(job, [*(i.get("reqs") or []), *(i.get("e2e_reqs") or [])])
        if written_down:
            facts.append(f"- {written_down}")
    epic = ""
    if i.get("epic_branch"):
        number = f" #{i['epic_number']}" if i.get("epic_number") else ""
        facts.append(f"- Epic{number}, branch `{i['epic_branch']}`: this ticket goes into it.")
        if job.project.contract == "req-ids":
            epic = f"\n## The epic's journey list\n\n{_section(i.get('epic_body', ''), 'Journeys') or '(none)'}\n"
        else:
            epic = f"\n## The epic's PRD\n\nContext for this ticket, which builds its own part.\n\n{_epic_prd(i.get('epic_body', ''))}\n"
    else:
        facts.append("- No epic: this ticket goes straight to the integration branch.")
    journeys = ""
    if "journey" in job.project.ticket_types:
        journeys = (
            "\n- This is the epic's journey ticket: it runs the epic's end-to-end journeys."
            if i["type"] == "journey"
            else "\n- The epic's end-to-end journeys run in its journey ticket at the end; your checks are the related tests."
        )
    return prompt(
        "implement",
        repo=job.repo,
        issue=i["issue"],
        type=i["type"],
        facts="\n".join(facts),
        branch=i["branch"],
        base=i["base"],
        epic=epic,
        title=i["title"],
        body=i.get("body") or "",
        journeys=journeys,
        defect=_defect(job),
        skill=skills.instruction(job, "implement", i["type"]),
        check_rule=CHECK_RULE,
        workflow_rule=workflow_rule(job),
    )


# ── review and its fix ───────────────────────────────────────────────────────


def review(job: Job, payload: dict[str, Any]) -> Ran:
    """The read-only reviewer; `verdict` is its JSON verdict when it gave a usable one."""
    i = job.inputs
    adopted = bool(i.get("adopted"))
    author = str(i.get("author") or "")
    skill = ""
    if adopted:
        # `review_adopted` may name one skill for all adopted PRs or one per bot author.
        skill = skills.instruction(job, "review_adopted", author)
    if not skill:
        skill = skills.instruction(job, "review", i.get("type") or "impl")
    subject_line = (
        f"It is an adopted bot pull request by `{author or 'a bot'}`; there is no ticket."
        if adopted
        else f"It implements issue #{i['issue']}, a ticket of type `{i.get('type') or 'impl'}`."
    )
    output = job.agents.run(
        role="reviewer",
        models_key="reviewer_adopted" if adopted else "reviewer",
        read_only=True,
        workspace=job.work,
        prompt=prompt(
            "review",
            repo=job.repo,
            pr=i["pr"],
            head=i["head"],
            sha=i["sha"],
            base=i["base"],
            subject_line=subject_line,
            claims_line=_review_claims(job),
            issue_text=i["issue_text"],
            pr_text=i["pr_text"],
            settled=i.get("settled") or "(none)",
            skill=skill,
        ),
    )
    verdict = last_json_block(output.output)
    usable = verdict is not None and verdict.get("verdict") in ("pass", "fail")
    return Ran(output, {"verdict": verdict if usable else None})


def _review_claims(job: Job) -> str:
    if job.inputs.get("adopted"):
        return "Its review skill says what counts as a finding for an adopted PR."
    claims = job.inputs.get("claims") or "(see the issue)"
    written_down = _deliverable_docs(job, claims)
    return f"Its deliverables, the whole contract of this review:\n{claims}" + (f"\n{written_down}" if written_down else "")


def review_fix(job: Job, payload: dict[str, Any]) -> Ran:
    """Work off the PR's open review comments; `answers` is what the fixer says became of each thread."""
    i = job.inputs
    claims_line = ""
    if job.project.contract == "req-ids":
        claims_line = f" REQ-IDs: {i.get('claims') or '(see the issue)'}."
        written_down = _deliverable_docs(job, i.get("claims") or "")
        claims_line += f" {written_down}" if written_down else ""
    output = job.agents.run(
        role="implementer",
        prompt=prompt(
            "review-fix",
            repo=job.repo,
            pr=i["pr"],
            issue_line=f" (issue #{i['issue']})" if i.get("issue") else "",
            commit_suffix=f" ending in `(#{i['issue']})`" if i.get("issue") else "",
            branch=i["head"],
            base=i["base"],
            claims_line=claims_line,
            findings=i["findings"],
            skill=_paragraph(skills.instruction(job, "review-fix")),
            check_rule=CHECK_RULE,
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
        job.agents.run(
            role="resolver",
            prompt=prompt(
                "resolve",
                branch=i.get("head") or i["branch"],
                subject=f"pull request #{i['pr']}, issue #{i['issue']}" if "pr" in i else i["subject"],
                base=i.get("base") or job.develop,
                conflicts="\n".join(f"- `{name}`" for name in conflicts),
                skill=_paragraph(skills.instruction(job, "resolve")),
            ),
            workspace=job.work,
        )
    )


# ── branch-review ────────────────────────────────────────────────────────────


def branch_review(job: Job, payload: dict[str, Any]) -> Ran:
    """The refactoring pass over the branch's diff (epic end, standalone ticket), Claude Code."""
    i = job.inputs
    return Ran(
        job.agents.run(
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
            "\nThe previous round tried this and left the same findings red; take a different route:\n\n"
            f"```diff\n{str(i['previous_diff'])[-20_000:]}\n```\n"
        )
    return Ran(
        job.agents.run(
            role="implementer",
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
                skill=_paragraph(skills.instruction(job, "pr-fix")),
                check_rule=FIX_CHECK_RULE,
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
            "\nThe previous round changed the code like this and left the same findings red; take a different route:"
            f"\n\n```diff\n{str(payload['previous_diff'])[-20_000:]}\n```\n"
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
        skill=_paragraph(skills.instruction(job, "fix")),
        check_rule=FIX_CHECK_RULE,
        workflow_rule=workflow_rule(job),
    )
    return Ran(job.agents.run(role="fixer", prompt=text, workspace=job.work))


# ── after CI: description and live verification ──────────────────────────────


# The live verification of a `fix` ticket: the defect is gone, proven as high up as it reaches (a line of the template's rules).
DEFECT_LIVE_RULE = (
    "- This is a fix: show that its defect is gone. The implementer's diagnosis in the plan names the steps that showed it; "
    "drive them. Prove it on the highest level the defect reaches: the UI where it shows there, else the app's API, its logs "
    "or its mails. A defect with no surface in the running app at all (the diagnosis says `Live: not verifiable: <reason>`, "
    'or you find none) is reported with `"ok": null` and the reason in `observed`: the test in the change is its proof, '
    "and it never makes the verdict `FAIL`.\n"
)


def live_verify(job: Job, payload: dict[str, Any]) -> Ran:
    i = job.inputs
    evidence_dir = job.job_dir / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    texts = contracts.texts(job.project.contract)
    skill = skills.instruction(job, "live-verify_adopted") if i.get("adopted") else ""
    if not skill:
        skill = skills.instruction(job, "live-verify")
    result = job.agents.run(
        role="verifier",
        prompt=prompt(
            "live-verify",
            repo=job.repo,
            subject=i["subject"],
            branch=i["branch"],
            sha=i["sha"],
            pr=i["pr"],
            base=job.develop,
            skill=skill,
            unit=texts.unit,
            deliverables_intro=texts.deliverables_intro,
            deliverables=i["deliverables"],
            plan_intro=texts.plan_intro.format(subject=i["subject"]),
            plan=i["plan"],
            step_key=texts.step_key,
            step_example=texts.step_example,
            ui_coverage=_ui_coverage(job),
            evidence_dir=evidence_dir,
            defect_rule=DEFECT_LIVE_RULE if i.get("type") == "fix" else "",
        ),
        workspace=job.work,
        evidence_dir=evidence_dir,
    )
    verdict = last_json_block(result.output)
    detail = "" if verdict else result.output[-2000:]
    return Ran(result, {"verdict": verdict or {}, "detail": detail})


def _ui_coverage(job: Job) -> str:
    """The UI coverage section of the live verification: what a human sees of the changed UI without opening the branch."""
    paths = job.project.live_ui_paths
    if not paths:
        return 'This project names no UI paths: report `"ui_coverage": []`.'
    listed = " ".join(paths)
    return (
        "Show the changed UI, so a human sees it without opening the branch.\n\n"
        f"- The changed UI files: `git diff --name-only origin/{job.develop}...HEAD -- {listed}`, without tests "
        "(`*.test.*`, `*.spec.*`, `src/test/`). Each one gets an entry in `ui_coverage`, a file without visible effect too.\n"
        "- Each entry names a screenshot in the evidence directory that shows the file's change, or the reason there is none "
        "(e.g. `no visible change`, `not reachable: <state>`). The skill says which screenshots to take and how to name them.\n"
        "- A file with neither caps the verdict at `PASS+NOTES`; UI coverage never makes it `FAIL`."
    )


def pr_describe(job: Job, payload: dict[str, Any]) -> Ran:
    """The PR text, written by Claude to a file the supervisor reads; the checkout stays untouched."""
    i = job.inputs
    body_file = job.job_dir / "pr-body.md"
    body_file.unlink(missing_ok=True)
    result = job.agents.run(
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
            diagnosis=f"\n## The implementer's diagnosis\n\n{i['diagnosis']}\n" if i.get("diagnosis") else "",
            body_file=body_file,
            skill=skills.instruction(job, "pr-describe"),
        ),
        workspace=job.work,
    )
    written = body_file.is_file() and bool(body_file.read_text(encoding="utf-8").strip())
    return Ran(result, {"written": written, "verdict": last_json_block(result.output) or {}})


def sentry_triage(job: Job, payload: dict[str, Any]) -> Ran:
    """A Sentry issue sorted into a defect (with its fix ticket) or noise; read-only, the verdict is the answer's JSON block."""
    i = job.inputs
    comments = f"\n## What humans said on the ticket\n\n{i['comments']}\n" if i.get("comments") else ""
    result = job.agents.run(
        role="triager",
        prompt=prompt(
            "sentry-triage",
            repo=job.repo,
            base=job.develop,
            title=i["title"],
            technical=i["technical"],
            event=i["event"],
            comments=comments,
            skill=skills.instruction(job, "sentry-triage"),
        ),
        workspace=job.work,
        read_only=True,
    )
    return Ran(result, {"verdict": last_json_block(result.output) or {}})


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
    "sentry-triage": sentry_triage,
}
