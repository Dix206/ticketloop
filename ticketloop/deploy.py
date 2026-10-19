"""The agent server follows develop by itself: no nightly image build, no CI access to the server.

Every tick calls `step`. When develop carries changes to what the server runs (DEPLOY_PATHS)
that the supervisor checkout or the run image lack, a unit of its own (`veridu-deploy`) builds
the image from that commit under a staged tag; ticks and jobs go on meanwhile. Once the staged
image stands, the tick launches no new job, and when none is live it switches both at once:
the checkout to the image's commit, the staged tag to the run image. Supervisor and run image
thus always come from the same commit (ADR-0043). Deploying develop is safe because only a
human merges into it (ADR-0044); the checkout stays where it is while it is on a branch or
has local changes.
"""

from __future__ import annotations

import re
import sys
import tempfile
import time
from pathlib import Path

from ticketloop import jobs, workspace
from ticketloop.config import Config
from ticketloop.shell import log, run, run_logged

DOCKERFILE = "tools/agent-runner/Dockerfile"
# What the server runs from a commit: the supervisor itself, and what goes into the run image
# (runner, gate scripts, the pnpm stores of every app's lockfile, the Playwright version).
DEPLOY_PATHS = (
    "tools/supervisor",
    "tools/agent-runner",
    "scripts",
    ":(glob)apps/*/pnpm-lock.yaml",
    "apps/e2e/package.json",
)
UNIT = "veridu-deploy"
IMAGE_LABEL = "veridu.develop"
CHECKOUT_DIR = jobs.TOOLS_DIR
FAILED_FILE = "deploy-failed"
_SHA = re.compile(r"^[0-9a-f]{40}$")


def staged_tag(image: str) -> str:
    """`veridu-run:latest` → `veridu-run:next`; the image the next switch puts in place."""
    name, colon, tag = image.rpartition(":")
    if not colon or "/" in tag:
        name = image
    return f"{name}:next"


def image_commit(image: str) -> str:
    """The develop commit an image was built from, "" if there is no such image or label."""
    result = run(
        ["docker", "image", "inspect", "--format", f'{{{{ index .Config.Labels "{IMAGE_LABEL}" }}}}', image],
        check=False,
    )
    value = result.stdout.strip()
    return value if result.returncode == 0 and _SHA.match(value) else ""


def build_image(config: Config, tag: str, commit: str | None = None) -> int:
    """Build the run image from a clean export of `commit` (default: develop's tip)."""
    workspace.fetch(config)
    sha = workspace.rev(config, f"{commit}^{{commit}}" if commit else f"origin/{config.develop}")
    config.state_dir.mkdir(parents=True, exist_ok=True)
    config.logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = config.logs_dir / f"build-image.{time.strftime('%Y%m%d-%H%M%S')}.log"
    with tempfile.TemporaryDirectory(dir=config.state_dir) as tmp:
        source = Path(tmp) / "src"
        source.mkdir()
        archive = Path(tmp) / "src.tar"
        run(["git", "-C", str(config.repo_dir), "archive", "--format=tar", "-o", str(archive), sha])
        run(["tar", "-xf", str(archive), "-C", str(source)])
        cmd = ["docker", "build", "--file", str(source / DOCKERFILE), "--tag", tag, "--label", f"{IMAGE_LABEL}={sha}"]
        for arg in config.image_build_args:
            cmd += ["--build-arg", arg]
        cmd.append(str(source))
        log(f"building {tag} from {config.develop} {sha[:8]}, log {log_path}")
        code = run_logged(cmd, cwd=source, log_path=log_path, env={"DOCKER_BUILDKIT": "1"})
    if code != 0:
        print(f"image build failed, see {log_path}", file=sys.stderr)
        return code
    # Drop the layers of earlier builds; running containers keep their image alive.
    run(["docker", "image", "prune", "--force", "--filter", "dangling=true"], check=False)
    print(f"{tag} built from {config.develop} {sha[:8]}")
    return 0


def build_staged(config: Config, commit: str) -> int:
    """What the `veridu-deploy` unit runs. A failed build is not retried for the same commit."""
    code = build_image(config, staged_tag(config.run_image), commit)
    marker = config.state_dir / FAILED_FILE
    if code != 0:
        marker.write_text(commit)
    else:
        marker.unlink(missing_ok=True)
    return code


def step(config: Config, live: frozenset[str]) -> bool:
    """One deploy step per tick; True while new jobs must wait for the switch."""
    if not config.auto_deploy or _unit_active():
        return False
    if _git("symbolic-ref", "--quiet", "HEAD", check=False).returncode == 0:
        log(f"auto-deploy off: {CHECKOUT_DIR} is on a branch, not on a pinned commit")
        return False
    if _git("status", "--porcelain", "--untracked-files=no").stdout.strip():
        log(f"auto-deploy paused: {CHECKOUT_DIR} has local changes")
        return False
    _git("fetch", "origin", "--prune", "--quiet")
    target = _git("rev-parse", f"origin/{config.develop}").stdout.strip()
    head = _git("rev-parse", "HEAD").stdout.strip()
    current = image_commit(config.run_image)
    if not _differs(head, target) and not _differs(current, target):
        return False

    staged = staged_tag(config.run_image)
    if current and not _differs(current, target):
        # The run image is current already (a manual build-image): only the checkout follows.
        image, commit = None, current
    elif (ready := image_commit(staged)) and not _differs(ready, target):
        image, commit = staged, ready
    else:
        _start_build(config, target)
        return False

    if live:
        log(f"deploy {commit[:8]}: holding new jobs until {len(live)} live job(s) end")
        return True
    _switch(config, commit, image)
    return True


def _start_build(config: Config, target: str) -> None:
    marker = config.state_dir / FAILED_FILE
    if marker.is_file() and marker.read_text().strip() == target:
        log(f"deploy {target[:8]}: image build failed, waiting for the next develop commit (log under {config.logs_dir})")
        return
    log(f"deploy {target[:8]}: building the run image in {UNIT}")
    run(jobs.systemd_run(UNIT, ["build-image", "--deploy", target], "RuntimeMaxSec=90min", "Nice=10"))


def _switch(config: Config, commit: str, image: str | None) -> None:
    """Checkout first: it is the step that can refuse, and a refused one leaves both untouched."""
    _git("checkout", "--quiet", "--detach", commit)
    if image is not None:
        run(["docker", "tag", image, config.run_image])
        # Untag only: the image itself stays, now as the run image.
        run(["docker", "image", "rm", image], check=False)
    run(["systemctl", "--user", "daemon-reload"], check=False)
    # The new code checks the server; this process still runs the old one.
    result = run(
        [sys.executable, "-m", "ticketloop", "bootstrap"],
        cwd=jobs.TOOLS_DIR,
        env={"PYTHONPATH": str(jobs.TOOLS_DIR)},
        check=False,
    )
    if result.returncode != 0:
        log(f"deployed {commit[:8]}, but bootstrap failed; loop paused:\n{(result.stdout + result.stderr).strip()[-2000:]}")
        run(["systemctl", "--user", "stop", jobs.TIMER_UNIT], check=False)
        return
    log(f"deployed {commit[:8]}: supervisor checkout and {config.run_image}")


def _differs(base: str, target: str) -> bool:
    """Whether DEPLOY_PATHS differ between two commits; an unknown base counts as different."""
    if not base:
        return True
    return _git("diff", "--quiet", base, target, "--", *DEPLOY_PATHS, check=False).returncode != 0


def _unit_active() -> bool:
    return run(["systemctl", "--user", "is-active", "--quiet", f"{UNIT}.service"], check=False).returncode == 0


def _git(*args: str, check: bool = True):
    return run(["git", "-C", str(CHECKOUT_DIR), *args], check=check)
