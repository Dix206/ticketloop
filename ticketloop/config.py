"""Runtime configuration, read from the environment (systemd loads /opt/veridu-agent/deployment/.env)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


@dataclass(frozen=True)
class Config:
    repo: str
    # The supervisor's trusted clone: fetched and pushed only by the supervisor, mounted
    # read-only into run containers as /mirror.
    repo_dir: Path
    # Per job: context.json, result.json, agent/gate output and evidence copied out of the container.
    runs_dir: Path
    logs_dir: Path
    develop: str
    implementer_agent: str
    reviewer_agent: str
    resolver_agent: str
    fixer_model: str
    claude_model: str
    # The hard gate's fix loop (tools/agent-runner/runner/gate.py): fixer rounds and wall clock.
    gate_rounds: int
    gate_timeout_sec: int
    # Run containers are slower than CI: every test timeout is multiplied by this.
    test_timeout_factor: int
    infra_retries: int
    review_rounds: int
    resolver_attempts: int
    restarts: int
    # Red CI on a PR into develop (epic or standalone ticket): fix rounds, and the local
    # fixer rounds each of them may spend before it pushes.
    pr_fix_rounds: int
    pr_fix_local_rounds: int
    agent_timeout_sec: int
    # How long a ticket whose run hit a model rate limit waits before it is pulled again.
    rate_limit_pause_sec: int
    # Owned by the supervisor only: tick lock, slot lock, bundles on their way out of a container.
    state_dir: Path
    # Run containers (supervisor/sandbox.py). Sizing lives here, not in the docs: raise the
    # limits together with AGENT_GLOBAL_SLOTS (/opt/agent-loop/shared.env, the slots every
    # project on this server shares, coordination.py) when the server grows.
    run_image: str
    # Extra `--build-arg`s for the run image, e.g. "OPENCODE_VERSION=1.2.3 CLAUDE_CODE_VERSION=2.0.0".
    image_build_args: tuple[str, ...]
    run_runtime: str
    run_network: str
    run_memory: str
    run_cpus: str
    run_pids: int
    # Public resolvers: a run's DNS must not depend on (or reach) anything private.
    run_dns: tuple[str, ...]
    # Model credentials for the containers; never a GitHub token (sandbox.env_file_problems).
    run_env_file: Path
    run_opencode_auth: Path
    git_name: str
    git_email: str
    # Open a read-only herdr workspace per job that shows its live log (supervisor/mirror.py).
    herdr_mirror: bool
    # Keep one run container started ahead of the next job (sandbox.prewarm).
    prewarm: bool = True
    # Follow develop: build the run image and move the supervisor checkout (supervisor/deploy.py).
    auto_deploy: bool = True
    # Private repo the live verification's screenshots go to, shown inline on the PR (ADR-0046);
    # empty: they stay on the server only.
    evidence_repo: str = ""


def _evidence_repo() -> str:
    repo = _env("SUPERVISOR_EVIDENCE_REPO", "veridu-app/veridu-agent-evidence")
    return "" if repo in ("0", "false", "no") else repo


def load() -> Config:
    root = Path(_env("VERIDU_AGENT_ROOT", "/opt/veridu-agent"))
    return Config(
        repo=_env("GITHUB_REPO", "veridu-app/app"),
        repo_dir=Path(_env("SUPERVISOR_REPO_DIR", str(root / "repo"))),
        runs_dir=Path(_env("SUPERVISOR_RUNS_DIR", str(root / "runs"))),
        logs_dir=Path(_env("SUPERVISOR_LOGS_DIR", str(root / "logs"))),
        develop=_env("SUPERVISOR_DEVELOP_BRANCH", "develop"),
        implementer_agent=_env("SUPERVISOR_IMPLEMENTER_AGENT", "implementer"),
        reviewer_agent=_env("SUPERVISOR_REVIEWER_AGENT", "reviewer"),
        resolver_agent=_env("SUPERVISOR_RESOLVER_AGENT", "resolver"),
        fixer_model=_env("SUPERVISOR_FIXER_MODEL", "opencode-go/deepseek-v4.1-flash"),
        claude_model=_env("SUPERVISOR_CLAUDE_MODEL", "opus"),
        gate_rounds=_env_int("SUPERVISOR_GATE_ROUNDS", 4),
        gate_timeout_sec=_env_int("SUPERVISOR_GATE_TIMEOUT_SEC", 2 * 3600),
        test_timeout_factor=_env_int("SUPERVISOR_TEST_TIMEOUT_FACTOR", 3),
        infra_retries=_env_int("SUPERVISOR_INFRA_RETRIES", 1),
        review_rounds=_env_int("SUPERVISOR_REVIEW_ROUNDS", 2),
        resolver_attempts=_env_int("SUPERVISOR_RESOLVER_ATTEMPTS", 2),
        restarts=_env_int("SUPERVISOR_RESTARTS", 1),
        pr_fix_rounds=_env_int("SUPERVISOR_PR_FIX_ROUNDS", 5),
        pr_fix_local_rounds=_env_int("SUPERVISOR_PR_FIX_LOCAL_ROUNDS", 2),
        agent_timeout_sec=_env_int("SUPERVISOR_AGENT_TIMEOUT_SEC", 3 * 3600),
        rate_limit_pause_sec=_env_int("SUPERVISOR_RATE_LIMIT_PAUSE_SEC", 45 * 60),
        state_dir=Path(_env("SUPERVISOR_STATE_DIR", str(root / "state"))),
        run_image=_env("SUPERVISOR_RUN_IMAGE", "veridu-run:latest"),
        image_build_args=tuple(_env("SUPERVISOR_IMAGE_BUILD_ARGS", "").split()),
        run_runtime=_env("SUPERVISOR_RUN_RUNTIME", "sysbox-runc"),
        run_network=_env("SUPERVISOR_RUN_NETWORK", "veridu-runs"),
        run_memory=_env("SUPERVISOR_RUN_MEMORY", "5g"),
        run_cpus=_env("SUPERVISOR_RUN_CPUS", "3"),
        run_pids=_env_int("SUPERVISOR_RUN_PIDS", 4096),
        run_dns=tuple(_env("SUPERVISOR_RUN_DNS", "1.1.1.1 9.9.9.9").split()),
        run_env_file=Path(_env("SUPERVISOR_RUN_ENV_FILE", str(root / "deployment" / "run.env"))),
        run_opencode_auth=Path(
            _env("SUPERVISOR_RUN_OPENCODE_AUTH", str(Path.home() / ".local" / "share" / "opencode" / "auth.json"))
        ),
        git_name=_env("SUPERVISOR_GIT_NAME", "veridu-agent"),
        git_email=_env("SUPERVISOR_GIT_EMAIL", "veridu-agent@users.noreply.github.com"),
        herdr_mirror=_env("SUPERVISOR_HERDR_MIRROR", "1") not in ("0", "false", "no"),
        prewarm=_env("SUPERVISOR_PREWARM", "1") not in ("0", "false", "no"),
        auto_deploy=_env("SUPERVISOR_AUTO_DEPLOY", "1") not in ("0", "false", "no"),
        evidence_repo=_evidence_repo(),
    )
