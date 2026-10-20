"""From the registry to each project's effective Config.

A project's `.ticketloop/` is read from its integration branch in the trusted clone
(`origin/<branch>`), as of the clone's last fetch: never from a branch under work, never
from the working tree. A project whose configuration does not load is paused alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ticketloop import project, registry
from ticketloop.config import Config, CoreConfig, for_project
from ticketloop.shell import CommandError, log, run

PROJECT_FILE = ".ticketloop/project.yaml"
PROMPTS_DIR = ".ticketloop/prompts"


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


def read_slots(repo_dir: Path, ref: str) -> dict[str, str]:
    slots = {}
    for slot in project.PROMPT_SLOTS:
        text = read_at(repo_dir, ref, f"{PROMPTS_DIR}/{slot}.md")
        slots[slot] = text.strip() if text else ""
    return slots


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
        slots = project.load_slots(entry.config_dir / "prompts")
    else:
        text = read_at(repo_dir, ref, PROJECT_FILE)
        if text is None:
            raise project.ConfigError(f"{entry.name}:{ref}:{PROJECT_FILE}", ["missing"])
        spec = project.loads(text, f"{entry.name}:{ref}:{PROJECT_FILE}")
        slots = read_slots(repo_dir, ref)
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
        prompt_slots=slots,
        local_config=entry.config_dir is not None,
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
