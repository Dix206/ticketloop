"""Read-only view of running jobs in herdr: one workspace per job that follows its log.

Open herdr (or herdr-web-ui) and every job is there as `<project> · <job id>`, its pane running
`tail -F` on the job log. Nothing in it controls the run; the agents run headless in their
container. A finished job's workspace stays until the next job starts, so the outcome can
still be read; then workspaces of jobs that are no longer live are closed.

herdr is pre-1.0 (checked against 0.9.3): every herdr call lives here, and none of them may
fail a job.
"""

from __future__ import annotations

import json
from pathlib import Path

from ticketloop.config import Config
from ticketloop.shell import log, run

STEP_SEPARATOR = " → "


def show(config: Config, job_id: str, log_path: Path, live_jobs: frozenset[str], *, step: str = "") -> None:
    """The job's workspace; with `step`, one more for a step besides the job's own (`job → step`)."""
    if not config.herdr_mirror:
        return
    try:
        if not step:
            # Jobs no longer live, and an earlier run of this same job.
            _close_finished(config, live_jobs - {job_id})
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.touch()
        label = label_prefix(config) + job_id + (f"{STEP_SEPARATOR}{step}" if step else "")
        created = _herdr(["workspace", "create", "--cwd", str(log_path.parent), "--label", label, "--no-focus"])
        pane_id = created["root_pane"]["pane_id"]
        _herdr(["pane", "run", pane_id, "tail", "-n", "+1", "-F", str(log_path)])
    except Exception as error:  # noqa: BLE001 - the mirror is a convenience, never a reason to fail a job
        log(f"herdr mirror unavailable: {error}")


def label_prefix(config: Config) -> str:
    """Each project closes the finished workspaces under its own prefix only; all share one herdr."""
    return f"{config.project} · "


def _close_finished(config: Config, keep: frozenset[str]) -> None:
    prefix = label_prefix(config)
    for item in _herdr(["workspace", "list"]).get("workspaces", []):
        label = item.get("label") or ""
        if label.startswith(prefix) and label.removeprefix(prefix).split(STEP_SEPARATOR)[0] not in keep:
            run(["herdr", "workspace", "close", item["workspace_id"]], check=False)


def _herdr(args: list[str]) -> dict:
    """herdr prints {"result": …} or {"error": {"code": …}}."""
    result = run(["herdr", *args], check=False, timeout=30)
    value = json.loads(result.stdout or result.stderr or "{}")
    if "error" in value:
        raise RuntimeError(f"herdr {args[0]} {args[1] if len(args) > 1 else ''}: {value['error']}")
    return value.get("result", {})
