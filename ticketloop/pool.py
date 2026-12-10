"""The server-wide slot pool and model pauses, decided in one process for every project.

Slots are counted, not sized: free = slots − live jobs of every project. In-flight work (a PR
or an epic already under way) goes before new tickets, across projects; between projects
with in-flight work, the one that has been waiting longer goes first and gets all it asks for
before the next. New tickets go round-robin, starting after the project that got the last one.

A model that hit its quota (rate limit) is paused for every project: a job that needs a paused
model is not started, so the provider is not hammered by the next project's ticket.

State that must outlive a tick (waiting times, the round-robin position, pauses) lives in
small files under the core's state directory; losing them only resets fairness and pauses.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ticketloop.config import Config
from ticketloop.model import Action

POOL_FILE = "pool.json"
PAUSES_FILE = "rate-limits.json"


@dataclass(frozen=True)
class Want:
    """What one project's tick would start, slots aside."""

    project: str
    in_flight: tuple[Action, ...] = ()
    new: tuple[Action, ...] = ()


@dataclass
class PoolState:
    # Since when a project has been waiting with in-flight work it could not start.
    waiting_since: dict[str, float] = field(default_factory=dict)
    # The project that got the last new ticket.
    last_new: str = ""


def allocate(wants: Sequence[Want], *, free: int, state: PoolState, now: float) -> tuple[dict[str, list[Action]], PoolState]:
    """Which jobs each project may start now, and the state for the next tick."""
    picked: dict[str, list[Action]] = {want.project: [] for want in wants}
    left = max(0, free)
    waiting = sorted(
        (want for want in wants if want.in_flight),
        key=lambda want: (state.waiting_since.get(want.project, now), want.project),
    )
    unmet: set[str] = set()
    for want in waiting:
        take = list(want.in_flight[:left])
        picked[want.project] += take
        left -= len(take)
        if len(take) < len(want.in_flight):
            unmet.add(want.project)

    # New tickets only once every project's in-flight work has a slot.
    last_new = state.last_new
    if not unmet:
        queues = {want.project: list(want.new) for want in wants if want.new}
        order = sorted(queues)
        if last_new in order:
            start = (order.index(last_new) + 1) % len(order)
            order = order[start:] + order[:start]
        while left > 0 and any(queues.values()):
            for project in order:
                if left == 0:
                    break
                if queues[project]:
                    picked[project].append(queues[project].pop(0))
                    left -= 1
                    last_new = project

    waiting_since = {project: state.waiting_since.get(project, now) for project in sorted(unmet)}
    return picked, PoolState(waiting_since=waiting_since, last_new=last_new)


def read_state(state_dir: Path) -> PoolState:
    data = _read(state_dir / POOL_FILE)
    raw = data.get("waiting_since")
    since: dict[str, Any] = raw if isinstance(raw, dict) else {}
    return PoolState(
        waiting_since={str(k): float(v) for k, v in since.items() if isinstance(v, (int, float))},
        last_new=str(data.get("last_new") or ""),
    )


def write_state(state_dir: Path, state: PoolState) -> None:
    _write(state_dir / POOL_FILE, {"waiting_since": state.waiting_since, "last_new": state.last_new})


# ── model pauses ─────────────────────────────────────────────────────────────


# The roles of the agents a job runs (project.Models): which model it needs, whom a pause holds back.
ROLES: dict[str, tuple[str, ...]] = {
    "implement-issue": ("implementer", "fixer", "branch_reviewer"),
    "implement-subissue": ("implementer", "fixer"),
    "review": ("reviewer",),
    "fix-comments": ("implementer", "fixer"),
    "resolve": ("resolver", "fixer"),
    "pipeline-error-fix": ("implementer", "fixer"),
    "epic-finish": ("branch_reviewer", "fixer"),
    "pr-describe": ("describer",),
    "live-review": ("verifier",),
    "sentry-triage": ("triager",),
}

# A role that serves several tasks, whose task may name its own model: the review job may call either.
TASK_MODELS: dict[str, tuple[str, ...]] = {
    "review": ("reviewer_adopted",),
}


def models_of(kind: str, config: Config) -> frozenset[str]:
    """The models a job of `kind` calls."""
    models = config.spec.models
    roles = (*ROLES.get(kind, ()), *TASK_MODELS.get(kind, ()))
    specs = [spec for role in roles for spec in (models.spec(role), *models.label_specs(role))]
    return frozenset(spec.model for spec in specs if spec.model)


def pauses(state_dir: Path, now: float) -> dict[str, float]:
    """Paused models and until when."""
    data = _read(state_dir / PAUSES_FILE)
    return {model: float(until) for model, until in data.items() if isinstance(until, (int, float)) and until > now}


def paused_models(state_dir: Path, now: float) -> frozenset[str]:
    return frozenset(pauses(state_dir, now))


def pause(state_dir: Path, models: Sequence[str] | frozenset[str], *, seconds: int, now: float | None = None) -> float:
    """Pause `models` for every project; returns until when."""
    moment = time.time() if now is None else now
    until = moment + seconds
    data = {model: value for model, value in _read(state_dir / PAUSES_FILE).items() if isinstance(value, (int, float)) and value > moment}
    for model in models:
        data[model] = max(float(data.get(model, 0)), until)
    _write(state_dir / PAUSES_FILE, data)
    return until


def startable(actions: Sequence[Action], config: Config, paused: frozenset[str]) -> list[Action]:
    """The actions whose job needs no paused model (non-job actions always pass)."""
    return [action for action in actions if not (models_of(action.kind, config) & paused)]


# ── files ────────────────────────────────────────────────────────────────────


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
