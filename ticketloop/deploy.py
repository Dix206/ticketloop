"""The server follows the core's `main` and each project's integration branch by itself.

Two kinds of image:

- the **base image** `ticketloop-runner`, built from the core (runner/Dockerfile), and
- one **project image** `ticketloop-<project>` per project, built from the project's
  `.ticketloop/Dockerfile` (`FROM ${BASE_IMAGE}`) on a clean export of its integration branch.

Every tick calls `step`. When the core's `main` changes what the base image holds (BASE_PATHS)
or what the supervisor runs, or a project's integration branch changes its image inputs, one
unit (`ticketloop-deploy`) builds the stale images under a staged tag (`:next`); ticks and
jobs go on meanwhile. Then:

- a core change holds new jobs of every project; once none is live, the core checkout moves
  to the new commit and every staged image becomes current at once (supervisor and images
  always from the same core commit);
- a change of one project only holds that project's new jobs and switches only its image.

Deploying is safe because only a human merges into `main` and into a project's integration
branch. The core checkout stays where it is while it is on a branch or has local changes.
"""

from __future__ import annotations

import re
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ticketloop import jobs, workspace
from ticketloop.config import Config, CoreConfig
from ticketloop.shell import log, run, run_logged

CORE_BRANCH = "main"
BASE_IMAGE = "ticketloop-runner"
BASE_DOCKERFILE = "runner/Dockerfile"
PROJECT_DOCKERFILE = ".ticketloop/Dockerfile"
# What of the core goes into the base image; a change elsewhere only moves the checkout.
BASE_PATHS = ("runner",)
UNIT = "ticketloop-deploy"
CORE_LABEL = "ticketloop.core"
PROJECT_LABEL = "ticketloop.source"
CHECKOUT_DIR = jobs.TOOLS_DIR
FAILED_FILE = "deploy-failed"
_SHA = re.compile(r"^[0-9a-f]{40}$")


def project_image(name: str, tag: str = "latest") -> str:
    return f"ticketloop-{name}:{tag}"


def label_of(image: str, label: str) -> str:
    """A commit label of an image, "" if there is no such image or label."""
    result = run(["docker", "image", "inspect", "--format", f'{{{{ index .Config.Labels "{label}" }}}}', image], check=False)
    value = result.stdout.strip()
    return value if result.returncode == 0 and _SHA.match(value) else ""


# ── building ─────────────────────────────────────────────────────────────────


def _export(repo_dir: Path, sha: str, target: Path) -> None:
    archive = target.with_suffix(".tar")
    run(["git", "-C", str(repo_dir), "archive", "--format=tar", "-o", str(archive), sha])
    target.mkdir(parents=True)
    run(["tar", "-xf", str(archive), "-C", str(target)])
    archive.unlink()


def build_base(core: CoreConfig, sha: str, tag: str) -> int:
    """The base image from a clean export of the core at `sha`."""
    log_path = core.logs_dir / f"build-base.{time.strftime('%Y%m%d-%H%M%S')}.log"
    core.state_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=core.state_dir) as tmp:
        source = Path(tmp) / "src"
        _export(CHECKOUT_DIR, sha, source)
        cmd = ["docker", "build", "--file", str(source / BASE_DOCKERFILE), "--tag", f"{BASE_IMAGE}:{tag}", "--label", f"{CORE_LABEL}={sha}"]
        for arg in core.image_build_args:
            cmd += ["--build-arg", arg]
        cmd.append(str(source))
        log(f"building {BASE_IMAGE}:{tag} from core {sha[:8]}, log {log_path}")
        return run_logged(cmd, cwd=source, log_path=log_path, env={"DOCKER_BUILDKIT": "1"})


def build_project(config: Config, *, core_sha: str, sha: str, tag: str, base_tag: str) -> int:
    """The project image from a clean export of the project at `sha`, on `ticketloop-runner:<base_tag>`."""
    config.logs_dir.mkdir(parents=True, exist_ok=True)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    log_path = config.logs_dir / f"build-image.{time.strftime('%Y%m%d-%H%M%S')}.log"
    with tempfile.TemporaryDirectory(dir=config.state_dir) as tmp:
        source = Path(tmp) / "src"
        _export(config.repo_dir, sha, source)
        if not (source / PROJECT_DOCKERFILE).is_file():
            log(f"{config.project}: {PROJECT_DOCKERFILE} missing at {sha[:8]}")
            return 1
        cmd = [
            "docker", "build",
            "--file", str(source / PROJECT_DOCKERFILE),
            "--tag", project_image(config.project, tag),
            "--build-arg", f"BASE_IMAGE={BASE_IMAGE}:{base_tag}",
            "--label", f"{CORE_LABEL}={core_sha}",
            "--label", f"{PROJECT_LABEL}={sha}",
        ]  # fmt: skip
        for arg in config.image_build_args:
            cmd += ["--build-arg", arg]
        cmd.append(str(source))
        log(f"{config.project}: building {project_image(config.project, tag)} from {config.develop} {sha[:8]}, log {log_path}")
        return run_logged(cmd, cwd=source, log_path=log_path, env={"DOCKER_BUILDKIT": "1"})


def build_now(core: CoreConfig, configs: Sequence[Config]) -> int:
    """`ticketloop build-image`: base and every project image from the current commits, current tags."""
    core_sha = _git("rev-parse", "HEAD").stdout.strip()
    code = build_base(core, core_sha, "latest")
    for config in configs:
        if code != 0:
            break
        workspace.fetch(config)
        sha = workspace.rev(config, f"origin/{config.develop}")
        code = build_project(config, core_sha=core_sha, sha=sha, tag="latest", base_tag="latest")
    _prune()
    return code


@dataclass(frozen=True)
class Plan:
    """What the deploy unit builds: the core commit, and the project commits to build at."""

    core: str
    base: bool
    projects: Mapping[str, str]

    def args(self) -> list[str]:
        return [
            "build-image",
            "--deploy-core",
            self.core,
            *(["--with-base"] if self.base else []),
            *(f"--deploy-project={name}={sha}" for name, sha in sorted(self.projects.items())),
        ]

    def key(self) -> str:
        return " ".join([self.core, str(self.base), *(f"{n}={s}" for n, s in sorted(self.projects.items()))])


def build_staged(core: CoreConfig, configs: Sequence[Config], plan: Plan) -> int:
    """What the `ticketloop-deploy` unit runs. A failed build is not retried for the same plan."""
    by_name = {config.project: config for config in configs}
    code = build_base(core, plan.core, "next") if plan.base else 0
    for name, sha in sorted(plan.projects.items()):
        if code != 0:
            break
        config = by_name.get(name)
        if config is None:
            log(f"deploy: project {name} is not loaded; skipped")
            continue
        code = build_project(config, core_sha=plan.core, sha=sha, tag="next", base_tag="next" if plan.base else "latest")
    marker = core.state_dir / FAILED_FILE
    if code != 0:
        marker.write_text(plan.key())
    else:
        marker.unlink(missing_ok=True)
    _prune()
    return code


# BuildKit's cache of finished builds. Image prune does not touch it: after a week of auto-deploys it held
# 19 GB, none of it in use, and the full disk put Loki into write protection (it stops above 90 %).
# Two days keep the next rebuild fast; `until` works on every Docker version, the size options do not.
BUILD_CACHE_MAX_AGE = "48h"


def _prune() -> None:
    # Drop the layers of earlier builds; running containers keep their image alive.
    run(["docker", "image", "prune", "--force", "--filter", "dangling=true"], check=False)
    run(["docker", "builder", "prune", "--force", "--filter", f"until={BUILD_CACHE_MAX_AGE}"], check=False)


# ── following ────────────────────────────────────────────────────────────────


def step(core: CoreConfig, configs: Sequence[Config], live: Mapping[str, frozenset[str]]) -> frozenset[str]:
    """One deploy step per tick; the projects whose new jobs must wait for a switch."""
    if not core.auto_deploy or _unit_active():
        return frozenset()
    if _git("symbolic-ref", "--quiet", "HEAD", check=False).returncode == 0:
        log(f"auto-deploy off: {CHECKOUT_DIR} is on a branch, not on a pinned commit")
        return frozenset()
    if _git("status", "--porcelain", "--untracked-files=no").stdout.strip():
        log(f"auto-deploy paused: {CHECKOUT_DIR} has local changes")
        return frozenset()
    _git("fetch", "origin", "--prune", "--quiet")
    core_target = _git("rev-parse", f"origin/{CORE_BRANCH}").stdout.strip()
    head = _git("rev-parse", "HEAD").stdout.strip()
    base_current = label_of(f"{BASE_IMAGE}:latest", CORE_LABEL)
    core_moves = head != core_target
    base_stale = _base_differs(base_current, core_target)

    stale: dict[str, str] = {}
    for config in configs:
        target = workspace.rev(config, f"origin/{config.develop}")
        image = project_image(config.project)
        if base_stale or _project_differs(config, label_of(image, PROJECT_LABEL), target):
            stale[config.project] = target
    if not core_moves and not base_stale and not stale:
        return frozenset()

    plan = Plan(core=core_target, base=base_stale, projects=stale)
    if not _staged_ready(plan):
        _start_build(core, plan)
        # Building takes minutes; jobs go on with the current images meanwhile.
        return frozenset()

    held = frozenset(config.project for config in configs) if (core_moves or base_stale) else frozenset(stale)
    busy = {name for name in held if live.get(name)}
    if busy:
        log(f"deploy {core_target[:8]}: holding new jobs until the live jobs of {', '.join(sorted(busy))} end")
        return held
    _switch(core, plan, core_moves=core_moves)
    return held


def _staged_ready(plan: Plan) -> bool:
    if plan.base and label_of(f"{BASE_IMAGE}:next", CORE_LABEL) != plan.core:
        return False
    return all(label_of(project_image(name, "next"), PROJECT_LABEL) == sha for name, sha in plan.projects.items())


def _start_build(core: CoreConfig, plan: Plan) -> None:
    marker = core.state_dir / FAILED_FILE
    if marker.is_file() and marker.read_text().strip() == plan.key():
        log(f"deploy {plan.core[:8]}: image build failed, waiting for the next commit (logs under {core.logs_dir})")
        return
    log(
        f"deploy {plan.core[:8]}: building {'the base image and ' if plan.base else ''}{', '.join(sorted(plan.projects)) or 'no project image'} in {UNIT}"
    )
    run(jobs.systemd_run(UNIT, plan.args(), "RuntimeMaxSec=3h", "Nice=10"))


def _switch(core: CoreConfig, plan: Plan, *, core_moves: bool) -> None:
    """Checkout first: it is the step that can refuse, and a refused one leaves the images untouched."""
    if core_moves:
        _git("checkout", "--quiet", "--detach", plan.core)
    retag = ([(f"{BASE_IMAGE}:next", f"{BASE_IMAGE}:latest")] if plan.base else []) + [
        (project_image(name, "next"), project_image(name)) for name in sorted(plan.projects)
    ]
    for staged, current in retag:
        run(["docker", "tag", staged, current])
        # Untag only: the image itself stays, now as the current one.
        run(["docker", "image", "rm", staged], check=False)
    if not core_moves:
        log(f"deployed images of {', '.join(sorted(plan.projects))}")
        return
    # The supervisor's own dependencies, as the new commit's lockfile pins them.
    synced = run(["uv", "sync", "--frozen", "--no-dev"], cwd=CHECKOUT_DIR, check=False)
    if synced.returncode != 0:
        log(f"deployed core {plan.core[:8]}, but uv sync failed; loop paused:\n{(synced.stdout + synced.stderr).strip()[-2000:]}")
        run(["systemctl", "--user", "stop", jobs.TIMER_UNIT], check=False)
        return
    run(["systemctl", "--user", "daemon-reload"], check=False)
    # The new code checks the server; this process still runs the old one.
    result = run(
        [sys.executable, "-m", "ticketloop", "bootstrap"], cwd=jobs.TOOLS_DIR, env={"PYTHONPATH": str(jobs.TOOLS_DIR)}, check=False
    )
    if result.returncode != 0:
        log(f"deployed core {plan.core[:8]}, but bootstrap failed; loop paused:\n{(result.stdout + result.stderr).strip()[-2000:]}")
        run(["systemctl", "--user", "stop", jobs.TIMER_UNIT], check=False)
        return
    log(f"deployed core {plan.core[:8]} and {len(retag)} image(s)")


def _base_differs(base: str, target: str) -> bool:
    """Whether BASE_PATHS differ between two core commits; an unknown base counts as different."""
    if not base:
        return True
    return _git("diff", "--quiet", base, target, "--", *BASE_PATHS, check=False).returncode != 0


def _project_differs(config: Config, built: str, target: str) -> bool:
    """Whether the project's image inputs differ between the image's commit and the target."""
    if not built:
        return True
    # Exit 1 is "differs"; anything else (an unknown commit) counts as different too.
    result = run(["git", "-C", str(config.repo_dir), "diff", "--quiet", built, target, "--", *config.spec.image.inputs], check=False)
    return result.returncode != 0


def _unit_active() -> bool:
    return run(["systemctl", "--user", "is-active", "--quiet", f"{UNIT}.service"], check=False).returncode == 0


def core_version() -> str:
    """The core commit this process runs (the checkout's HEAD); empty where it cannot be read."""
    try:
        result = _git("rev-parse", "HEAD", check=False)
    except OSError:
        return ""
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and len(sha) == 40 else ""


def _git(*args: str, check: bool = True):
    return run(["git", "-C", str(CHECKOUT_DIR), *args], check=check)
