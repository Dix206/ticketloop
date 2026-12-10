"""The projects this server works on: `projects.d/<name>.yaml`, written by the operator.

Server configuration, never part of a repo: which repository, which bot token, which git
identity, where live verification screenshots go. Everything about *what* the loop does in
a project comes from that project's `.ticketloop/project.yaml` (project.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ticketloop.project import _NAME, ConfigError, _Reader


@dataclass(frozen=True)
class Entry:
    name: str
    repo: str
    token_file: Path
    git_name: str
    git_email: str
    # Private repo for live verification screenshots; empty: they stay on the server.
    evidence_repo: str = ""
    # Branch `.ticketloop/project.yaml` is read from (the project's integration branch).
    branch: str = "develop"
    enabled: bool = True
    # Model credentials for this project's run containers; empty: the server-wide run.env.
    run_env_file: Path | None = None
    # Read `.ticketloop/` from this directory instead of the integration branch: for trying a
    # configuration (`tick --dry-run`) before it is merged. Never for a project in production.
    config_dir: Path | None = None
    # The Sentry auth token for this project's `sentry` section (sentry.py); None: no Sentry intake.
    sentry_token_file: Path | None = None

    def token(self) -> str:
        return self.token_file.read_text(encoding="utf-8").strip()

    def sentry_token(self) -> str:
        return self.sentry_token_file.read_text(encoding="utf-8").strip() if self.sentry_token_file else ""


def parse(data: Any, source: str) -> Entry:
    problems: list[str] = []
    reader = _Reader(data, "", problems)
    name = reader.str_("name", required=True)
    if name and not _NAME.match(name):
        problems.append("name: lower-case letters, digits and dashes")
    repo = reader.str_("repo", required=True)
    if repo and repo.count("/") != 1:
        problems.append(f"repo: must be owner/name, is {repo!r}")
    token_file = reader.str_("token_file", required=True)
    identity = reader.sub("git_identity")
    git_name = identity.str_("name", required=True)
    git_email = identity.str_("email", required=True)
    identity.done()
    run_env = reader.str_("run_env_file")
    config_dir = reader.str_("config_dir")
    sentry_token_file = reader.str_("sentry_token_file")
    entry = Entry(
        name=name,
        repo=repo,
        token_file=Path(token_file),
        git_name=git_name,
        git_email=git_email,
        evidence_repo=reader.str_("evidence_repo"),
        branch=reader.str_("branch", "develop"),
        enabled=reader.bool_("enabled", True),
        run_env_file=Path(run_env) if run_env else None,
        config_dir=Path(config_dir) if config_dir else None,
        sentry_token_file=Path(sentry_token_file) if sentry_token_file else None,
    )
    reader.done()
    if problems:
        raise ConfigError(source, problems)
    return entry


def load_entry(path: Path) -> Entry:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ConfigError(str(path), [f"not valid YAML: {error}"]) from error
    entry = parse(data, str(path))
    if entry.name != path.stem:
        raise ConfigError(str(path), [f"name: {entry.name!r} must match the file name {path.stem!r}"])
    return entry


def load(directory: Path) -> tuple[list[Entry], list[ConfigError]]:
    """Every registered project, enabled or not, and the files that did not load."""
    entries: list[Entry] = []
    errors: list[ConfigError] = []
    for path in sorted(directory.glob("*.yaml")) if directory.is_dir() else []:
        try:
            entries.append(load_entry(path))
        except ConfigError as error:
            errors.append(error)
    return entries, errors
