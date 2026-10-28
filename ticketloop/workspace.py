"""The supervisor's trusted clone, and the only way commits leave a run container.

`config.repo_dir` is fetched, pushed and read only by the supervisor; run containers see it
read-only as /mirror. A job's commits come back as a git bundle (sandbox.export_bundle),
are fetched into the trusted clone and pushed from there. Fetching a bundle executes
nothing from it, and the supervisor never runs git in a directory a container can write.

On the way in, every new commit gets provenance trailers (`Ticketloop-Run`, `-Job`, `-Agent`,
`-Core`; ADR-0009): written here on the host, so no agent in the container can leave them out.
Trees, authors, dates and merge parents stay as they were; only the message and so the sha change.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from ticketloop import sandbox
from ticketloop.config import Config
from ticketloop.github import GitHub
from ticketloop.model import REVIEW_CONTEXT
from ticketloop.shell import CommandError, run

STAGING_PREFIX = "supervisor-staging/"
# What GitHub says when a token without the `workflow` scope pushes a commit that creates or changes a workflow file.
_WORKFLOW_SCOPE = "without `workflow` scope"
_WORKFLOW_FILE = re.compile(r"workflow `([^`]+)`")
_SHA = re.compile(r"[0-9a-f]{40}")
# A trailer value comes partly from the run (an agent's model): nothing but these characters.
_TRAILER_VALUE = re.compile(r"[^A-Za-z0-9 ._:/@+\-]")
TRAILER_RUN = "Ticketloop-Run"


class WorkflowScopeRejected(CommandError):
    """GitHub refused a push because it changes workflow files and the token has no `workflow` scope.

    Not an infrastructure failure and not a crash: the loop's token does not have the scope on purpose
    (CI is what judges the agent's work, so the agent must not be able to change it), and a retry
    cannot help. A human has to bring the change in.
    """

    def __init__(self, error: CommandError) -> None:
        super().__init__(error.cmd, error.code, error.output)
        self.files = list(dict.fromkeys(_WORKFLOW_FILE.findall(error.output)))
        ref = next((part for part in error.cmd if ":refs/heads/" in part), "")
        self.sha, _, self.branch = ref.partition(":refs/heads/")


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


def import_head(config: Config, box: sandbox.Box, trailers: Sequence[tuple[str, str]] = ()) -> str:
    """Bring the container's /work HEAD into the trusted clone, with `trailers` on every new commit; return its sha."""
    sha = sandbox.head(box)
    # Container output is untrusted and ends up in supervisor commands.
    if not _SHA.fullmatch(sha):
        raise CommandError(["git", "rev-parse", "HEAD"], 1, f"unexpected HEAD {sha[:200]!r}")
    if run(["git", "-C", str(config.repo_dir), "cat-file", "-e", f"{sha}^{{commit}}"], check=False).returncode != 0:
        bundle = config.state_dir / "bundles" / f"{box.name}.bundle"
        try:
            sandbox.export_bundle(box, bundle)
            git("fetch", "--quiet", str(bundle), "HEAD", config=config)
        finally:
            bundle.unlink(missing_ok=True)
        git("cat-file", "-e", f"{sha}^{{commit}}", config=config)
    return add_trailers(config, sha, trailers) if trailers else sha


def trailer_value(value: str) -> str:
    return _TRAILER_VALUE.sub("", value)[:120].strip() or "?"


def add_trailers(config: Config, head: str, trailers: Sequence[tuple[str, str]]) -> str:
    """Rewrite the commits of `head` that origin does not have, oldest first, each with `trailers`.

    A commit that already names a run (`Ticketloop-Run`) keeps its message; it is rewritten only
    when a parent was. Returns the new head.
    """
    commits = git("rev-list", "--reverse", "--topo-order", head, "--not", "--remotes=origin", config=config).split()
    lines = [f"{key}: {trailer_value(value)}" for key, value in trailers]
    rewritten: dict[str, str] = {}
    for commit in commits:
        fields = git("log", "-1", "--format=%T%x00%P%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI", commit, config=config).split("\x00")
        tree, parents = fields[0], fields[1].split()
        message = run(["git", "-C", str(config.repo_dir), "log", "-1", "--format=%B", commit]).stdout
        new_parents = [rewritten.get(parent, parent) for parent in parents]
        if f"\n{TRAILER_RUN}:" not in f"\n{message}" or new_parents != parents:
            if f"\n{TRAILER_RUN}:" not in f"\n{message}":
                args = [arg for line in lines for arg in ("--trailer", line)]
                message = run(["git", "-C", str(config.repo_dir), "interpret-trailers", *args], input_text=message).stdout
            env = {
                "GIT_AUTHOR_NAME": fields[2],
                "GIT_AUTHOR_EMAIL": fields[3],
                "GIT_AUTHOR_DATE": fields[4],
                "GIT_COMMITTER_NAME": fields[5],
                "GIT_COMMITTER_EMAIL": fields[6],
                "GIT_COMMITTER_DATE": fields[7],
            }
            parent_args = [arg for parent in new_parents for arg in ("-p", parent)]
            rewritten[commit] = run(
                ["git", "-C", str(config.repo_dir), "commit-tree", tree, *parent_args], env=env, input_text=message
            ).stdout.strip()
    return rewritten.get(head, head)


def _push_to_origin(*args: str, config: Config) -> None:
    """`git push ...` in the trusted clone; a push refused for the missing `workflow` scope is told apart."""
    try:
        git("push", *args, config=config)
    except CommandError as error:
        if _WORKFLOW_SCOPE in error.output:
            raise WorkflowScopeRejected(error) from error
        raise


def push(config: Config, sha: str, branch: str, *, force: bool = False) -> None:
    args = ["origin", f"{sha}:refs/heads/{branch}"]
    if force:
        args.insert(0, "--force-with-lease")
    _push_to_origin(*args, config=config)


def push_protected(config: Config, sha: str, branch: str, github: GitHub, reason: str) -> None:
    """Push a supervisor-owned commit to a branch whose ruleset requires `agent-review`.

    Rulesets check required statuses *before* the ref moves, and a status can only be set
    on a commit GitHub already has. So: stage the commit on a side ref, mark it, then move
    the protected ref. Used for develop syncs, the branch-review commit and epic fixes,
    which have no sub-PR to be judged in.
    """
    staging = STAGING_PREFIX + branch.replace("/", "-")
    _push_to_origin("--force", "origin", f"{sha}:refs/heads/{staging}", config=config)
    try:
        github.set_status(sha, context=REVIEW_CONTEXT, state="success", description=f"Supervisor commit: {reason}")
        _push_to_origin("origin", f"{sha}:refs/heads/{branch}", config=config)
    finally:
        github.delete_branch(staging)


def ensure_branch(config: Config, github: GitHub, branch: str, *, from_ref: str) -> None:
    """Create `branch` on origin from `from_ref` if it does not exist yet (protected-safe)."""
    if remote_branch_exists(config, branch):
        return
    sha = rev(config, f"origin/{from_ref}")
    github.set_status(sha, context=REVIEW_CONTEXT, state="success", description=f"Base of {branch}")
    git("push", "origin", f"{sha}:refs/heads/{branch}", config=config)
    fetch(config)


def merge_into_protected(config: Config, github: GitHub, *, branch: str, base: str) -> bool:
    """Merge `base` into the protected `branch` and push it; False on a conflict (nothing pushed).

    Done with git plumbing in the trusted clone: `merge-tree` computes the merged tree without
    a working directory, so nothing from either branch is checked out or executed, and
    `commit-tree` writes the merge commit. The push is `push_protected`'s: a supervisor commit
    on a branch whose ruleset requires `agent-review`. Needs git 2.38 or newer.
    """
    fetch(config)
    tip, other = rev(config, f"origin/{branch}"), rev(config, f"origin/{base}")
    if run(["git", "-C", str(config.repo_dir), "merge-base", "--is-ancestor", other, tip], check=False).returncode == 0:
        return True
    merged = run(["git", "-C", str(config.repo_dir), "merge-tree", "--write-tree", tip, other], check=False)
    if merged.returncode == 1:
        return False
    if merged.returncode != 0:
        raise CommandError(["git", "merge-tree"], merged.returncode, merged.stdout + merged.stderr)
    tree = merged.stdout.splitlines()[0].strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        raise CommandError(["git", "merge-tree"], 1, f"unexpected tree {tree[:200]!r}")
    identity = {
        "GIT_AUTHOR_NAME": config.git_name,
        "GIT_AUTHOR_EMAIL": config.git_email,
        "GIT_COMMITTER_NAME": config.git_name,
        "GIT_COMMITTER_EMAIL": config.git_email,
    }
    commit = run(
        ["git", "-C", str(config.repo_dir), "commit-tree", tree, "-p", tip, "-p", other, "-m", f"Merge {base} into {branch}"],
        env=identity,
    ).stdout.strip()
    push_protected(config, commit, branch, github, f"{base} merged")
    fetch(config)
    return True
