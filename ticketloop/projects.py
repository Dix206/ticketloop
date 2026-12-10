"""From the registry to each project's effective Config.

A project's `.ticketloop/` is read from its integration branch in the trusted clone
(`origin/<branch>`), as of the clone's last fetch: never from a branch under work, never
from the working tree. A project whose configuration does not load is paused alone.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from ticketloop import project, registry
from ticketloop.config import Config, CoreConfig, for_project
from ticketloop.shell import CommandError, log, run

PROJECT_FILE = ".ticketloop/project.yaml"


@dataclass(frozen=True)
class Problem:
    """A registered project that cannot run this tick, and why."""

    name: str
    reason: str


def _git(repo_dir: Path, *args: str, token: str = "", check: bool = True) -> str:
    env = {"GH_TOKEN": token, "GIT_TERMINAL_PROMPT": "0"} if token else None
    return run(["git", "-C", str(repo_dir), *args], env=env, check=check).stdout


def ensure_clone(entry: registry.Entry, repo_dir: Path, token: str) -> None:
    """The trusted clone, created on first use. Only the supervisor writes it."""
    if (repo_dir / ".git").is_dir() or (repo_dir / "HEAD").is_file():
        return
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    env = {"GH_TOKEN": token, "GIT_TERMINAL_PROMPT": "0"} if token else None
    log(f"{entry.name}: cloning {entry.repo} into {repo_dir}")
    run(["git", "clone", "--quiet", "--no-checkout", f"https://github.com/{entry.repo}.git", str(repo_dir)], env=env)


def read_at(repo_dir: Path, ref: str, path: str) -> str | None:
    """A file's content at `ref` in the clone, None if it is not there."""
    result = run(["git", "-C", str(repo_dir), "show", f"{ref}:{path}"], check=False)
    return result.stdout if result.returncode == 0 else None


def _tree_entry(repo_dir: Path, ref: str, path: str) -> tuple[str, str] | None:
    """(mode, type) of one path at `ref`, None if it is not there."""
    line = run(["git", "-C", str(repo_dir), "ls-tree", ref, "--", path], check=False).stdout.strip()
    if not line or "\t" not in line:
        return None
    mode, kind, _ = line.split("\t", 1)[0].split()
    return mode, kind


def resolve_in_tree(repo_dir: Path, ref: str, path: str, *, hops: int = 8) -> str | None:
    """`path` at `ref` with every symlink on it followed (e.g. `.claude/skills` → `.agents/skills`), None if it
    is not there or leaves the repository. A path without symlinks comes back as it is."""
    parts = PurePosixPath(path).parts
    for index in range(len(parts)):
        prefix = "/".join(parts[: index + 1])
        entry = _tree_entry(repo_dir, ref, prefix)
        if entry is None:
            return None
        if entry[0] == "120000":
            target = read_at(repo_dir, ref, prefix)
            if target is None or hops == 0:
                return None
            joined = posixpath.normpath(posixpath.join(posixpath.dirname(prefix), target.strip(), *parts[index + 1 :]))
            if joined.startswith("../") or joined == ".." or joined.startswith("/"):
                return None
            return resolve_in_tree(repo_dir, ref, joined, hops=hops - 1)
    return path


def resolve_skills(repo_dir: Path, ref: str, spec: project.ProjectSpec, source: str) -> project.ProjectSpec:
    """The spec with every skill path resolved at `ref`; ConfigError naming each skill that is not there.

    The run container copies a skill from `ref` with `git archive`, which does not follow symlinks."""
    resolved, problems = {}, []
    for key, path in spec.skills.items():
        real = resolve_in_tree(repo_dir, ref, path)
        entry = _tree_entry(repo_dir, ref, real) if real else None
        if entry is not None and entry[1] == "tree" and _tree_entry(repo_dir, ref, f"{real}/SKILL.md") is None:
            entry = None
        if real is None or entry is None:
            problems.append(f"skills.{key}: {path} is neither a file nor a directory with a SKILL.md on {ref}")
            continue
        resolved[key] = real
    if problems:
        raise project.ConfigError(source, problems)
    return replace(spec, skills=resolved)


def load(core: CoreConfig, entry: registry.Entry, *, fetch: bool = True) -> Config:
    """The project's Config; ConfigError when its project.yaml is missing or invalid."""
    token = entry.token()
    repo_dir = core.project_dir(entry.name) / "repo"
    ensure_clone(entry, repo_dir, token)
    if fetch:
        _git(repo_dir, "fetch", "origin", "--prune", "--quiet", token=token)
    ref = f"origin/{entry.branch}"
    if entry.config_dir is not None:
        log(f"{entry.name}: configuration from {entry.config_dir}, not from {ref}")
        spec = project.load(entry.config_dir / "project.yaml")
    else:
        text = read_at(repo_dir, ref, PROJECT_FILE)
        if text is None:
            raise project.ConfigError(f"{entry.name}:{ref}:{PROJECT_FILE}", ["missing"])
        spec = project.loads(text, f"{entry.name}:{ref}:{PROJECT_FILE}")
        spec = resolve_skills(repo_dir, ref, spec, f"{entry.name}:{ref}:{PROJECT_FILE}")
    return for_project(
        core,
        name=entry.name,
        repo=entry.repo,
        token=token,
        git_name=entry.git_name,
        git_email=entry.git_email,
        evidence_repo=entry.evidence_repo,
        run_env_file=entry.run_env_file,
        spec=spec,
        local_config=entry.config_dir is not None,
        sentry_token=entry.sentry_token(),
    )


def load_all(core: CoreConfig, *, fetch: bool = True) -> tuple[list[Config], list[Problem]]:
    """Every enabled project that loads, and the problems of those that do not."""
    entries, errors = registry.load(core.registry_dir)
    problems = [Problem(error.source, "; ".join(error.problems)) for error in errors]
    configs: list[Config] = []
    for entry in entries:
        if not entry.enabled:
            continue
        try:
            configs.append(load(core, entry, fetch=fetch))
        except project.ConfigError as error:
            problems.append(Problem(entry.name, "; ".join(error.problems)))
        except (CommandError, OSError) as error:
            problems.append(Problem(entry.name, str(error)[-500:]))
    return configs, problems


def load_one(core: CoreConfig, name: str, *, fetch: bool = True) -> Config:
    """One project by name (a job, `status`, `bootstrap`)."""
    entry = registry.load_entry(core.registry_dir / f"{name}.yaml")
    return load(core, entry, fetch=fetch)
