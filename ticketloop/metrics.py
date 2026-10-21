"""Live state as Prometheus text files, for the monitoring stack (ADR-0009). The loop never reads them.

The tick and every job are short-lived processes, so there is nothing to scrape. Each writes its
own file into `<root>/metrics/` instead, atomically; Alloy's textfile collector reads the directory
(server/monitoring). Without that directory nothing is written: monitoring is opt-in per server.

- A job writes `job__<project>__<job id>.prom` while it runs, rewritten at every step, and removes
  it at its end (`job_observer`, registered in observe.py).
- The tick writes `tick.prom`: projects, slots, model pauses, items waiting for a human, the runs
  firewall and its own heartbeat; and removes the files of jobs that are no longer live (a job
  stopped from outside never removes its own).
- `server/check-isolation.sh` writes `isolation.prom`.

Writing never fails the loop: errors are logged by the caller and swallowed.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ticketloop.model import NEEDS_HUMAN, Snapshot
from ticketloop.shell import run

FIREWALL_UNIT = "ticketloop-runs-firewall.service"
JOB_FILE_PREFIX = "job__"
SEPARATOR = "__"


def metrics_dir() -> Path | None:
    """`<root>/metrics`, if the operator created it; None: monitoring is off on this server."""
    root = Path(os.environ.get("TICKETLOOP_ROOT", "").strip() or "/opt/ticketloop")
    directory = root / "metrics"
    return directory if directory.is_dir() else None


def _escape(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def sample(name: str, labels: Mapping[str, Any], value: float) -> str:
    inner = ",".join(f'{key}="{_escape(val)}"' for key, val in labels.items())
    # Every digit: `:g` would cut a timestamp to six of them.
    number = str(int(value)) if float(value).is_integer() else repr(float(value))
    return f"{name}{{{inner}}} {number}" if inner else f"{name} {number}"


def render(families: Iterable[tuple[str, str, Sequence[str]]]) -> str:
    """(name, help, samples) per metric family, as the text exposition format; empty families are left out."""
    lines: list[str] = []
    for name, help_text, samples in families:
        if not samples:
            continue
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge", *samples]
    return "\n".join(lines) + "\n"


def write(directory: Path, name: str, text: str) -> None:
    """Atomically: the collector must never read half a file."""
    target = directory / name
    temporary = directory / f".{name}.{os.getpid()}.tmp"
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, target)


def job_file(project: str, job_id: str) -> str:
    return f"{JOB_FILE_PREFIX}{project}{SEPARATOR}{job_id}.prom"


# ── the job's own file ───────────────────────────────────────────────────────


@dataclass
class _Job:
    project: str
    kind: str
    target: int
    job_id: str
    run_id: str
    started: float
    runtime_max_sec: int
    # The step paths that are running, outermost first (flows nest: implement › gate › fix).
    steps: list[tuple[str, ...]] = field(default_factory=list)
    step_started: float = 0.0
    log_key: str = ""


# One job per process: the job unit runs exactly one (cli._job).
_current: _Job | None = None


def job_text(job: _Job) -> str:
    labels = {"project": job.project, "kind": job.kind, "target": job.target, "run_id": job.run_id}
    step = " › ".join(job.steps[-1]) if job.steps else ""
    return render(
        [
            ("ticketloop_job_running", "A job that runs now.", [sample("ticketloop_job_running", labels, 1)]),
            (
                "ticketloop_job_started_timestamp_seconds",
                "When the job started.",
                [sample("ticketloop_job_started_timestamp_seconds", labels, round(job.started))],
            ),
            (
                "ticketloop_job_runtime_max_seconds",
                "The job unit's run-time limit (RuntimeMaxSec).",
                [sample("ticketloop_job_runtime_max_seconds", labels, job.runtime_max_sec)],
            ),
            (
                "ticketloop_job_step_info",
                "The step the job is in now; log_key names its log in Loki.",
                [sample("ticketloop_job_step_info", {**labels, "step": step, "log_key": job.log_key}, 1)],
            ),
            (
                "ticketloop_job_step_started_timestamp_seconds",
                "When the current step started.",
                [sample("ticketloop_job_step_started_timestamp_seconds", labels, round(job.step_started or job.started))],
            ),
        ]
    )


def _log_key(log_path: Any) -> str:
    """`<key>` of `<logs>/<key>.<run id>.log`: the label the job's log carries in Loki."""
    return Path(log_path).name.split(".", 1)[0] if isinstance(log_path, (str, Path)) else ""


def job_observer(event: Any) -> None:
    """Keeps the job's file current: written at its start and at every step, removed at its end."""
    global _current
    directory = metrics_dir()
    if directory is None:
        return
    attrs = event.attrs
    if event.name == "job.started":
        _current = _Job(
            project=event.project,
            kind=str(attrs.get("kind", "")),
            target=int(attrs.get("target", 0)),
            job_id=str(attrs.get("job_id", "")),
            run_id=str(attrs.get("run_id", "")),
            started=time.time(),
            runtime_max_sec=int(attrs.get("runtime_max_sec", 0)),
        )
    elif _current is None:
        return
    elif event.name == "step.started":
        _current.steps.append(tuple(attrs.get("path") or ()))
        _current.step_started = time.time()
        _current.log_key = _log_key(attrs.get("log_path")) or _current.log_key
    elif event.name == "step.ended":
        path = tuple(attrs.get("path") or ())
        if path in _current.steps:
            _current.steps = _current.steps[: _current.steps.index(path)]
    elif event.name == "job.ended":
        (directory / job_file(_current.project, _current.job_id)).unlink(missing_ok=True)
        _current = None
        return
    else:
        return
    write(directory, job_file(_current.project, _current.job_id), job_text(_current))


# ── the tick's file ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ProjectState:
    name: str
    repo: str
    # Its configuration is invalid: the tick skips it (projects.load_all).
    paused: bool = False
    snapshot: Snapshot | None = None


def waiting_for_a_human(snap: Snapshot) -> list[tuple[str, int]]:
    """(kind, number) of every open item labelled needs-human."""
    items = [("ticket", ticket.number) for ticket in snap.tickets if NEEDS_HUMAN in ticket.issue.labels]
    items += [("pr", pr.number) for pr in snap.pull_requests if NEEDS_HUMAN in pr.labels]
    items += [("epic", epic.number) for epic in snap.epics if NEEDS_HUMAN in epic.issue.labels]
    return items


def tick_text(
    *,
    projects: Sequence[ProjectState],
    slots: int,
    live: Mapping[str, frozenset[str]],
    pauses: Mapping[str, float],
    firewall_active: bool | None,
    now: float,
    model_prices: Mapping[str, Mapping[str, float]] | None = None,
) -> str:
    project_info = [sample("ticketloop_project_info", {"project": p.name, "repo": p.repo, "paused": int(p.paused)}, 1) for p in projects]
    used = [sample("ticketloop_project_jobs_running", {"project": p.name}, len(live.get(p.name, ()))) for p in projects]
    human = [
        sample("ticketloop_needs_human", {"project": p.name, "repo": p.repo, "kind": kind, "item": number}, 1)
        for p in projects
        if p.snapshot is not None
        for kind, number in waiting_for_a_human(p.snapshot)
    ]
    paused = [
        sample("ticketloop_model_paused_until_timestamp_seconds", {"model": model}, round(until)) for model, until in sorted(pauses.items())
    ]
    families: list[tuple[str, str, Sequence[str]]] = [
        (
            "ticketloop_tick_last_success_timestamp_seconds",
            "When the last tick finished.",
            [sample("ticketloop_tick_last_success_timestamp_seconds", {}, round(now))],
        ),
        ("ticketloop_slots_total", "Job slots of all projects together.", [sample("ticketloop_slots_total", {}, slots)]),
        (
            "ticketloop_slots_used",
            "Slots held by live jobs.",
            [sample("ticketloop_slots_used", {}, sum(len(jobs) for jobs in live.values()))],
        ),
        ("ticketloop_project_info", "A registered project; paused=1 while its configuration is invalid.", project_info),
        ("ticketloop_project_jobs_running", "Live jobs per project.", used),
        ("ticketloop_needs_human", "An open item labelled needs-human.", human),
        ("ticketloop_model_paused_until_timestamp_seconds", "A model paused for every project after it hit its quota, until then.", paused),
    ]
    # Labels as on the token counters (tracing.py), so a dashboard can join the two.
    price_samples = [
        sample("ticketloop_model_price_usd_per_mtoken", {"gen_ai_request_model": model, "ticketloop_token_type": kind}, value)
        for model, entry in sorted((model_prices or {}).items())
        for kind, value in sorted(entry.items())
    ]
    families.append(
        ("ticketloop_model_price_usd_per_mtoken", "Price per million tokens for the shadow price (prices.yaml).", price_samples)
    )
    if firewall_active is not None:
        families.append(
            (
                "ticketloop_runs_firewall_active",
                "The run network's egress firewall unit is active.",
                [sample("ticketloop_runs_firewall_active", {}, int(firewall_active))],
            )
        )
    return render(families)


def firewall_active() -> bool | None:
    """Whether the runs firewall (a system unit, provision.sh) is active; None where systemctl is missing."""
    try:
        return run(["systemctl", "is-active", "--quiet", FIREWALL_UNIT], check=False).returncode == 0
    except OSError:
        return None


def remove_stale_jobs(directory: Path, live: Mapping[str, frozenset[str]]) -> None:
    """Files of jobs that are not live: their unit was stopped from outside, the job never cleaned up."""
    for path in directory.glob(f"{JOB_FILE_PREFIX}*.prom"):
        project, _, job_id = path.name[len(JOB_FILE_PREFIX) : -len(".prom")].partition(SEPARATOR)
        if job_id not in live.get(project, frozenset()):
            path.unlink(missing_ok=True)


def write_tick(
    *,
    projects: Sequence[ProjectState],
    slots: int,
    live: Mapping[str, frozenset[str]],
    pauses: Mapping[str, float],
    now: float,
    model_prices: Mapping[str, Mapping[str, float]] | None = None,
) -> None:
    """`live` must be read after the tick launched its jobs, or a just-started job's file would go."""
    directory = metrics_dir()
    if directory is None:
        return
    remove_stale_jobs(directory, live)
    write(
        directory,
        "tick.prom",
        tick_text(
            projects=projects, slots=slots, live=live, pauses=pauses, firewall_active=firewall_active(), now=now, model_prices=model_prices
        ),
    )
