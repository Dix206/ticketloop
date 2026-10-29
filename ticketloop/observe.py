"""Observers: what the tick decided and how jobs and their steps went, as events.

`emit` hands every event to every registered observer. One writes the log: a line per job and
container run in the supervisor log, a line per step in the job's own log (what Grafana's live
log shows). Three feed the monitoring stack (ADR-0009): the job's live state as a text file
(metrics.job_observer), the job as an OpenTelemetry trace (tracing.job_observer) and the agents'
redacted transcripts (transcripts.job_observer). A job's provenance (provenance.py) is written
by the job itself at its end.

Events:

- `tick.decided`: project, kind, target, detail
- `job.started` / `job.ended`: project, kind, target, run_id (+ job_id, runtime_max_sec at the start; seconds, result, crashed at the end)
- `segment.started` / `segment.ended`: one container run of a job (kind, key, + seconds, ok, outcome)
- `step.started` / `step.ended`: path (e.g. implement › gate › fix) (+ does at the start; outcome, seconds at the end)
- `agent.ended`: what an agent call used and did, as the run reported it (usage, transcript path, transcripts on/off, log_dir)
- `checks.ended`: the gate checks one primitive ran, in order, as the run reported them (checks: check, app, sec)

An observer must never fail the loop: its errors are logged and swallowed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ticketloop import metrics, tracing, transcripts
from ticketloop.shell import log


@dataclass(frozen=True)
class Event:
    name: str
    project: str
    attrs: dict[str, Any] = field(default_factory=dict)


Observer = Callable[[Event], None]


def _seconds(value: Any) -> str:
    return f"{round(value)}s" if isinstance(value, (int, float)) else "?"


def log_observer(event: Event) -> None:
    """Steps into the job's log, jobs and container runs into the supervisor log."""
    attrs = event.attrs
    if event.name == "step.ended":
        line = f"[ticketloop] step {' › '.join(attrs.get('path') or ())}: {attrs.get('outcome')} ({_seconds(attrs.get('seconds'))})"
        log_path = attrs.get("log_path")
        if isinstance(log_path, Path):
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        else:
            log(line)
    elif event.name == "segment.ended":
        log(f"{event.project}: {attrs.get('kind')} in the container: {attrs.get('outcome')} ({_seconds(attrs.get('seconds'))})")
    elif event.name == "job.ended":
        log(
            f"{event.project}: job {attrs.get('kind')} #{attrs.get('target')} ended: {attrs.get('result')} ({_seconds(attrs.get('seconds'))})"
        )


# transcripts after tracing: it records the span ids of the agent call tracing just reported.
OBSERVERS: list[Observer] = [log_observer, metrics.job_observer, tracing.job_observer, transcripts.job_observer]


def emit(name: str, project: str, **attrs: Any) -> None:
    event = Event(name=name, project=project, attrs=attrs)
    for observer in list(OBSERVERS):
        try:
            observer(event)
        except Exception as error:  # noqa: BLE001 - observing never stops the loop
            log(f"observer {getattr(observer, '__name__', observer)!r} failed on {name}: {error!r}")
