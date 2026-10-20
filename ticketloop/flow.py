"""The model of a flow inside a job: named steps, and the step each outcome leads to.

A **flow** describes what one container run of a job does (implement, review, the gate, …).
Each step is a function that does one thing (a runner primitive in the container, an agent, a
decision on the supervisor) and returns an **outcome**; the step's transitions name where each
outcome leads: another step, or an end of the flow (`end("green")`). A step can be a whole flow
of its own (`sub(GATE)`): its end outcomes are the step's outcomes.

State lives in a plain object the steps share, for the duration of the job only. Limits are
checked by the steps (a round counter, a budget), as in the lifecycles; `limit` names what
bounds a loop, for the pictures and the structural tests.

The same declarations drive the executor (`execute`), the pictures (graph.py) and the
structural tests (structure.py). Every step and transition remembers its source line.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ticketloop import observe

END_PREFIX = "end:"

# What a step does, for the picture: a runner primitive in the container, an agent in the
# container, or a decision of the supervisor's own.
BOX, AGENT, HOST = "box", "agent", "host"
# A step that runs a nested flow (`sub`), as the observers see it; its time is its steps'.
FLOW = "flow"


def end(outcome: str) -> str:
    """The flow ends here with `outcome` (what the step that ran the flow, or the job, reads)."""
    return END_PREFIX + outcome


def is_end(target: str) -> bool:
    return target.startswith(END_PREFIX)


class FlowError(RuntimeError):
    """A step returned an outcome its declaration has no transition for: a bug in the flow."""


@dataclass(frozen=True)
class Sub:
    """A step that runs a whole flow; `enter` prepares its state, `leave` reads its end outcome."""

    flow: Flow
    enter: Callable[[Any], None] | None = None
    leave: Callable[[Any, str], None] | None = None


@dataclass(frozen=True)
class Step:
    name: str
    run: Callable[[Any], str] | Sub = field(compare=False)
    # outcome → step name or end(outcome)
    next: tuple[tuple[str, str], ...]
    does: str = BOX
    label: str = ""
    # What bounds the loop through this step: a Config field (a project's picture shows its value) or a fixed text.
    limit: str = ""
    note: str = ""
    line: int = 0

    def target(self, outcome: str) -> str | None:
        return dict(self.next).get(outcome)

    @property
    def sub(self) -> Flow | None:
        return self.run.flow if isinstance(self.run, Sub) else None


@dataclass(frozen=True)
class Flow:
    name: str
    title: str
    start: str
    steps: tuple[Step, ...]
    note: str = ""
    line: int = 0

    def step(self, name: str) -> Step:
        return next(step for step in self.steps if step.name == name)

    def ends(self) -> list[str]:
        """The outcomes this flow can end with, in declaration order."""
        seen: dict[str, None] = {}
        for step in self.steps:
            for _, target in step.next:
                if is_end(target):
                    seen[target.removeprefix(END_PREFIX)] = None
        return list(seen)


def execute(flow: Flow, state: Any, *, path: tuple[str, ...] = (), project: str = "", log_path: Any = None) -> str:
    """Run `flow` on `state` from its start step to an end; return the end outcome.

    Reports every step to the observers (observe.py) with its path, e.g. implement › gate › fix.
    """
    here = (*path, flow.name)
    name = flow.start
    while True:
        step = flow.step(name)
        where = (*here, step.name)
        observe.emit("step.started", project, path=where, log_path=log_path, does=FLOW if isinstance(step.run, Sub) else step.does)
        started = time.monotonic()
        outcome = "error"
        try:
            if isinstance(step.run, Sub):
                if step.run.enter is not None:
                    step.run.enter(state)
                outcome = execute(step.run.flow, state, path=here, project=project, log_path=log_path)
                if step.run.leave is not None:
                    step.run.leave(state, outcome)
            else:
                outcome = step.run(state)
        finally:
            observe.emit("step.ended", project, path=where, outcome=outcome, seconds=time.monotonic() - started, log_path=log_path)
        target = step.target(outcome)
        if target is None:
            raise FlowError(f"{' › '.join(where)}: no transition for outcome {outcome!r}")
        if is_end(target):
            return target.removeprefix(END_PREFIX)
        name = target


# ── declaring ────────────────────────────────────────────────────────────────
# Constructors that remember the line they were called from, like lifecycle.py's.


def _caller_line() -> int:
    return sys._getframe(2).f_lineno


def step(
    name: str,
    run: Callable[[Any], str] | Sub,
    next: dict[str, str],
    *,
    does: str = BOX,
    label: str = "",
    limit: str = "",
    note: str = "",
) -> Step:
    return Step(name=name, run=run, next=tuple(next.items()), does=does, label=label, limit=limit, note=note, line=_caller_line())


def sub(flow: Flow, *, enter: Callable[[Any], None] | None = None, leave: Callable[[Any, str], None] | None = None) -> Sub:
    return Sub(flow=flow, enter=enter, leave=leave)


def flow(name: str, title: str, steps: Iterable[Step], *, start: str = "", note: str = "") -> Flow:
    steps = tuple(steps)
    return Flow(name=name, title=title, start=start or steps[0].name, steps=steps, note=note, line=_caller_line())
