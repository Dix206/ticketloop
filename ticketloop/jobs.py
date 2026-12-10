"""Jobs run as transient systemd user units, so a tick never waits for an agent.

Liveness is asked from systemd directly: a unit that is not active is not running,
whatever a label on GitHub claims. That is what crash recovery relies on.

Unit names carry the project: `ticketloop-job-<project>-<kind>.<target>`.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from ticketloop.config import Config
from ticketloop.model import CHAINS, Action
from ticketloop.shell import log, run

JOB_PREFIX = "ticketloop-job-"
# Not under JOB_PREFIX: a follow-up tick is no job and holds no slot.
FOLLOW_UP_PREFIX = "ticketloop-tick-after-"
TIMER_UNIT = "ticketloop.timer"
TOOLS_DIR = Path(__file__).resolve().parents[1]


def env_file() -> Path:
    """The core settings systemd loads into every unit."""
    return Path(os.environ.get("TICKETLOOP_ROOT", "").strip() or "/opt/ticketloop") / "config.env"


def unit_prefix(project: str) -> str:
    return f"{JOB_PREFIX}{project}-"


def live_jobs(project: str) -> frozenset[str]:
    """Live job ids (`<kind>.<target>`) of one project."""
    prefix = unit_prefix(project)
    result = run(
        [
            "systemctl",
            "--user",
            "list-units",
            f"{prefix}*",
            "--state=active,activating,reloading,deactivating",
            "--no-legend",
            "--plain",
        ],
        check=False,
    )
    jobs = set()
    for line in result.stdout.splitlines():
        unit = line.split()[0] if line.strip() else ""
        if unit.startswith(prefix) and unit.endswith(".service"):
            jobs.add(unit[len(prefix) : -len(".service")])
    return frozenset(jobs)


def systemd_run(unit: str, args: list[str], *properties: str) -> list[str]:
    """`systemd-run` for `python3 -m ticketloop <args>` as a transient user unit."""
    cmd = [
        "systemd-run",
        "--user",
        "--collect",
        "--quiet",
        f"--unit={unit}",
        f"--working-directory={TOOLS_DIR}",
        f"--setenv=PYTHONPATH={TOOLS_DIR}",
        # Units start with the user manager's environment, not ours: without PATH the job
        # finds neither Node 24/pnpm nor opencode or claude under ~/.local.
        f"--setenv=PATH={os.environ.get('PATH', '')}",
        *(f"--property={value}" for value in properties),
    ]
    if env_file().is_file():
        cmd.append(f"--property=EnvironmentFile={env_file()}")
    return [*cmd, sys.executable, "-m", "ticketloop", *args]


def wait_until_gone(project: str, job_id: str, *, timeout_sec: float = 120, poll_sec: float = 2) -> bool:
    """Wait for the job's unit to end; False if it is still live after `timeout_sec`.

    A follow-up tick starts while the job that started it is still in its last lines. Until its
    unit is gone, launching the same job id again (review → review-fix pushes, then review is
    next) would fail in systemd-run with "unit already exists".
    """
    deadline = time.monotonic() + timeout_sec
    while job_id in live_jobs(project):
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_sec)
    return True


# The counters a job keeps in the marker comment (flows.py): the tick reads them in the PR workflow's questions.
COUNTERS: dict[str, tuple[str, ...]] = {
    "implement-issue": (),
    "implement-subissue": (),
    "epic-finish": ("finish_attempts",),
    "resolve": ("resolver_attempts",),
    "pipeline-error-fix": ("fix_attempts", "fix_rounds"),
    "fix-comments": ("comment_rounds",),
    "review": (),
    "pr-describe": ("described",),
    "live-review": ("live", "live_attempts"),
    "sentry-triage": ("retry_after",),
}

# Jobs that always run a second agent step after the first: the refactoring of a standalone task.
TWO_STEPS = frozenset({"implement-issue"})


def runtime_max_sec(kind: str, config: Config) -> int:
    """The unit's limit: one step's, twice for a job that may run a second step (model.CHAINS) or always does."""
    return config.agent_timeout_sec * 3 * (2 if kind in CHAINS or kind in TWO_STEPS else 1)


def launch(action: Action, config: Config) -> None:
    unit = f"{unit_prefix(config.project)}{action.job_id}"
    args = ["job", "--project", config.project, action.kind, str(action.target), "--extra", json.dumps(action.extra)]
    log(f"launch {unit}")
    run(systemd_run(unit, args, f"RuntimeMaxSec={runtime_max_sec(action.kind, config)}"))


def follow_up(project: str, job_id: str) -> None:
    """A tick right after a job, so its next step does not wait for the timer (up to 5 min).

    Called from the job's last lines, while its own unit is still active: the tick is told which
    job finished and waits until that unit is gone (wait_until_gone), or it would see the target
    busy and start nothing. Its own unit, so it outlives the job's. A job stopped from outside
    (`systemctl stop`, OOM, RuntimeMaxSec) never gets here; the timer picks up after it. With the
    timer stopped the loop is paused, and stays so. Never fails the job.
    """
    try:
        if run(["systemctl", "--user", "is-active", "--quiet", TIMER_UNIT], check=False).returncode != 0:
            log(f"{TIMER_UNIT} not active: no follow-up tick")
            return
        unit = f"{FOLLOW_UP_PREFIX}{project}-{job_id}"
        result = run(systemd_run(unit, ["tick", "--finished", f"{project}:{job_id}"]), check=False)
    except Exception as error:  # noqa: BLE001 - the timer ticks anyway
        log(f"follow-up tick not started: {error!r}")
        return
    if result.returncode != 0:
        log(f"follow-up tick not started: {(result.stderr or result.stdout).strip()[-300:]}")
