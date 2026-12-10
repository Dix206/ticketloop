"""Runtime configuration: the server's (CoreConfig) and, per project, the effective Config.

CoreConfig comes from the environment; systemd loads it from `/opt/ticketloop/config.env`.
A project's Config combines it with the project's registry entry (registry.py) and its
`.ticketloop/project.yaml` (project.py). Every module below the tick works on one project's
Config; only the tick and the slot pool see all projects.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from ticketloop.project import Models, ProjectSpec


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_flag(name: str, default: bool = True) -> bool:
    return _env(name, "1" if default else "0") not in ("0", "false", "no")


@dataclass(frozen=True)
class CoreConfig:
    """Server-wide settings, the same for every project."""

    root: Path
    # Jobs of all projects together; one job holds one slot.
    slots: int
    run_runtime: str
    run_network: str
    # Public resolvers: a run's DNS must not depend on (or reach) anything private.
    run_dns: tuple[str, ...]
    # Model credentials for the containers; never a GitHub token (sandbox.env_file_problems).
    run_env_file: Path
    run_opencode_auth: Path
    # Grafana's address in the tailnet (server/monitoring): the PR provenance block links each job's trace there.
    grafana_url: str
    # Keep one run container per project with work started ahead of its next job.
    prewarm: bool
    # Follow main (the core) and the projects' integration branches: rebuild images, switch.
    auto_deploy: bool
    # How long a model that hit its quota is left alone, for every project.
    rate_limit_pause_sec: int
    # Extra `--build-arg`s for the base image, e.g. "OPENCODE_VERSION=1.2.3".
    image_build_args: tuple[str, ...]
    # Propose each project's picture (FLOWS.md + interactive HTML) via a bot PR (picture.py).
    flows_pr: bool = True
    # Days the raw run data stays on the server (housekeeping.py); 0: never deleted.
    raw_retention_days: int = 14
    # Size of the images in a slot volume above which a job start clears them (sandbox.trim_slot); 0: never.
    slot_images_max_gb: int = 10

    @property
    def registry_dir(self) -> Path:
        return self.root / "projects.d"

    @property
    def state_dir(self) -> Path:
        """Core-only state: the tick lock, rate-limit pauses, the slot pool's waiting times."""
        return self.root / "state"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    def project_dir(self, name: str) -> Path:
        return self.root / "projects" / name


def load_core() -> CoreConfig:
    root = Path(_env("TICKETLOOP_ROOT", "/opt/ticketloop"))
    return CoreConfig(
        root=root,
        slots=_env_int("TICKETLOOP_SLOTS", 1),
        run_runtime=_env("TICKETLOOP_RUN_RUNTIME", "sysbox-runc"),
        run_network=_env("TICKETLOOP_RUN_NETWORK", "ticketloop-runs"),
        run_dns=tuple(_env("TICKETLOOP_RUN_DNS", "1.1.1.1 9.9.9.9").split()),
        run_env_file=Path(_env("TICKETLOOP_RUN_ENV_FILE", str(root / "run.env"))),
        run_opencode_auth=Path(_env("TICKETLOOP_RUN_OPENCODE_AUTH", str(Path.home() / ".local" / "share" / "opencode" / "auth.json"))),
        grafana_url=_env("TICKETLOOP_GRAFANA_URL", ""),
        prewarm=_env_flag("TICKETLOOP_PREWARM"),
        auto_deploy=_env_flag("TICKETLOOP_AUTO_DEPLOY"),
        rate_limit_pause_sec=_env_int("TICKETLOOP_RATE_LIMIT_PAUSE_SEC", 45 * 60),
        image_build_args=tuple(_env("TICKETLOOP_IMAGE_BUILD_ARGS", "").split()),
        flows_pr=_env_flag("TICKETLOOP_FLOWS_PR"),
        raw_retention_days=_env_int("TICKETLOOP_RAW_RETENTION_DAYS", 14),
        slot_images_max_gb=_env_int("TICKETLOOP_SLOT_IMAGES_MAX_GB", 10),
    )


DEFAULT_SPEC = ProjectSpec(apps=(), models=Models(implementer="", reviewer="", resolver="", fixer=""))


@dataclass(frozen=True)
class Config:
    """One project's effective configuration."""

    repo: str
    # The supervisor's trusted clone: fetched and pushed only by the supervisor, mounted
    # read-only into run containers as /mirror.
    repo_dir: Path
    # Per job: context.json, every primitive's input and output, agent/gate output and evidence copied out of the container.
    runs_dir: Path
    logs_dir: Path
    develop: str
    # Branches a ticket may name as its base (`- base: main`); empty: only the integration branch.
    hotfix_bases: tuple[str, ...]
    # The hard gate's fix loop (runner/gate.py): fixer rounds and wall clock.
    gate_rounds: int
    gate_timeout_sec: int
    # Run containers are slower than CI: every test timeout is multiplied by this.
    test_timeout_factor: int
    infra_retries: int
    resolver_attempts: int
    restarts: int
    # The local fixer rounds one CI fix may spend before it pushes.
    pr_fix_local_rounds: int
    agent_timeout_sec: int
    # How long a ticket whose run hit a model rate limit waits before it is pulled again.
    rate_limit_pause_sec: int
    # This project's state: slot lock, bundles on their way out of a container, deploy markers.
    state_dir: Path
    run_image: str
    # Extra `--build-arg`s for the project image.
    image_build_args: tuple[str, ...]
    run_runtime: str
    run_network: str
    run_memory: str
    run_cpus: str
    run_pids: int
    run_dns: tuple[str, ...]
    run_env_file: Path
    run_opencode_auth: Path
    git_name: str
    git_email: str
    grafana_url: str
    prewarm: bool = True
    auto_deploy: bool = True
    slot_images_max_gb: int = 10
    # Private repo the live verification's screenshots go to, shown inline on the PR (ADR-0008);
    # empty: they stay on the server only.
    evidence_repo: str = ""
    # The project's name: in unit, container and label names.
    project: str = "default"
    # The project's bot token, handed to every `gh` and `git push` of this project.
    token: str = ""
    # The project's Sentry auth token (registry `sentry_token_file`); empty: no Sentry intake (sentry.py).
    sentry_token: str = ""
    spec: ProjectSpec = field(default=DEFAULT_SPEC)
    # The core's state directory (model pauses for every project, pool.py); None: no pauses kept.
    core_state_dir: Path | None = None
    # Keep the flow picture files current via a bot PR; off where the configuration is local.
    flows_pr: bool = False
    # Rounds of fixing a PR's open review comments, and fix attempts for one red check (project.Limits).
    comment_rounds: int = 4
    check_fix_attempts: int = 2
    # PRs these bot authors open into the integration branch are adopted (project.AdoptSpec).
    adopt_authors: frozenset[str] = frozenset()
    # Labels that put a ticket and its PR before all other work in the tick (project.ProjectSpec).
    priority_labels: frozenset[str] = frozenset()
    # Label set on an adopted PR the loop has not pushed to yet, instead of resolving or updating the branch.
    adopt_rebase_label: str = "rebase"
    # Days after which an adopted PR is closed with a comment; the bot recreates it. 0: never.
    adopt_max_age_days: int = 7
    # False: an adopted PR skips the live review and goes to `ready-for-merge` without it.
    adopt_live_review: bool = True
    # Labels of a ticket whose PR skips the live review (project.LiveSpec).
    live_skip_labels: frozenset[str] = frozenset()


def for_project(
    core: CoreConfig,
    *,
    name: str,
    repo: str,
    token: str,
    git_name: str,
    git_email: str,
    evidence_repo: str,
    run_env_file: Path | None,
    spec: ProjectSpec,
    local_config: bool = False,
    sentry_token: str = "",
) -> Config:
    """A project's Config from the server's settings, its registry entry and its project.yaml."""
    home = core.project_dir(name)
    return Config(
        repo=repo,
        repo_dir=home / "repo",
        runs_dir=home / "runs",
        logs_dir=home / "logs",
        develop=spec.integration,
        hotfix_bases=spec.hotfix_bases,
        gate_rounds=spec.gate.rounds,
        gate_timeout_sec=spec.gate.timeout_sec,
        test_timeout_factor=spec.gate.test_timeout_factor,
        infra_retries=spec.limits.infra_retries,
        resolver_attempts=spec.limits.resolver_attempts,
        restarts=spec.limits.restarts,
        pr_fix_local_rounds=spec.limits.pr_fix_local_rounds,
        agent_timeout_sec=spec.limits.agent_timeout_sec,
        rate_limit_pause_sec=core.rate_limit_pause_sec,
        state_dir=home / "state",
        run_image=f"ticketloop-{name}:latest",
        image_build_args=spec.image.build_args,
        run_runtime=core.run_runtime,
        run_network=core.run_network,
        run_memory=spec.run.memory,
        run_cpus=spec.run.cpus,
        run_pids=spec.run.pids,
        run_dns=core.run_dns,
        run_env_file=run_env_file or core.run_env_file,
        run_opencode_auth=core.run_opencode_auth,
        git_name=git_name,
        git_email=git_email,
        grafana_url=core.grafana_url,
        prewarm=core.prewarm,
        auto_deploy=core.auto_deploy,
        slot_images_max_gb=core.slot_images_max_gb,
        evidence_repo=evidence_repo,
        project=name,
        token=token,
        sentry_token=sentry_token,
        spec=spec,
        core_state_dir=core.state_dir,
        # A picture drawn from a local configuration must not land in the project.
        flows_pr=core.flows_pr and not local_config,
        comment_rounds=spec.limits.comment_rounds,
        check_fix_attempts=spec.limits.check_fix_attempts,
        adopt_authors=frozenset(spec.adopt.authors),
        adopt_rebase_label=spec.adopt.rebase_label,
        adopt_max_age_days=spec.adopt.max_age_days,
        adopt_live_review=spec.adopt.live_review,
        live_skip_labels=frozenset(spec.live.skip_labels),
        priority_labels=frozenset(spec.priority_labels),
    )
