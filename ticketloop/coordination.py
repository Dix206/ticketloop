"""The server-wide slot pool every agent-loop supervisor on this host shares (format v1).

This file is identical in every project whose supervisor runs here (veridu, rundruf). The
contract between them is the files below, not shared code: each project deploys from its own
`develop`, so a change has to land in all of them, and readers keep accepting v1 until every
project writes the new format.

    /opt/agent-loop/            (AGENT_LOOP_DIR)
      shared.env                AGENT_GLOBAL_SLOTS=1, AGENT_PROJECTS=veridu,rundruf
      tick.lock                 held by every tick of every project while it decides and launches
      demand/<project>          {"v": 1, "written": …, "in_flight": n, "since": …}

Slots are counted, not sized: free = AGENT_GLOBAL_SLOTS − live job units of every project
(`<project>-job-*`). In-flight work (a PR or an epic already under way) goes before new tickets
across projects; between two projects with in-flight work the one waiting longer wins. New
tickets go to whoever ticks first. Without shared.env a project has one slot to itself.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

FORMAT = 1
DEFAULT_DIR = Path("/opt/agent-loop")
# A demand file this old belongs to a supervisor that stopped ticking (paused timer, gone).
STALE_SEC = 15 * 60
# Ticks of all projects take turns; one holds the lock for seconds, rarely a minute.
LOCK_WAIT_SEC = 180


@dataclass(frozen=True)
class Demand:
    """In-flight jobs a project could not start, and since when it has been waiting."""

    project: str
    count: int
    since: float


@dataclass(frozen=True)
class Pool:
    """The pool as one project's tick sees it."""

    project: str = ""
    slots: int = 1
    # Live job units of every other project.
    other_live: int = 0
    # Fresh, non-empty demand of every other project.
    rivals: tuple[Demand, ...] = ()
    # Since when this project has been waiting with in-flight work (its own last demand), if it has.
    own_since: float | None = None


def directory() -> Path:
    return Path(os.environ.get("AGENT_LOOP_DIR", "").strip() or DEFAULT_DIR)


def unit_prefix(project: str) -> str:
    return f"{project}-job-"


def read_settings(base: Path, project: str) -> tuple[int, tuple[str, ...]]:
    """(global slots, projects) from shared.env; one slot and only `project` without it."""
    values: dict[str, str] = {}
    try:
        lines = (base / "shared.env").read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            values[key.strip()] = value.strip().strip("\"'")
    try:
        slots = max(0, int(values.get("AGENT_GLOBAL_SLOTS", "1")))
    except ValueError:
        slots = 1
    projects = [p.strip() for p in values.get("AGENT_PROJECTS", "").split(",") if p.strip()]
    if project not in projects:
        projects.append(project)
    return slots, tuple(projects)


def _read_demand(path: Path) -> Demand | None:
    try:
        data = json.loads(path.read_text())
        return Demand(project=path.name, count=int(data["in_flight"]), since=float(data["since"] or 0))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _fresh(path: Path, now: float) -> bool:
    try:
        data = json.loads(path.read_text())
        return now - float(data["written"]) <= STALE_SEC
    except (OSError, ValueError, KeyError, TypeError):
        return False


def read_pool(
    base: Path, project: str, *, now: float, live_units: Callable[[str], Iterable[str]]
) -> Pool:
    """Everything the tick needs from the other projects. `live_units(prefix)`: live job ids."""
    slots, projects = read_settings(base, project)
    others = [p for p in projects if p != project]
    other_live = sum(len(set(live_units(unit_prefix(p)))) for p in others)
    rivals = []
    for name in others:
        path = base / "demand" / name
        demand = _read_demand(path) if _fresh(path, now) else None
        if demand is not None and demand.count > 0:
            rivals.append(demand)
    own_path = base / "demand" / project
    own = _read_demand(own_path) if _fresh(own_path, now) else None
    return Pool(
        project=project,
        slots=slots,
        other_live=other_live,
        rivals=tuple(rivals),
        own_since=own.since if own is not None and own.count > 0 else None,
    )


def allocate(pool: Pool, *, own_live: int, in_flight: int, new: int, now: float) -> tuple[int, int]:
    """How many in-flight and how many new jobs this project may start now.

    In-flight work yields only to other projects' in-flight work that waits longer; new tickets
    yield to every other project's in-flight work.
    """
    free = max(0, pool.slots - own_live - pool.other_live)
    since = pool.own_since if pool.own_since is not None else now
    ahead = sum(d.count for d in pool.rivals if (d.since, d.project) < (since, pool.project))
    take_in_flight = min(in_flight, max(0, free - ahead))
    waiting = sum(d.count for d in pool.rivals)
    take_new = min(new, max(0, free - take_in_flight - waiting))
    return take_in_flight, take_new


def write_demand(base: Path, project: str, *, unmet: int, now: float, previous: Pool) -> None:
    """Record the in-flight jobs this tick could not start; keeps the waiting time running."""
    since = (previous.own_since if previous.own_since is not None else now) if unmet > 0 else None
    path = base / "demand" / project
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{project}.tmp")
    tmp.write_text(json.dumps({"v": FORMAT, "written": now, "in_flight": unmet, "since": since}))
    tmp.replace(path)


@contextmanager
def lock(base: Path, *, timeout_sec: float = LOCK_WAIT_SEC, poll_sec: float = 1.0) -> Iterator[bool | None]:
    """The pool's tick lock: True once held, False after `timeout_sec`.

    Yields None (no pool) when the directory cannot be used: the project then runs on its own,
    as it did before the pool existed.
    """
    try:
        base.mkdir(parents=True, exist_ok=True)
        handle = (base / "tick.lock").open("w")
    except OSError:
        yield None
        return
    with handle:
        deadline = time.monotonic() + timeout_sec
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(poll_sec)
        yield True
