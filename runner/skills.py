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
    """The prompt paragraph that hands the agent the project's skill for `task`; empty when the project names none."""
    path = job.project.skill(task, ticket_type)
    if not path:
        return ""
    name = posixpath.basename(path).removesuffix(".md")
    copy = materialize(path, job.develop, job.work)
    if copy is None:
        entry = path if path.endswith(".md") else f"{path}/SKILL.md"
        return f"\nWork by the project's skill `{name}`: read `{entry}` completely before you start, and follow it.\n"
    if copy.is_file():
        return (
            f"\nWork by the project's skill `{name}`: read `{copy}` completely before you start, and follow it. "
            f"It is `{path}` as on `{job.develop}`; this checkout's copy may differ on this branch and does not count.\n"
        )
    return (
        f"\nWork by the project's skill `{name}`: read `{copy}/SKILL.md` completely before you start, and follow it. "
        f"That directory is `{path}` as on `{job.develop}`: read the skill's instructions and reference files there, "
        "not in this checkout's copy, which may differ on this branch. Commands the skill names run in this checkout, "
        "as it writes them.\n"
    )
