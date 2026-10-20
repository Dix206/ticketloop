"""What the supervisor hands a container run in `/job/context.json`.

One context per container run (a job's step, e.g. `implement` or the `sync` before it). The
supervisor's executor then calls the runner's primitives one by one (primitives.py); each call
reads this context plus its own input. The container has no GitHub access: everything a step
needs from GitHub is in here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from runner import project as P
from runner.agents import Agents

MIRROR = Path("/mirror")
WORK = Path("/vol/work")
JOB_DIR = Path("/job")


@dataclass(frozen=True)
class Job:
    kind: str
    run_id: str
    repo: str
    develop: str
    settings: dict[str, Any]
    inputs: dict[str, Any]
    work: Path = WORK
    job_dir: Path = JOB_DIR
    project: P.Project = field(default_factory=P.Project)

    @property
    def agents(self) -> Agents:
        return Agents(
            job_dir=self.job_dir,
            claude_model=self.settings["claude_model"],
            timeout_sec=int(self.settings["agent_timeout_sec"]),
            models=self.settings.get("models") or {},
        )


def load(path: Path) -> Job:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Job(
        kind=data["kind"],
        run_id=data["run_id"],
        repo=data["repo"],
        develop=data["develop"],
        settings=data["settings"],
        inputs=data["inputs"],
        project=P.from_context(data.get("project"), data.get("prompt_slots")),
    )
