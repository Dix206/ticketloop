"""The project's skills as the agents read them: copies taken from the integration branch.

project.yaml `skills` names a skill per task, at any path of the repository: a directory with a
SKILL.md (copied whole, with its reference files) or one Markdown file. The supervisor resolved
symlinks on the path. The agent is told to read the copy from /mirror's integration branch,
placed in the workspace's git directory (readable by every role, the read-only reviewer
included, and never committed), not the checkout's: a branch under work must not rewrite the
instructions it is built, judged or verified by. Commands a skill names still run in the
checkout, as the skill writes them.
"""

from __future__ import annotations

import posixpath
from pathlib import Path

from runner.agents import scratch_dir
from runner.context import MIRROR, Job
from runner.shell import log, run


def materialize(path: str, develop: str, workspace: Path) -> Path | None:
    """The skill at `path` as on `origin/<develop>`, copied under the workspace's git directory; None if not there."""
    root = scratch_dir(workspace) / "skills"
    target = root / path
    run(["rm", "-rf", "--", str(target)])
    root.mkdir(parents=True, exist_ok=True)
    tar = root / ".export.tar"
    archived = run(["git", "-C", str(MIRROR), "archive", "--format=tar", "-o", str(tar), f"origin/{develop}", "--", path], check=False)
    if archived.returncode != 0:
        log(f"skill {path} not on origin/{develop}; the agent reads the checkout's copy")
        return None
    run(["tar", "-xf", str(tar), "-C", str(root)])
    tar.unlink()
    return target


def instruction(job: Job, task: str, ticket_type: str = "") -> str:
    """The sentence that hands the agent the project's skill for `task`; empty when the project names none."""
    path = job.project.skill(task, ticket_type)
    if not path:
        return ""
    name = posixpath.basename(path).removesuffix(".md")
    copy = materialize(path, job.develop, job.work)
    only = " Read no other skill and no other document unless this one or the task names it."
    if copy is None:
        entry = path if path.endswith(".md") else f"{path}/SKILL.md"
        return f"Read the project's skill `{name}` completely before anything else, and work by it: `{entry}`.{only}"
    if copy.is_file():
        return (
            f"Read the project's skill `{name}` completely before anything else, and work by it: `{copy}`. "
            f"That copy is `{path}` as on `{job.develop}`, and it is the one that counts.{only}"
        )
    return (
        f"Read the project's skill `{name}` completely before anything else, and work by it: `{copy}/SKILL.md`, with the "
        f"reference files next to it. That copy is `{path}` as on `{job.develop}`, and it is the one that counts; the "
        f"commands it names run in this checkout.{only}"
    )
