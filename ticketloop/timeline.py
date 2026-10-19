"""What ran on a ticket or epic and how long it took: one table comment, rewritten after every job.

Every job leaves one entry in the marker of the issue it belongs to: a ticket for its own jobs
and its PR's, the epic for the epic end. The ticket comment lists those entries; the epic
comment sums up its sub-tickets and lists the epic's own jobs. Only job run time counts towards
the totals; the time a job waited (for the tick, a slot or CI) is shown per row, from the gap to
the job before it. Per container run it also shows how long the container took to be ready
(adopted warm, started cold, or inherited from the step before in the same job) and the
runner's clone and install time.
"""

from __future__ import annotations

import time
from typing import Any

from ticketloop import contract
from ticketloop.github import GitHub
from ticketloop.shell import log

TAG = "<!-- veridu-timeline -->"

LABELS = {
    "implement": "Implementierung",
    "review": "Review",
    "review-fix": "Review-Nachbesserung",
    "resolve": "Konfliktlösung",
    "pr-finish": "branch-review",
    "pr-fix": "CI-Fix-Runde",
    "pr-describe": "PR-Beschreibung",
    "pr-live-verify": "Live-Verifikation",
    "epic-finish": "branch-review",
    "epic-fix": "CI-Fix-Runde",
    "epic-sync": "Sync mit develop",
    "epic-describe": "PR-Beschreibung",
    "live-verify": "Live-Verifikation",
}
EPIC_KINDS = frozenset({"epic-finish", "epic-fix", "epic-sync", "epic-describe", "live-verify"})
PR_KINDS = frozenset({"review", "review-fix", "resolve", "pr-finish", "pr-fix", "pr-describe", "pr-live-verify"})


def duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return "–"
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def run_record(
    *,
    step: str,
    seconds: float,
    ok: bool,
    kind: str,
    extra: dict[str, Any],
    ready_sec: float | None = None,
    container: str = "",
) -> dict[str, Any]:
    """One container run inside a job, from its (untrusted) result and the supervisor's own timing."""
    raw_gate = extra.get("gate")
    gate = raw_gate if isinstance(raw_gate, dict) else {}
    rounds = []
    for entry in gate.get("rounds") or []:
        if not isinstance(entry, dict):
            continue
        steps = [
            {"step": str(s.get("step", "?"))[:40], "sec": s.get("sec")}
            for s in entry.get("steps") or []
            if isinstance(s, dict)
        ]
        rounds.append({k: entry.get(k) for k in ("round", "fix_sec", "check_sec", "red", "flaky")} | {"steps": steps})
    record: dict[str, Any] = {"step": step, "sec": round(seconds), "ok": ok, "kind": kind}
    if isinstance(extra.get("agent_sec"), (int, float)):
        record["agent_sec"] = round(extra["agent_sec"])
    if rounds:
        record["rounds"] = rounds
    if container:
        # warm (adopted from prewarm), kalt (started for this job) or geerbt (a step before ran in it)
        record["container"] = container
    if ready_sec is not None:
        record["ready_sec"] = round(ready_sec)
    raw_prepare = extra.get("prepare_sec")
    raw_prepare = raw_prepare if isinstance(raw_prepare, dict) else {}
    prepare = {phase: round(raw_prepare[phase]) for phase in ("clone", "install") if isinstance(raw_prepare.get(phase), (int, float))}
    if prepare:
        record["prepare_sec"] = prepare
    return record


def entry(*, kind: str, started: float, ended: float, result: str, runs: list[dict[str, Any]]) -> dict[str, Any]:
    return {"job": kind, "start": round(started), "sec": round(ended - started), "result": result, "runs": runs}


def default_result(runs: list[dict[str, Any]], crashed: bool) -> str:
    if crashed:
        return "💥 abgestürzt"
    if not runs:
        return "–"
    last = runs[-1]
    return "✅" if last.get("ok") else f"❌ `{last.get('kind') or 'rot'}`"


# ── rendering ────────────────────────────────────────────────────────────────


def _start(value: Any) -> str:
    return time.strftime("%d.%m. %H:%M", time.localtime(value)) if isinstance(value, (int, float)) else "–"


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _waited(previous: dict[str, Any] | None, item: dict[str, Any]) -> Any:
    """Seconds between the end of the job before and the start of this one, if both are known."""
    if previous is None:
        return None
    start, sec, next_start = previous.get("start"), previous.get("sec"), item.get("start")
    if not (isinstance(start, (int, float)) and isinstance(sec, (int, float)) and isinstance(next_start, (int, float))):
        return None
    return next_start - start - sec


def _job_table(entries: list[dict[str, Any]]) -> list[str]:
    rows = ["| # | Schritt | Start | gewartet | Dauer | Ergebnis |", "| --- | --- | --- | --- | --- | --- |"]
    for index, item in enumerate(entries, 1):
        previous = entries[index - 2] if index > 1 else None
        rows.append(
            f"| {index} | {LABELS.get(item.get('job', ''), item.get('job', '?'))} | {_start(item.get('start'))} "
            f"| {duration(_waited(previous, item))} | {duration(item.get('sec'))} | {_cell(item.get('result', ''))} |"
        )
    return rows


def _container_details(entries: list[dict[str, Any]]) -> list[str]:
    """Per container run: warm, cold or inherited, time until ready, clone and install, agent, total."""
    rows: list[str] = []
    for index, item in enumerate(entries, 1):
        for run in item.get("runs") or []:
            if not isinstance(run, dict) or "container" not in run:
                continue
            raw_prepare = run.get("prepare_sec")
            prepare = raw_prepare if isinstance(raw_prepare, dict) else {}
            rows.append(
                f"| {index} | `{_cell(run.get('step', '?'))}` | {_cell(run['container'])} "
                f"| {duration(run.get('ready_sec'))} | {duration(prepare.get('clone'))} | {duration(prepare.get('install'))} "
                f"| {duration(run.get('agent_sec'))} | {duration(run.get('sec'))} |"
            )
    if not rows:
        return []
    return [
        "",
        "<details><summary>Container-Zeiten je Lauf</summary>",
        "",
        "| # | Lauf | Container | bereit nach | Klonen | Installieren | Agent | gesamt |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        *rows,
        "",
        "</details>",
    ]


def _gate_details(entries: list[dict[str, Any]]) -> list[str]:
    """Per job: agent time, and per gate round fixer, check and every check step."""
    blocks: list[str] = []
    for index, item in enumerate(entries, 1):
        lines: list[str] = []
        for run in item.get("runs") or []:
            if not isinstance(run, dict):
                continue
            head = f"`{run.get('step', '?')}` {duration(run.get('sec'))}"
            if run.get("agent_sec"):
                head += f", davon Agent {duration(run.get('agent_sec'))}"
            if not run.get("rounds"):
                continue
            lines += [head, "", "| Runde | Fixer | Prüfung | rot | flaky | Schritte |", "| --- | --- | --- | --- | --- | --- |"]
            for entry_ in run["rounds"]:
                label = str(entry_.get("round", "?"))
                if label == "0":
                    label = "0 (CI-Fix)" if entry_.get("fix_sec") else "0 (Prüfdurchgang)"
                steps = " · ".join(f"{s.get('step')} {duration(s.get('sec'))}" for s in entry_.get("steps") or [])
                lines.append(
                    f"| {label} | {duration(entry_.get('fix_sec'))} | {duration(entry_.get('check_sec'))} "
                    f"| {entry_.get('red', '–')} | {entry_.get('flaky', '–')} | {_cell(steps or '–')} |"
                )
            lines.append("")
        if lines:
            blocks += [f"**{index} · {LABELS.get(item.get('job', ''), item.get('job', '?'))}**", "", *lines]
    if not blocks:
        return []
    return ["", "<details><summary>Gate-Zeiten je Schritt</summary>", "", *blocks, "</details>"]


def total(entries: list[dict[str, Any]]) -> int:
    return sum(item.get("sec") or 0 for item in entries if isinstance(item.get("sec"), (int, float)))


def render_ticket(number: int, entries: list[dict[str, Any]]) -> str:
    lines = [TAG, f"### ⏱️ Ablauf #{number}", "", *_job_table(entries), ""]
    lines.append(f"**Gesamt: {duration(total(entries))}** (Laufzeit der Jobs, ohne Wartezeit; wird nach jedem Job aktualisiert)")
    lines += _gate_details(entries)
    lines += _container_details(entries)
    return "\n".join(lines)


def render_epic(number: int, subs: list[dict[str, Any]], entries: list[dict[str, Any]]) -> str:
    """`subs`: number, title, state and timeline of every sub-ticket."""
    lines = [TAG, f"### ⏱️ Ablauf Epic #{number}", "", "#### Sub-Tickets", ""]
    lines += ["| Ticket | Titel | Jobs | Fix-Runden | Dauer | Stand |", "| --- | --- | --- | --- | --- | --- |"]
    for sub in subs:
        timeline = sub.get("timeline") or []
        fixes = sum(
            len(run.get("rounds") or []) - 1
            for item in timeline
            for run in item.get("runs") or []
            if isinstance(run, dict) and run.get("rounds")
        )
        lines.append(
            f"| #{sub['number']} | {_cell(sub.get('title', ''))} | {len(timeline)} | {max(fixes, 0)} "
            f"| {duration(total(timeline))} | {'✅ erledigt' if sub.get('state') == 'closed' else 'offen'} |"
        )
    subs_total = sum(total(sub.get("timeline") or []) for sub in subs)
    lines += ["", "#### Epic-Abschluss", ""]
    lines += [*_job_table(entries), ""] if entries else ["(noch nichts gelaufen)", ""]
    lines.append(
        f"**Gesamt: {duration(subs_total + total(entries))}** (Sub-Tickets {duration(subs_total)}, "
        f"Epic-Abschluss {duration(total(entries))}; Laufzeit der Jobs, ohne Wartezeit). "
        "Details je Sub-Ticket stehen in dessen Ablauf-Kommentar."
    )
    lines += _gate_details(entries)
    lines += _container_details(entries)
    return "\n".join(lines)


# ── recording ────────────────────────────────────────────────────────────────


def owner_of(github: GitHub, kind: str, target: int) -> int:
    """The issue a job's entry belongs to: the epic, the ticket behind a PR, or the PR itself."""
    if kind in PR_KINDS:
        issue = contract.issue_number_of_branch(github.pull_request(target)["head"]["ref"])
        return issue if issue is not None else target
    return target


def record(github: GitHub, *, kind: str, target: int, item: dict[str, Any]) -> None:
    """Append the job's entry and rewrite the table comments. Never fails the job."""
    try:
        owner = owner_of(github, kind, target)
        state = github.read_marker(owner)[1]
        timeline = [*state.get("timeline", []), item]
        github.update_marker(owner, timeline=timeline)
        if kind in EPIC_KINDS:
            refresh_epic(github, owner)
            return
        github.upsert_tagged_comment(owner, TAG, render_ticket(owner, timeline))
        parent = github.parent(owner)
        if parent:
            refresh_epic(github, parent["number"])
    except Exception as error:  # noqa: BLE001 - the timeline is a report, the job's outcome stands
        log(f"timeline for {kind} #{target} not written: {error!r}")


def refresh_epic(github: GitHub, epic: int) -> None:
    subs = [
        {
            "number": sub["number"],
            "title": sub.get("title", ""),
            "state": sub.get("state"),
            "timeline": github.read_marker(sub["number"])[1].get("timeline", []),
        }
        for sub in github.sub_issues(epic)
    ]
    entries = github.read_marker(epic)[1].get("timeline", [])
    github.upsert_tagged_comment(epic, TAG, render_epic(epic, subs, entries))
