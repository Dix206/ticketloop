"""The workspace inside the run container: clone, branches, commits, merges, trusted scripts.

Container layout:
  /mirror     read-only: the supervisor's trusted clone (origin/* = GitHub as of its last fetch)
  /vol        the container's own volume, removed with it: the pnpm store (entrypoint.sh copies it
              in from the image) and the workspaces. Store and workspace must share one real
              filesystem: on the image's overlay every hardlink copies, and install takes 20 min.
  /vol/work   this run's workspace, cloned from /mirror
  /job        read-write, on the host: context.json, every primitive's input and output, agent
              and gate output, evidence/

Commits stay in /vol/work; the supervisor takes them out as a git bundle and pushes them itself.
"""

from __future__ import annotations

import fnmatch
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from runner import project as P
from runner import roles
from runner import services as test_services
from runner.checks import TRUSTED_DIR, tool_cache
from runner.context import MIRROR, WORK
from runner.shell import log, run

# A second checkout of develop, for telling pre-existing CI failures apart (pr-fix).
DEVELOP_TREE = Path("/vol/develop")


def git(*args: str, check: bool = True) -> str:
    return run(["git", "-C", str(WORK), *args], check=check).stdout.strip()


def prepare(*, branch: str | None, start: str, install: bool = True, services: bool = False) -> dict[str, float]:
    """Fresh /vol/work at `start` (e.g. origin/epic/x). With `branch`, (re)create that local branch there.
    With `services`, also start the services the tests need, so the agent's own test runs find them.

    Returns the seconds spent cloning, installing and starting the services."""
    took: dict[str, float] = {}
    started = time.monotonic()
    run(["rm", "-rf", "--", str(WORK)])
    run(["git", "clone", "--quiet", "--no-checkout", str(MIRROR), str(WORK)])
    git("config", "remote.origin.fetch", "+refs/remotes/origin/*:refs/remotes/origin/*")
    git("fetch", "--quiet", "--prune", "origin")
    if branch is None:
        git("checkout", "--quiet", "--detach", start)
    else:
        git("checkout", "--quiet", "-B", branch, start)
    copy_env_files(WORK)
    took["clone"] = time.monotonic() - started
    if install:
        started = time.monotonic()
        install_dependencies(WORK)
        took["install"] = time.monotonic() - started
    if services and test_services.up_command(WORK) is not None:
        started = time.monotonic()
        test_services.up(WORK)
        took["services"] = time.monotonic() - started
    return took


def copy_env_files(root: Path) -> None:
    """The trusted clone's untracked env files (e.g. `.env.e2e`), as on a developer machine."""
    for app in P.active().apps:
        for source in (MIRROR / app.dir).glob(".env*"):
            if source.is_file() and source.name != ".env.example":
                run(["cp", "--", str(source), str(root / app.dir / source.name)])


def install_dependencies(root: Path, apps: Iterable[str] | None = None) -> None:
    wanted = set(apps) if apps is not None else None
    for app in P.active().apps:
        if not app.install or (wanted is not None and app.name not in wanted):
            continue
        app_dir = root / app.dir
        if (app_dir / "pnpm-lock.yaml").is_file():
            log(f"pnpm install in {app.dir}")
            # --prefer-offline: the image carries a pnpm store fetched from the lockfiles.
            run(["pnpm", "install", "--frozen-lockfile", "--prefer-offline"], cwd=app_dir)
        link_vitest_cache(app_dir, app.name)


def link_vitest_cache(app_dir: Path, app: str) -> None:
    """vitest's cache (`node_modules/.vite`) on the cache volume: warm for the gate and for the agents' own runs."""
    link = app_dir / "node_modules" / ".vite"
    if not (app_dir / "node_modules").is_dir() or link.exists() or link.is_symlink():
        return
    link.symlink_to(tool_cache("vitest", app))


def setup(*, models: Mapping[str, str], protected: Sequence[str], develop: str, git_name: str, git_email: str) -> None:
    """Once per container run: git identity, the core's roles with the project's models, the trusted paths."""
    if git_name and git_email:
        run(["git", "config", "--global", "user.name", git_name])
        run(["git", "config", "--global", "user.email", git_email])
    roles.install(models, protected)
    export_trusted(develop)


def export_trusted(develop: str, target: Path = TRUSTED_DIR) -> None:
    """The project's trusted paths (its check scripts) from the integration branch of /mirror.

    The checks a run is judged by come from here, never from the branch under work.
    """
    run(["rm", "-rf", "--", str(target)])
    target.mkdir(parents=True, exist_ok=True)
    tar = target / ".export.tar"
    for path in P.active().trusted_paths:
        if (
            run(
                ["git", "-C", str(MIRROR), "archive", "--format=tar", "-o", str(tar), f"origin/{develop}", "--", path], check=False
            ).returncode
            != 0
        ):
            log(f"trusted path {path} not on origin/{develop}; skipped")
            continue
        run(["tar", "-xf", str(tar), "-C", str(target)])
        tar.unlink()


def commit_all(message: str) -> bool:
    git("add", "-A")
    if not git("status", "--porcelain"):
        return False
    git("commit", "-m", message)
    return True


def commits_ahead(base_ref: str) -> int:
    return int(git("rev-list", "--count", f"{base_ref}..HEAD"))


# GitHub refuses a push that creates or changes a file here unless the token has the `workflow` scope, which the
# loop's token lacks on purpose: CI judges the agents' work, so they must not change it.
WORKFLOWS = ".github/workflows"
# Where an agent describes a workflow change it needs but must not make (tasks.workflow_rule), in its job directory.
WORKFLOW_NOTE = "workflow-change.md"


def hold_workflows(upstream: str) -> tuple[list[str], str]:
    """Take changes to the workflow files out of the commits since `upstream`; returns the files and their diff.

    The commits after `upstream` (after the last merge among them: a merge brings in what its base already has)
    become one commit without those changes, so the branch can be pushed; a human brings the diff in. Nothing
    changes when no workflow file changed."""
    start = git("rev-list", "--merges", "-n", "1", f"{upstream}..HEAD") or git("rev-parse", upstream)
    files = git("diff", "--name-only", start, "HEAD", "--", WORKFLOWS).splitlines()
    if not files:
        return [], ""
    patch = git("diff", start, "HEAD", "--", WORKFLOWS)
    messages = [text.strip() for text in git("log", "--reverse", "--format=%B%x00", f"{start}..HEAD").split("\0") if text.strip()]
    git("reset", "--soft", start)
    git("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", WORKFLOWS)
    run(["rm", "-rf", "--", str(WORK / WORKFLOWS)])
    if git("ls-tree", start, "--", WORKFLOWS):
        git("checkout", start, "--", WORKFLOWS)
    if run(["git", "-C", str(WORK), "diff", "--cached", "--quiet"], check=False).returncode != 0:
        first, *rest = messages or ["chore: changes without the workflow files"]
        more = "\n".join(f"- {text.splitlines()[0]}" for text in rest)
        git("commit", "--no-verify", "-m", f"{first}\n\nAlso:\n{more}" if more else first)
    return files, patch


def merge(ref: str) -> bool:
    """`git merge ref`; False (merge left in progress) on a conflict."""
    return run(["git", "-C", str(WORK), "merge", "--no-edit", ref], check=False).returncode == 0


def abort_merge() -> None:
    run(["git", "-C", str(WORK), "merge", "--abort"], check=False)


def conflicts() -> list[str]:
    return git("diff", "--name-only", "--diff-filter=U").splitlines()


def merge_problem(base: str) -> str | None:
    """Why a resolved merge is not acceptable: not concluded, markers left, commits of `base` lost."""
    if run(["git", "-C", str(WORK), "rev-parse", "-q", "--verify", "MERGE_HEAD"], check=False).returncode == 0:
        return "Merge not concluded"
    markers = run(["git", "-C", str(WORK), "grep", "-l", "-E", "^(<<<<<<<|>>>>>>>) "], check=False).stdout.strip()
    if markers:
        return f"Conflict markers left in {markers}"
    lost = git("log", "--oneline", f"origin/{base}", "^HEAD")
    if lost:
        return f"Commits of `{base}` missing after the merge:\n{lost}"
    return None


def epic_journeys(develop: str) -> list[str]:
    """Journey files the epic touched (this run's commits included), repo-relative."""
    pattern = P.active().journeys_glob
    if not pattern:
        return []
    changed = git("diff", "--name-only", f"origin/{develop}...HEAD")
    return [name for name in changed.splitlines() if fnmatch.fnmatchcase(name, pattern)]


def diff(before: str) -> str:
    return run(["git", "-C", str(WORK), "diff", before, "HEAD"], check=False).stdout
