"""Where a pull request's changes came from: one block in its description, rewritten after every job.

Every job leaves one entry in the marker of the issue it belongs to (a ticket for its own jobs and
its PR's, the epic for the epic end): the job, its run, when and how long, what it came to, which
agents with which models it ran and their tokens as the runs reported them, and its trace. The
block in the PR description lists those entries; an epic PR adds a row per sub-ticket. The commits
carry the run in their trailers (workspace.add_trailers). Times per step, agent transcripts and
everything else live in the monitoring stack for 90 days (ADR-0009); the block and the trailers
stay with the change.

The block sits between two tags, so a human's edits to the rest of the description survive and the
PR description job (flows.pr_describe) carries it over. Writing it never fails the job.
"""

from __future__ import annotations

import re
from typing import Any

from ticketloop import contract
from ticketloop.github import GitHub
from ticketloop.shell import log

START = "<!-- ticketloop-provenance -->"
END = "<!-- /ticketloop-provenance -->"
_BLOCK = re.compile(re.escape(START) + r".*?" + re.escape(END), re.DOTALL)
OWNER_LINE = re.compile(r"^(?:Closes|Epic) #(\d+)\b")

LABELS = {
    "implement-issue": "Implementation",
    "implement-subissue": "Implementation",
    "review": "Review",
    "fix-comments": "Comment fix",
    "resolve": "Conflict resolution",
    "pipeline-error-fix": "Pipeline fix round",
    "pr-describe": "PR description",
    "live-review": "Live verification",
    "epic-finish": "branch-review",
    "sentry-triage": "Sentry triage",
}
# Jobs whose entry belongs to an epic issue, whatever PR they leave behind.
EPIC_KINDS = frozenset({"epic-finish"})
# Jobs on a PR: the entry goes to the ticket behind it, or (the epic's own PR) to the epic.
PR_KINDS = frozenset({"review", "fix-comments", "resolve", "pipeline-error-fix", "pr-describe", "live-review"})


def duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return "–"
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def tokens(count: Any) -> str:
    if not isinstance(count, (int, float)) or count <= 0:
        return "–"
    for limit, suffix in ((1e6, "M"), (1e3, "k")):
        if count >= limit:
            return f"{count / limit:.1f} {suffix}"
    return str(int(count))


def default_result(runs: list[dict[str, Any]], crashed: bool) -> str:
    if crashed:
        return "💥 crashed"
    if not runs:
        return "–"
    last = runs[-1]
    return "✅" if last.get("ok") else f"❌ `{last.get('kind') or 'red'}`"


def entry(
    *, kind: str, run_id: str, started: float, ended: float, result: str, agents: list[dict[str, Any]], trace_id: str
) -> dict[str, Any]:
    """The job's record. `agents`: what each agent call reported (segment.Segment.agents); untrusted beyond its types."""
    calls: dict[tuple[str, str], int] = {}
    for usage in agents:
        key = (str(usage.get("role") or "?")[:40], str(usage.get("model") or "?")[:80])
        raw = usage.get("tokens")
        counts: dict[str, Any] = raw if isinstance(raw, dict) else {}
        calls[key] = calls.get(key, 0) + sum(n for n in counts.values() if isinstance(n, int) and n > 0)
    return {
        "job": kind,
        "run": run_id,
        "start": round(started),
        "sec": round(ended - started),
        "result": result,
        "agents": [{"role": role, "model": model, "tokens": count} for (role, model), count in calls.items()],
        "trace": trace_id,
    }


# ── rendering ────────────────────────────────────────────────────────────────


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ").replace("`", "'")


def _trace(trace_id: str, grafana_url: str) -> str:
    if not trace_id:
        return "–"
    if grafana_url:
        return f"[trace]({grafana_url.rstrip('/')}/d/ticketloop-job?var-trace_id={trace_id}&from=now-90d&to=now)"
    return f"`{trace_id[:12]}`"


def _agents(item: dict[str, Any]) -> str:
    by_model: dict[str, list[str]] = {}
    for agent in item.get("agents") or []:
        by_model.setdefault(str(agent.get("model", "?")), []).append(str(agent.get("role", "?")))
    return "; ".join(f"{', '.join(roles)} ({_cell(model)})" for model, roles in by_model.items()) or "–"


def _tokens_of(items: list[dict[str, Any]]) -> int:
    return sum(int(agent.get("tokens") or 0) for item in items for agent in item.get("agents") or [] if isinstance(agent, dict))


def _job_rows(entries: list[dict[str, Any]], grafana_url: str) -> list[str]:
    rows = ["| Job | Run | Agents (model) | Tokens | Took | Result | Trace |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for item in entries:
        rows.append(
            f"| {LABELS.get(item.get('job', ''), _cell(item.get('job', '?')))} | `{_cell(item.get('run', '–'))}` | {_agents(item)} "
            f"| {tokens(_tokens_of([item]))} | {duration(item.get('sec'))} | {_cell(item.get('result', ''))} "
            f"| {_trace(str(item.get('trace') or ''), grafana_url)} |"
        )
    return rows


def render(entries: list[dict[str, Any]], *, grafana_url: str = "", subs: list[dict[str, Any]] | None = None) -> str:
    """The block. `subs`: number, title and entries of every sub-ticket, for an epic PR."""
    lines = [START, "### Provenance", ""]
    if subs:
        lines += ["| Sub-ticket | Title | Jobs | Tokens | Took |", "| --- | --- | --- | --- | --- |"]
        for sub in subs:
            items = sub.get("entries") or []
            took = sum(item.get("sec") or 0 for item in items if isinstance(item.get("sec"), (int, float)))
            lines.append(
                f"| #{sub['number']} | {_cell(sub.get('title', ''))} | {len(items)} | {tokens(_tokens_of(items))} | {duration(took)} |"
            )
        lines += ["", "Epic end:", ""]
    lines += [*_job_rows(entries, grafana_url), ""] if entries else ["(nothing ran yet)", ""]
    lines += [
        "Every commit of these runs carries `Ticketloop-Run`, `Ticketloop-Agent` and `Ticketloop-Core` trailers. "
        "Tokens as the runs reported them. Steps, agent calls and transcripts: the trace (monitoring stack, 90 days).",
        END,
    ]
    return "\n".join(lines)


def with_block(body: str, block: str) -> str:
    """`body` with the block replaced, or appended."""
    if _BLOCK.search(body or ""):
        return _BLOCK.sub(lambda _: block, body)
    return f"{(body or '').rstrip()}\n\n{block}\n".lstrip()


# ── recording ────────────────────────────────────────────────────────────────


def owner_of(github: GitHub, kind: str, target: int) -> tuple[int, bool]:
    """The issue a job's entry belongs to (the epic, the ticket behind a PR, or the PR itself), and whether it is an epic."""
    if kind in PR_KINDS:
        head = github.pull_request(target)["head"]["ref"]
        issue = contract.issue_number_of_branch(head)
        if issue is not None:
            return issue, False
        epic = github.read_marker(target)[1].get("epic") if head.startswith("epic/") else None
        return (int(epic), True) if epic is not None else (target, False)
    return target, kind in EPIC_KINDS


def pull_request_of(github: GitHub, kind: str, target: int, owner: int) -> int | None:
    """The open PR the owner's block goes into: the target of a PR job, else the PR whose first line names the owner."""
    if kind in PR_KINDS:
        return target
    for pr in github.open_pull_requests():
        match = OWNER_LINE.match(pr.get("body") or "")
        if match and int(match.group(1)) == owner:
            return int(pr["number"])
    return None


def block_for(github: GitHub, owner: int, *, grafana_url: str, epic: bool) -> str:
    entries = github.read_marker(owner)[1].get("provenance", [])
    subs = None
    if epic:
        subs = [
            {"number": sub["number"], "title": sub.get("title", ""), "entries": github.read_marker(sub["number"])[1].get("provenance", [])}
            for sub in github.sub_issues(owner)
        ]
    return render(entries, grafana_url=grafana_url, subs=subs)


def record(github: GitHub, *, kind: str, target: int, item: dict[str, Any], grafana_url: str = "") -> None:
    """Append the job's entry to its owner's marker and rewrite the block in its PR. Never fails the job."""
    try:
        owner, epic = owner_of(github, kind, target)
        state = github.read_marker(owner)[1]
        github.update_marker(owner, provenance=[*state.get("provenance", []), item])
        number = pull_request_of(github, kind, target, owner)
        if number is None:
            return
        block = block_for(github, owner, grafana_url=grafana_url, epic=epic)
        github.set_pull_request_body(number, with_block(github.pull_request(number).get("body") or "", block))
    except Exception as error:  # noqa: BLE001 - provenance is a report, the job's outcome stands
        log(f"provenance for {kind} #{target} not written: {error!r}")
