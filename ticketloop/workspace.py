"""The supervisor's trusted clone, and the only way commits leave a run container.

`config.repo_dir` is fetched, pushed and read only by the supervisor; run containers see it
read-only as /mirror. A job's commits come back as a git bundle (sandbox.export_bundle),
are fetched into the trusted clone and pushed from there. Fetching a bundle executes
nothing from it, and the supervisor never runs git in a directory a container can write.
"""

from __future__ import annotations

import re

from ticketloop import sandbox
from ticketloop.config import Config
from ticketloop.github import GitHub
from ticketloop.model import REVIEW_CONTEXT
from ticketloop.shell import CommandError, run

STAGING_PREFIX = "supervisor-staging/"
_SHA = re.compile(r"[0-9a-f]{40}")


def git(*args: str, config: Config, check: bool = True) -> str:
    """git in the trusted clone; fetch and push authenticate with the project's token (gh's credential helper)."""
    env = {"GH_TOKEN": config.token, "GIT_TERMINAL_PROMPT": "0"} if config.token else None
    return run(["git", "-C", str(config.repo_dir), *args], env=env, check=check).stdout.strip()


def fetch(config: Config) -> None:
    git("fetch", "origin", "--prune", "--quiet", config=config)


def remote_branch_exists(config: Config, branch: str) -> bool:
    return bool(git("ls-remote", "--heads", "origin", branch, config=config))


def rev(config: Config, ref: str) -> str:
    return git("rev-parse", ref, config=config)


def import_head(config: Config, box: sandbox.Box) -> str:
    """Bring the container's /work HEAD into the trusted clone; return its sha."""
    sha = sandbox.head(box)
    # Container output is untrusted and ends up in supervisor commands.
    if not _SHA.fullmatch(sha):
        raise CommandError(["git", "rev-parse", "HEAD"], 1, f"unexpected HEAD {sha[:200]!r}")
    if run(["git", "-C", str(config.repo_dir), "cat-file", "-e", f"{sha}^{{commit}}"], check=False).returncode == 0:
        return sha
    bundle = config.state_dir / "bundles" / f"{box.name}.bundle"
    try:
        sandbox.export_bundle(box, bundle)
        git("fetch", "--quiet", str(bundle), "HEAD", config=config)
    finally:
        bundle.unlink(missing_ok=True)
    git("cat-file", "-e", f"{sha}^{{commit}}", config=config)
    return sha


def push(config: Config, sha: str, branch: str, *, force: bool = False) -> None:
    args = ["push", "origin", f"{sha}:refs/heads/{branch}"]
    if force:
        args.insert(1, "--force-with-lease")
    git(*args, config=config)


def push_protected(config: Config, sha: str, branch: str, github: GitHub, reason: str) -> None:
    """Push a supervisor-owned commit to a branch whose ruleset requires `agent-review`.

    Rulesets check required statuses *before* the ref moves, and a status can only be set
    on a commit GitHub already has. So: stage the commit on a side ref, mark it, then move
    the protected ref. Used for develop syncs, the branch-review commit and epic fixes,
    which have no sub-PR to be judged in.
    """
    staging = STAGING_PREFIX + branch.replace("/", "-")
    git("push", "--force", "origin", f"{sha}:refs/heads/{staging}", config=config)
    try:
        github.set_status(sha, context=REVIEW_CONTEXT, state="success", description=f"Supervisor-Commit: {reason}")
        git("push", "origin", f"{sha}:refs/heads/{branch}", config=config)
    finally:
        github.delete_branch(staging)


def ensure_branch(config: Config, github: GitHub, branch: str, *, from_ref: str) -> None:
    """Create `branch` on origin from `from_ref` if it does not exist yet (protected-safe)."""
    if remote_branch_exists(config, branch):
        return
    sha = rev(config, f"origin/{from_ref}")
    github.set_status(sha, context=REVIEW_CONTEXT, state="success", description=f"Basis von {branch}")
    git("push", "origin", f"{sha}:refs/heads/{branch}", config=config)
    fetch(config)
