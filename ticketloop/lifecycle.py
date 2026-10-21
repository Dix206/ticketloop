"""The model of a lifecycle: named states derived from a snapshot, and what each state leads to.

A **lifecycle** describes one kind of item (ticket, sub-PR, standalone PR, epic, …). Its state
is never stored: each tick derives it from the item's snapshot — the first state whose `when`
holds. A state lists **transitions** in order; the first whose guard holds (and whose strategy,
if any, the project chose) yields the action. A transition that yields nothing means: wait.

The same declarations drive three things: `decide` (evaluate), the pictures (graph.py) and the
structural tests. Every guard carries a label; the label is what the picture shows.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ticketloop.config import Config
from ticketloop.model import Action, Snapshot


@dataclass(frozen=True)
class Env:
    """What a guard may look at besides the item."""

    config: Config
    snapshot: Snapshot


@dataclass(frozen=True)
class Guard:
    label: str
    test: Callable[[Any, Env], bool] = field(compare=False)


ALWAYS = Guard("otherwise", lambda item, env: True)

# A target of `leads_to`: the state's name, or `(outcome, state)` when the picture needs the
# word the run puts on the edge. A target may also be `lifecycle:state`.
Lead = str | tuple[str, str]


def lead_ref(lead: Lead) -> str:
    """The state a lead points at (`state` or `lifecycle:state`)."""
    return lead[1] if isinstance(lead, tuple) else lead


def lead_label(lead: Lead) -> str:
    """The word on the edge, empty when the declaration leaves it out."""
    return lead[0] if isinstance(lead, tuple) else ""


@dataclass(frozen=True)
class Then:
    """What a transition yields: an action of `kind` (a job or a non-job action), or nothing."""

    kind: str = ""
    detail: str | Callable[[Any, Env], str] = field(default="", compare=False)
    extra: Callable[[Any, Env], dict[str, Any]] | None = field(default=None, compare=False)
    # Documentation only: the states this usually leads to, `state` or `lifecycle:state`.
    leads_to: tuple[Lead, ...] = ()


WAIT = Then()

# Strategies a transition can depend on: the strategy key → the project's choice.
STRATEGIES: dict[str, Callable[[Config], str]] = {
    "merge.sub_pr": lambda config: config.spec.sub_pr_merge,
    "contract": lambda config: config.spec.contract,
}


@dataclass(frozen=True)
class Transition:
    guard: Guard
    then: Then
    # What bounds this loop: a Config field (its value shows in a project's picture) or a fixed text.
    limit: str = ""
    # (strategy, value): the transition exists only for projects that chose this value.
    strategy: tuple[str, str] | None = None
    line: int = 0

    def active(self, config: Config) -> bool:
        return self.strategy is None or STRATEGIES[self.strategy[0]](config) == self.strategy[1]


@dataclass(frozen=True)
class State:
    name: str
    when: Guard
    transitions: tuple[Transition, ...]
    note: str = ""
    # What outside the loop puts an item into this state (a human, CI, the base branch moving).
    entered_by: str = ""
    line: int = 0


@dataclass(frozen=True)
class Lifecycle:
    name: str
    title: str
    states: tuple[State, ...]
    target: Callable[[Any], int] = field(compare=False)
    # States an item of this kind starts in (the structural tests check every other one is reached).
    entry: tuple[str, ...] = ()
    # Its jobs are new work: pulled only after every in-flight job has a slot.
    new_work: bool = False
    note: str = ""
    # What outside the loop starts items of this kind (only the overview draws it, at the node).
    entered_by: str = ""

    def state(self, name: str) -> State:
        return next(state for state in self.states if state.name == name)

    def derive(self, item: Any, env: Env) -> State | None:
        return next((state for state in self.states if state.when.test(item, env)), None)

    def evaluate(self, item: Any, env: Env) -> tuple[State | None, Action | None]:
        """The item's state and the action it calls for (None: wait)."""
        state = self.derive(item, env)
        if state is None:
            return None, None
        for transition in state.transitions:
            if not transition.active(env.config) or not transition.guard.test(item, env):
                continue
            then = transition.then
            if not then.kind:
                return state, None
            detail = then.detail(item, env) if callable(then.detail) else then.detail
            extra = then.extra(item, env) if then.extra is not None else {}
            return state, Action(then.kind, self.target(item), detail=detail, extra=extra)
        return state, None


# ── declaring ────────────────────────────────────────────────────────────────
# Small constructors that remember the line they were called from: the pictures link every
# state and transition to its declaration.


def _caller_line() -> int:
    return sys._getframe(2).f_lineno


def state(name: str, when: Guard, *transitions: Transition, note: str = "", entered_by: str = "") -> State:
    return State(name=name, when=when, transitions=tuple(transitions), note=note, entered_by=entered_by, line=_caller_line())


def on(guard: Guard, then: Then, *, limit: str = "", strategy: tuple[str, str] | None = None) -> Transition:
    return Transition(guard=guard, then=then, limit=limit, strategy=strategy, line=_caller_line())


def always(then: Then, *, limit: str = "") -> Transition:
    return Transition(guard=ALWAYS, then=then, limit=limit, line=_caller_line())


def lifecycle(name: str, title: str, states: Iterable[State], *, target: Callable[[Any], int], entry: Iterable[str] = (),
              new_work: bool = False, note: str = "", entered_by: str = "") -> Lifecycle:  # fmt: skip
    return Lifecycle(
        name=name,
        title=title,
        states=tuple(states),
        target=target,
        entry=tuple(entry),
        new_work=new_work,
        note=note,
        entered_by=entered_by,
    )
