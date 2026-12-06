"""Everything that executes repository code runs in a Sysbox run container, never on the host.

One container per job (`ticketloop-<project>-run-<job id>`), started from the project's run
image (runner/Dockerfile plus the project's layer): its own dockerd for the job's Compose
stacks, its own network namespace on the run network (internet yes; private ranges, the
tailnet and the host no, see server/provision.sh), memory/CPU/pids limits from the config.

What the container sees of the host: the supervisor's trusted clone, read-only, at
/mirror. Besides that it gets its own anonymous volume at /vol (pnpm store and workspace on one
real filesystem, see entrypoint.sh), removed together with the container. Context goes in and
results come out over `docker exec` stdin/stdout (put_file, collect); the agents' output streams through `docker exec` into the
job log. No GitHub token ever goes in: the container gets the model credentials only (run.env, opencode auth).
Commits leave as a git bundle on `docker exec`'s stdout, into a file the supervisor owns
(workspace.import_head).

Each project's slot keeps one Docker volume as the inner /var/lib/docker, so the images of the
project's test stacks are pulled once per slot, not once per job. Two jobs never share a slot.

Starting a container takes minutes (dockerd, copying the pnpm store onto /vol), so the tick
keeps one per project with work started ahead of its next job (`prewarm`), and the next job of
that project adopts it by renaming it to its
own name. A job that adopted it starts the next one right away, so the step after it (started by
the job's follow-up tick, jobs.follow_up) finds one warm too. A warm container has never run a job: adopting it carries nothing from one job to the
next. It is only adopted while its fingerprint (image, run arguments, run.env) is current.

Which job owns a container is read from its name, not from a label: labels are fixed at
`docker run`, and an adopted container was started before its job existed.
That volume is also why `docker cp` is not used: under Sysbox it fails in both directions
with "mkdirat var/lib/docker: directory not empty".
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import re
import subprocess
import tarfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from ticketloop.config import Config
from ticketloop.shell import CommandError, log, run, run_logged

# Never handed into a run container.
SECRET_VARS = frozenset({"GITHUB_BOT_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"})
PROJECT_LABEL = "ticketloop.project"
JOB_LABEL = "ticketloop.job"
SLOT_LABEL = "ticketloop.slot"
WARM_LABEL = "ticketloop.warm"
WARM_JOB = "warm"
READY_FILE = "/run/ticketloop-ready"
CONTAINER_JOB_DIR = "/job"
OPENCODE_AUTH_IN_CONTAINER = "/root/.local/share/opencode/auth.json"
WORK_IN_CONTAINER = "/vol/work"
# Before the ready file the entrypoint starts dockerd and copies the pnpm store (about 3 min).
READY_TIMEOUT_SEC = 900
# A warm container idles at a low CPU weight, so its store copy yields to a running job; it only
# matters under contention. Adopting it restores Docker's default.
WARM_CPU_SHARES = 256
DEFAULT_CPU_SHARES = 1024


@dataclass(frozen=True)
class Box:
    """A started run container."""

    name: str
    job_id: str
    slot: int
    # Adopted from prewarm, and how long until its dockerd was ready.
    warm: bool = False
    ready_sec: float = 0.0


def name_prefix(config: Config) -> str:
    return f"ticketloop-{config.project}-run-"


def container_name(config: Config, job_id: str, step: str = "") -> str:
    return name_prefix(config) + job_id + (f"-{step}" if step else "")


def warm_name(config: Config) -> str:
    return name_prefix(config) + "warm"


def slot_volume(config: Config, slot: int) -> str:
    return f"{name_prefix(config)}docker-{slot}"


def env_file_problems(path: Path) -> list[str]:
    """run.env must never carry a GitHub credential into a container."""
    if not path.is_file():
        return []
    names = {
        line.split("=", 1)[0].strip().removeprefix("export ").strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    leaked = sorted(SECRET_VARS & names)
    return [f"{path} sets {', '.join(leaked)}; GitHub credentials never go into a run container"] if leaked else []


def env_files_with_credentials(config: Config) -> list[str]:
    """The trusted clone's env files every run copies into its workspace (runner/work.copy_env_files)
    must hold test values only: every agent can read them, and a run has internet access. A value
    shaped like a real credential (a provider key, a GitHub token, a private key) is a problem."""
    from ticketloop.transcripts import PATTERNS

    problems = []
    for app in config.spec.apps:
        for path in sorted((config.repo_dir / app.dir).glob(".env*")):
            if not path.is_file() or path.name == ".env.example":
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if "=" in line and not line.lstrip().startswith("#") and any(p.search(line.split("=", 1)[1]) for p in PATTERNS):
                    name = line.split("=", 1)[0].strip()
                    problems.append(
                        f"{path.relative_to(config.repo_dir)}:{number} ({name}) looks like a real credential; "
                        "env files in the trusted clone are readable by every agent: test values only"
                    )
    return problems


def run_args(config: Config, *, name: str, job_id: str, slot: int) -> list[str]:
    """`docker run` for one job. Pure, so the isolation flags are covered by tests."""
    args = [
        "docker",
        "run",
        "--detach",
        "--name",
        name,
        "--hostname",
        "ticketloop-run",
        f"--runtime={config.run_runtime}",
        f"--network={config.run_network}",
        f"--memory={config.run_memory}",
        f"--memory-swap={config.run_memory}",
        f"--cpus={config.run_cpus}",
        f"--pids-limit={config.run_pids}",
        "--label",
        f"{PROJECT_LABEL}={config.project}",
        "--label",
        f"{JOB_LABEL}={job_id}",
        "--label",
        f"{SLOT_LABEL}={slot}",
        "--volume",
        f"{config.repo_dir}:/mirror:ro",
        "--volume",
        f"{slot_volume(config, slot)}:/var/lib/docker",
        # Anonymous: created with the container, removed with it (`docker rm -v`).
        "--volume",
        "/vol",
    ]
    for server in config.run_dns:
        args += ["--dns", server]
    if config.run_env_file.is_file():
        args += ["--env-file", str(config.run_env_file)]
    args.append(config.run_image)
    return args


def fingerprint(config: Config, image_id: str) -> str:
    """What a warm container must match to be adopted: image, run arguments and run.env."""
    env = config.run_env_file.read_bytes() if config.run_env_file.is_file() else b""
    args = run_args(config, name=warm_name(config), job_id=WARM_JOB, slot=0)
    digest = hashlib.sha256(json.dumps([image_id, args]).encode() + b"\0" + env)
    return digest.hexdigest()[:16]


def _image_id(config: Config) -> str:
    return run(["docker", "image", "inspect", "--format", "{{.Id}}", config.run_image], check=False).stdout.strip()


def live_containers(config: Config) -> list[str]:
    """Names of every run container of the project that exists (running or not), the warm one included."""
    result = run(
        ["docker", "ps", "--all", "--filter", f"label={PROJECT_LABEL}={config.project}", "--format", "{{.Names}}"],
        check=False,
    )
    return [name for name in result.stdout.split() if name.startswith(name_prefix(config))]


def owner(config: Config, name: str, live_jobs: frozenset[str]) -> str | None:
    """The live job a container name belongs to: `<prefix><job>` or `<prefix><job>-<step>`."""
    for job_id in live_jobs:
        own = container_name(config, job_id)
        if name == own or name.startswith(own + "-"):
            return job_id
    return None


def _used_slots(config: Config) -> set[int]:
    result = run(
        [
            "docker",
            "ps",
            "--all",
            "--filter",
            f"label={PROJECT_LABEL}={config.project}",
            "--filter",
            f"label={SLOT_LABEL}",
            "--format",
            '{{.Label "' + SLOT_LABEL + '"}}',
        ],
        check=False,
    )
    return {int(value) for value in result.stdout.split() if value.isdigit()}


def remove(name: str) -> None:
    # --volumes: the anonymous /vol goes with the container; the named slot volume stays.
    run(["docker", "rm", "--force", "--volumes", name], check=False)


def remove_orphans(config: Config, live_jobs: frozenset[str]) -> None:
    """A container whose job process is gone (crash, reboot) holds a slot for nothing."""
    for name in live_containers(config):
        if name != warm_name(config) and owner(config, name, live_jobs) is None:
            log(f"removing orphaned run container {name}")
            remove(name)


def _warm_state(config: Config) -> tuple[bool, str] | None:
    """(running, fingerprint label) of the warm container, None if there is none."""
    result = run(
        ["docker", "inspect", "--format", '{{.State.Running}}\t{{index .Config.Labels "' + WARM_LABEL + '"}}', warm_name(config)],
        check=False,
    )
    if result.returncode != 0:
        return None
    running, _, label = result.stdout.strip().partition("\t")
    return running == "true", label


def _next_slot(config: Config) -> int:
    used = _used_slots(config)
    return next(n for n in range(1, len(used) + 2) if n not in used)


@contextmanager
def _slots_lock(config: Config) -> Iterator[None]:
    # Two jobs launched in the same tick, or a job and the tick's prewarm, must not pick the
    # same slot volume or adopt the same warm container.
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with (config.state_dir / "slots.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def prewarm(config: Config) -> None:
    """Keep one run container of the project started ahead of its next job; replace it when it went stale."""
    if not config.prewarm:
        return
    with _slots_lock(config):
        image_id = _image_id(config)
        if not image_id:
            return
        current = fingerprint(config, image_id)
        state = _warm_state(config)
        if state is not None:
            running, label = state
            if running and label == current:
                return
            log(f"{config.project}: replacing {'stale' if running else 'stopped'} warm run container")
            remove(warm_name(config))
        slot = _next_slot(config)
        args = run_args(config, name=warm_name(config), job_id=WARM_JOB, slot=slot)
        args[-1:-1] = ["--label", f"{WARM_LABEL}={current}", f"--cpu-shares={WARM_CPU_SHARES}"]
        result = run(args, check=False)
        if result.returncode != 0:
            log(f"{config.project}: prewarm failed: {(result.stderr or result.stdout).strip()[-300:]}")
            remove(warm_name(config))
            return
        log(f"{config.project}: prewarming run container on slot {slot}")


def discard_warm(config: Config) -> None:
    """No work queued for the project: its warm container would only hold memory."""
    with _slots_lock(config):
        if _warm_state(config) is not None:
            log(f"{config.project}: removing the warm run container (nothing queued)")
            remove(warm_name(config))


def _refill(config: Config) -> None:
    """Prewarm the next container now, not at the next tick. Never fails the job that adopted."""
    try:
        prewarm(config)
    except CommandError as error:
        log(f"prewarm after adoption skipped: {error}")


def _adopt(config: Config, name: str) -> int | None:
    """Rename a current, running warm container to `name`; its slot, or None to start fresh."""
    if not config.prewarm:
        return None
    state = _warm_state(config)
    if state is None:
        return None
    running, label = state
    image_id = _image_id(config)
    if not running or not image_id or label != fingerprint(config, image_id):
        remove(warm_name(config))
        return None
    slot = run(["docker", "inspect", "--format", '{{index .Config.Labels "' + SLOT_LABEL + '"}}', warm_name(config)], check=False)
    if not slot.stdout.strip().isdigit() or run(["docker", "rename", warm_name(config), name], check=False).returncode != 0:
        return None
    if run(["docker", "update", f"--cpu-shares={DEFAULT_CPU_SHARES}", name], check=False).returncode != 0:
        log(f"{name}: could not restore the CPU weight; the job runs at the warm weight")
    log(f"adopted the warm run container as {name}")
    return int(slot.stdout.strip())


@contextmanager
def container(config: Config, job_id: str, step: str = "") -> Iterator[Box]:
    """Start a run container for `job_id` (the systemd job that owns it), wait for its dockerd,
    remove it afterwards whatever happened. `step` names a second container of the same job."""
    name = container_name(config, job_id, step)
    started = time.monotonic()
    remove(name)
    with _slots_lock(config):
        slot = _adopt(config, name)
        warm = slot is not None
        if slot is None:
            slot = _next_slot(config)
            run(run_args(config, name=name, job_id=job_id, slot=slot))
    if warm:
        _refill(config)
    box = Box(name=name, job_id=job_id, slot=slot, warm=warm)
    try:
        _wait_ready(box)
        box = replace(box, ready_sec=time.monotonic() - started)
        exec_(box, ["mkdir", "-p", CONTAINER_JOB_DIR, str(Path(OPENCODE_AUTH_IN_CONTAINER).parent)])
        if config.run_opencode_auth.is_file():
            put_file(box, config.run_opencode_auth, OPENCODE_AUTH_IN_CONTAINER)
        trim_slot(config, box)
        yield box
    finally:
        remove(name)


_SIZE = re.compile(r"^([\d.]+)\s*([kKMGT]?B)$")
_UNIT = {"B": 1, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12}


def images_bytes(df: str) -> int | None:
    """The size of the images in the output of `docker system df --format '{{.Type}}\\t{{.Size}}'`."""
    for line in df.splitlines():
        kind, _, size = line.partition("\t")
        match = _SIZE.match(size.strip())
        if kind.strip() == "Images" and match:
            return int(float(match.group(1)) * _UNIT[match.group(2).upper()])
    return None


def trim_slot(config: Config, box: Box) -> None:
    """Keep the slot volume (the inner /var/lib/docker, kept between jobs) from growing for good.

    Nothing of this job runs yet, so every stopped container in it is a leftover of an earlier job
    and every image not used by a container is a cache. Stopped containers and untagged images
    always go. Above `slot_images_max_gb` the tagged images go too (the next job pulls what it
    needs again) and the build cache. Volumes of earlier test stacks are not touched; their size
    is in the job log. Never fails the job.
    """
    try:
        exec_(box, ["docker", "container", "prune", "--force"], check=False)
        exec_(box, ["docker", "image", "prune", "--force"], check=False)
        df = exec_(box, ["docker", "system", "df", "--format", "{{.Type}}\t{{.Size}}"], check=False).stdout
        size = images_bytes(df)
        usage = ", ".join(" ".join(line.split("\t")) for line in df.splitlines())
        log(f"{box.name}: slot {box.slot} holds {usage or 'unknown'}")
        if config.slot_images_max_gb > 0 and size is not None and size > config.slot_images_max_gb * 10**9:
            log(f"{box.name}: slot {box.slot} images are above {config.slot_images_max_gb} GB, clearing them")
            exec_(box, ["docker", "image", "prune", "--all", "--force"], check=False)
            exec_(box, ["docker", "builder", "prune", "--all", "--force"], check=False)
    except (CommandError, OSError) as error:
        log(f"{box.name}: trimming slot {box.slot} skipped: {error}")


def _wait_ready(box: Box, timeout_sec: int = READY_TIMEOUT_SEC) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if exec_(box, ["test", "-f", READY_FILE], check=False).returncode == 0:
            return
        state = run(["docker", "inspect", "--format", "{{.State.Running}}", box.name], check=False).stdout.strip()
        if state != "true":
            logs = run(["docker", "logs", "--tail", "50", box.name], check=False)
            raise CommandError(["docker", "run", box.name], 1, f"run container stopped: {logs.stdout}{logs.stderr}")
        time.sleep(2)
    raise CommandError(["docker", "run", box.name], 1, f"not ready after {timeout_sec}s (inner dockerd, pnpm store)")


def exec_(box: Box, cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["docker", "exec", box.name, *cmd], check=check)


def put_file(box: Box, source: Path, target: str) -> None:
    """Write `source` to `target` in the container via stdin; the target directory must exist."""
    cmd = ["docker", "exec", "-i", box.name, "sh", "-c", 'cat > "$1"', "sh", target]
    with source.open("rb") as handle:
        result = subprocess.run(cmd, stdin=handle, capture_output=True)
    if result.returncode != 0:
        raise CommandError(cmd, result.returncode, (result.stdout + result.stderr).decode("utf-8", errors="replace"))


def put_dir(box: Box, source: Path, target: str) -> None:
    """Copy the directory `source` to `target` in the container (a tar stream over `docker exec` stdin)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.add(source, arcname=".")
    exec_(box, ["mkdir", "-p", target])
    cmd = ["docker", "exec", "-i", box.name, "tar", "-C", target, "-xf", "-"]
    result = subprocess.run(cmd, input=buffer.getvalue(), capture_output=True)
    if result.returncode != 0:
        raise CommandError(cmd, result.returncode, (result.stdout + result.stderr).decode("utf-8", errors="replace"))


def run_primitive(box: Box, primitive: str, *, input_path: str, output_path: str, log_path: Path, timeout: int) -> int:
    """`python3 -m runner <primitive>` in the container, output streamed into `log_path`."""
    cmd = [
        "docker", "exec", "--workdir", "/", box.name,
        "timeout", "--kill-after=60", str(timeout),
        "python3", "-m", "runner", primitive, "--input", input_path, "--output", output_path,
    ]  # fmt: skip
    return run_logged(cmd, cwd=Path("/"), log_path=log_path, timeout=timeout + 120)


def read_file(box: Box, path: str) -> str | None:
    """A file's text from the container, None if it is not there."""
    result = exec_(box, ["cat", path], check=False)
    return result.stdout if result.returncode == 0 else None


def collect(box: Box, job_dir: Path) -> None:
    """Copy /job (the primitives' input and output, agent and gate output, evidence) out of the container."""
    job_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["docker", "exec", box.name, "tar", "-C", CONTAINER_JOB_DIR, "-cf", "-", "."]
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        try:
            # The archive comes from an untrusted container: the "data" filter refuses absolute
            # paths, `..`, links leaving job_dir, device files and setuid bits.
            with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
                for member in archive:
                    try:
                        archive.extract(member, job_dir, filter="data")
                    except tarfile.FilterError as error:
                        log(f"collect from {box.name}: skipped {member.name}: {error}")
        except (tarfile.TarError, OSError) as error:
            log(f"collect from {box.name} incomplete: {error}")
        proc.stdout.read()
        stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    if proc.returncode != 0:
        log(f"collect from {box.name} exited {proc.returncode}: {stderr.strip()[-500:]}")


def head(box: Box) -> str:
    return exec_(box, ["git", "-C", WORK_IN_CONTAINER, "rev-parse", "HEAD"]).stdout.strip()


def export_bundle(box: Box, out: Path) -> None:
    """Commits on the workspace's HEAD that origin does not have, as a bundle into `out` (a supervisor-owned file)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["docker", "exec", box.name, "git", "-C", WORK_IN_CONTAINER, "bundle", "create", "-", "HEAD", "--not", "--remotes=origin"]
    with out.open("wb") as handle:
        result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.PIPE)
    if result.returncode != 0:
        raise CommandError(cmd, result.returncode, result.stderr.decode("utf-8", errors="replace"))


def isolation_problems(config: Config) -> list[str]:
    """What is missing for the run containers to be isolated as provision.sh sets them up."""
    problems = env_file_problems(config.run_env_file) + env_files_with_credentials(config)
    info = run(["docker", "info", "--format", "{{json .Runtimes}}"], check=False)
    if info.returncode != 0:
        return [*problems, f"docker is not reachable: {(info.stderr or info.stdout).strip()[-300:]}"]
    if config.run_runtime not in (json.loads(info.stdout or "{}") or {}):
        problems.append(f"runtime {config.run_runtime} is not registered with Docker (Sysbox not installed?)")
    network = run(["docker", "network", "inspect", config.run_network], check=False)
    if network.returncode != 0:
        problems.append(f"network {config.run_network} is missing (server/provision.sh creates it)")
    else:
        options = json.loads(network.stdout)[0].get("Options") or {}
        if options.get("com.docker.network.bridge.enable_icc") != "false":
            problems.append(f"network {config.run_network} allows traffic between run containers (enable_icc)")
    if run(["docker", "image", "inspect", config.run_image], check=False).returncode != 0:
        problems.append(f"image {config.run_image} is missing (python3 -m ticketloop build-image)")
    if not config.run_opencode_auth.is_file():
        problems.append(f"opencode auth {config.run_opencode_auth} is missing (opencode auth login)")
    return problems
