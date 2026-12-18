"""The services the project's tests need (`gate.services` in the project config).

They run in the run container's own dockerd, from the compose file on the fixed names and ports the
tests expect. A code-changing job starts them while it prepares, so the agent's own test runs find
them and the agent has no reason to start a database of its own. The gate's preflight starts them
again (a no-op when they run) and first removes any container that holds one of their names or
ports without belonging to them: something an agent started by hand, which would otherwise fail
`compose up` and cost the run as `infra`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runner import project as P
from runner.shell import log, run

PROJECT_LABEL = "com.docker.compose.project"


def up_command(workspace: Path) -> list[str] | None:
    """`docker compose up` for the project's services; None when the project has none."""
    project = P.active()
    if not project.services_compose:
        return None
    return ["docker", "compose", "-f", str(workspace / project.services_compose), "up", "-d", "--wait", *project.services_up]


def up(workspace: Path) -> None:
    """Start the services; a failure raises (CommandError: infra)."""
    cmd = up_command(workspace)
    if cmd is not None:
        log("starting the test services")
        run(cmd, timeout=600)


def _config(workspace: Path) -> dict[str, Any]:
    project = P.active()
    result = run(["docker", "compose", "-f", str(workspace / project.services_compose), "config", "--format", "json"], timeout=120)
    raw = json.loads(result.stdout or "{}")
    return raw if isinstance(raw, dict) else {}


def claims(config: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The container names and published host ports the services of the compose config take."""
    names: set[str] = set()
    ports: set[str] = set()
    for service in (config.get("services") or {}).values():
        if not isinstance(service, dict):
            continue
        if service.get("container_name"):
            names.add(str(service["container_name"]))
        for port in service.get("ports") or ():
            if isinstance(port, dict) and port.get("published"):
                ports.add(str(port["published"]))
    return names, ports


def _describe(container: str) -> tuple[str, str, str]:
    """A container's name, image and compose project (empty for one started by hand)."""
    fmt = f'{{{{.Name}}}}\t{{{{.Config.Image}}}}\t{{{{index .Config.Labels "{PROJECT_LABEL}"}}}}'
    fields = run(["docker", "inspect", "--format", fmt, container], timeout=60).stdout.strip().split("\t")
    name, image, project = (fields + ["", "", ""])[:3]
    return name, image, project


def clear_strangers(workspace: Path) -> list[str]:
    """Remove the containers that take a service's name or port but belong to another compose project or none.

    Returns what was removed, as `name (image)`."""
    if not P.active().services_compose:
        return []
    config = _config(workspace)
    own = str(config.get("name") or "")
    names, ports = claims(config)
    filters = [f"name=^/{name}$" for name in sorted(names)] + [f"publish={port}" for port in sorted(ports)]
    found: set[str] = set()
    for flt in filters:
        found.update(run(["docker", "ps", "-aq", "--filter", flt], timeout=60).stdout.split())
    removed = []
    for container in sorted(found):
        name, image, project = _describe(container)
        if own and project == own:
            continue
        run(["docker", "rm", "-f", container], timeout=120)
        removed.append(f"{name.lstrip('/')} ({image})")
    if removed:
        log(f"removed containers in the way of the test services: {', '.join(removed)}")
    return removed
