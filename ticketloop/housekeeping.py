"""The raw run data on the server: kept `TICKETLOOP_RAW_RETENTION_DAYS` (14), then deleted (ADR-0009).

What a job leaves under `projects/<name>/`: its directory per container run in `runs/` (every
primitive's input and output, agent streams and transcripts, gate output, evidence), its log in
`logs/`, its redacted transcript in `logs/transcripts/`, and the build logs in the core's `logs/`.
By then the monitoring stack holds what matters (logs and transcripts in Loki and traces in Tempo
for 90 days, metrics for 13 months), and the PR keeps the provenance.

At most once an hour (a stamp in the core's state directory), the tick removes every such file,
and every run directory whose newest file, older than the retention. A job that runs writes as it
goes, so nothing live is that old. It writes the sizes per project and kind for the dashboards
(`housekeeping.prom`, metrics.py). 0 days turns deleting off; the sizes are still written.
Never fails the loop.
"""

from __future__ import annotations

import shutil
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ticketloop import metrics
from ticketloop.config import Config, CoreConfig
from ticketloop.shell import log

STAMP = "housekeeping.stamp"
EVERY_SEC = 3600


@dataclass
class Report:
    # (project, kind) → bytes kept
    kept: dict[tuple[str, str], int] = field(default_factory=dict)
    removed_files: int = 0
    removed_bytes: int = 0


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file() and not item.is_symlink())


def _newest(path: Path) -> float:
    """The newest modification under `path` (itself included)."""
    newest = path.stat().st_mtime
    if path.is_dir():
        for item in path.rglob("*"):
            try:
                newest = max(newest, item.lstat().st_mtime)
            except OSError:
                continue
    return newest


def _entries(config: Config) -> Iterator[tuple[str, Path]]:
    """(kind, path) of everything raw a project keeps: run directories, job logs, transcripts."""
    if config.runs_dir.is_dir():
        yield from (("runs", path) for path in config.runs_dir.iterdir() if path.is_dir() and not path.is_symlink())
    if config.logs_dir.is_dir():
        yield from (("logs", path) for path in config.logs_dir.glob("*.log") if path.is_file())
        transcripts = config.logs_dir / "transcripts"
        if transcripts.is_dir():
            yield from (("transcripts", path) for path in transcripts.glob("*.jsonl") if path.is_file())


def sweep(entries: Sequence[tuple[str, str, Path]], *, retention_days: int, now: float) -> Report:
    """Remove what is older than the retention; `entries`: (project, kind, path)."""
    report = Report()
    cutoff = now - retention_days * 86400
    for project, kind, path in entries:
        try:
            size = _size(path)
            if retention_days > 0 and _newest(path) < cutoff:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
                report.removed_files += 1
                report.removed_bytes += size
                continue
            report.kept[(project, kind)] = report.kept.get((project, kind), 0) + size
        except OSError as error:
            log(f"housekeeping: {path}: {error!r}")
    return report


def report_text(report: Report, now: float) -> str:
    kept = [
        metrics.sample("ticketloop_raw_bytes", {"project": project, "kind": kind}, size)
        for (project, kind), size in sorted(report.kept.items())
    ]
    return metrics.render(
        [
            ("ticketloop_raw_bytes", "Raw run data kept on the server, by project and kind.", kept),
            (
                "ticketloop_raw_removed_bytes",
                "Raw run data the last sweep removed.",
                [metrics.sample("ticketloop_raw_removed_bytes", {}, report.removed_bytes)],
            ),
            (
                "ticketloop_housekeeping_last_run_timestamp_seconds",
                "When the last sweep ran.",
                [metrics.sample("ticketloop_housekeeping_last_run_timestamp_seconds", {}, round(now))],
            ),
        ]
    )


def run(core: CoreConfig, configs: Sequence[Config], *, now: float | None = None) -> None:
    """The hourly sweep over every project and the core's build logs; never a reason to stop the loop."""
    moment = time.time() if now is None else now
    stamp = core.state_dir / STAMP
    try:
        if stamp.is_file() and moment - stamp.stat().st_mtime < EVERY_SEC:
            return
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        entries = [(config.project, kind, path) for config in configs for kind, path in _entries(config)]
        if core.logs_dir.is_dir():
            entries += [("core", "logs", path) for path in core.logs_dir.glob("*.log") if path.is_file()]
        report = sweep(entries, retention_days=core.raw_retention_days, now=moment)
        if report.removed_files:
            log(
                f"housekeeping: removed {report.removed_files} raw entries ({report.removed_bytes // 1_000_000} MB) older than {core.raw_retention_days} days"
            )
        directory = metrics.metrics_dir()
        if directory is not None:
            metrics.write(directory, "housekeeping.prom", report_text(report, moment))
    except Exception as error:  # noqa: BLE001 - housekeeping never stops the loop
        log(f"housekeeping skipped: {error!r}")
