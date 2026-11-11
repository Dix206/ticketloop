"""The tick's decision: a pure function from a GitHub snapshot to actions, run by walking the workflows.

The workflows (`ticketloop/workflows/*.md`, read by `workflow.py`) are the program; `rules.py`
says what each node means. No I/O here.

How a workflow runs:

- It starts at its entry node. A **question** goes on along `yes` or `no`.
- A question about **several items** (`rules.each`) asks for the matching items and runs its `yes`
  path once for each, in the order the function gives. Then the walk goes on along `no`.
- An **action** or a **step** (another workflow) ends the path of the item it ran for. Outside an
  item, an action goes on along its `-->` edge.
- An **end** ends the path.

What comes out: actions the tick takes without a slot (always), priority work and jobs on work
already under way (in order) and jobs on new work (implementing a ticket). The slot pool
(`pool.py`) decides which of the jobs start; with one slot the tick ends with the first.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from ticketloop import rules, workflow
from ticketloop.config import Config
from ticketloop.model import CHAINS, JOB_KINDS, Action, Snapshot
from ticketloop.workflow import ACTION, END, NO, QUESTION, SUBFLOW, YES, Workflow, WorkflowError

__all__ = ["binding_problems", "candidates", "decide", "next_step"]


@cache
def flows() -> dict[str, Workflow]:
    return workflow.load_all()


@dataclass
class _Run:
    env: rules.Env
    out: list[Action] = field(default_factory=list)
    # Every question asked, as `workflow:node=yes|no` (for tests and for explaining a decision).
    trace: list[str] = field(default_factory=list)
    # Walking the path of an item the project marks as priority: its jobs go before all other work.
    priority: bool = False


def _walk(run: _Run, name: str, start: str | None, item: Any, trail: list[str]) -> None:
    """One workflow from `start` (its entry when None); `item` is what the walk is about, None for the whole tick."""
    flow = flows()[name]
    node_id: str | None = start or flow.entry
    while node_id is not None:
        node = flow.nodes[node_id]
        if node.kind == END:
            return
        if node.kind == QUESTION:
            trail.append(node_id)
            question = rules.QUESTIONS[(name, node_id)]
            if question.each:
                items = list(question.fn(run.env))
                run.trace.append(f"{name}:{node_id}={len(items)}")
                for each_item in items:
                    outer = run.priority
                    run.priority = outer or rules.is_priority(run.env, each_item)
                    try:
                        _walk(run, name, flow.target(node_id, YES), each_item, list(trail))
                    finally:
                        run.priority = outer
                node_id = flow.target(node_id, NO)
            else:
                answer = question.fn(run.env) if item is None else question.fn(run.env, item)
                run.trace.append(f"{name}:{node_id}={YES if answer else NO}")
                node_id = flow.target(node_id, YES if answer else NO)
        elif node.kind == ACTION:
            action = rules.ACTIONS[(name, node_id)](run.env, item, trail)
            if action is not None:
                run.out.append(dataclasses.replace(action, priority=True) if run.priority else action)
            if item is not None:
                return
            node_id = flow.follow(node_id)
        elif node.kind == SUBFLOW:
            _walk(run, rules.STEPS[(name, node_id)], None, item, list(trail))
            if item is not None:
                return
            node_id = flow.follow(node_id)


def _classify(actions: list[Action]) -> tuple[list[Action], list[Action], list[Action]]:
    """(actions without a slot, jobs that go before new tickets, jobs on new work, smallest ticket first).

    Priority work (a ticket with one of `priority_labels`, or its PR) belongs to the middle list
    whatever its kind, ahead of work under way: it takes the next free slot before everything else.
    """
    plain = [action for action in actions if action.kind not in JOB_KINDS]
    jobs = [action for action in actions if action.kind in JOB_KINDS]
    priority = [action for action in jobs if action.priority]
    in_flight = [action for action in jobs if not action.priority and action.kind not in rules.NEW_WORK]
    new = sorted((action for action in jobs if not action.priority and action.kind in rules.NEW_WORK), key=lambda action: action.target)
    return plain, priority + in_flight, new


def run_tick(snapshot: Snapshot, config: Config) -> _Run:
    """The tick's workflow run on the snapshot: the actions it yields and the questions it asked."""
    run = _Run(rules.Env(config=config, snapshot=snapshot))
    _walk(run, "tick", None, None, [])
    return run


def candidates(snapshot: Snapshot, config: Config) -> tuple[list[Action], list[Action], list[Action]]:
    """(actions without a slot, jobs that go before new tickets (priority work and work under way), new jobs)."""
    return _classify(run_tick(snapshot, config).out)


def decide(snapshot: Snapshot, config: Config, *, free: int = 1) -> list[Action]:
    """One project on its own with `free` slots: actions, then priority and in-flight jobs, then new jobs."""
    actions, in_flight, new = candidates(snapshot, config)
    take_in_flight = in_flight[: max(0, free)]
    take_new = new[: max(0, free - len(take_in_flight))] if len(take_in_flight) == len(in_flight) else []
    return actions + take_in_flight + take_new


def in_flight_jobs(snapshot: Snapshot, config: Config) -> list[Action]:
    return candidates(snapshot, config)[1]


def next_step(after: str, target: Any, config: Config, *, now: float) -> Action | None:
    """The step a job of kind `after` may run next in its own container, or None.

    Asked by the job itself once its first step is written back, on the PR read afresh: the PR
    workflow runs on it, and the chained step runs only if the next tick would start exactly it.
    """
    follow = CHAINS.get(after)
    if follow is None:
        return None
    snapshot = Snapshot(tickets=(), pull_requests=(target,), epics=(), merged_open_issues=(), live_jobs=frozenset(), now=now)
    run = _Run(rules.Env(config=config, snapshot=snapshot))
    _walk(run, "pull-request", None, target, [])
    action = run.out[0] if run.out else None
    return action if action is not None and action.kind == follow else None


# ── what the drawings promise ────────────────────────────────────────────────


def binding_problems() -> list[str]:
    """Every node has its function and every function its node; a `yes` path of an each-question leads on consistently."""
    found: list[str] = []
    bound = set(rules.QUESTIONS) | set(rules.ACTIONS) | set(rules.STEPS)
    drawn: set[tuple[str, str]] = set()
    for name, flow in flows().items():
        for node in flow.nodes.values():
            key = (name, node.id)
            if node.kind == END:
                continue
            drawn.add(key)
            registry: Any = {QUESTION: rules.QUESTIONS, ACTION: rules.ACTIONS, SUBFLOW: rules.STEPS}[node.kind]
            if key not in registry:
                found.append(f"{name}: {node.kind} {node.id} has no function in rules.py")
        for node in flow.questions():
            question = rules.QUESTIONS.get((name, node.id))
            if question is None or not question.each:
                continue
            first = flow.target(node.id, YES)
            if first is None or flow.nodes[first].kind not in (ACTION, SUBFLOW, END):
                found.append(f"{name}: the `{YES}` path of {node.id} must be one action or step, for each item")
                continue
            after = flow.follow(first)
            if after is not None and after != flow.target(node.id, NO):
                found.append(
                    f"{name}: {first} leads on to {after}, but {node.id} goes on to {flow.target(node.id, NO)} after the last item"
                )
    for key in sorted(bound - drawn):
        found.append(f"rules.py binds {key[0]}:{key[1]}, which the drawing does not have")
    for (name, node_id), target in rules.STEPS.items():
        if target not in flows():
            found.append(f"{name}:{node_id} runs the workflow {target}, which does not exist")
    return found


def check() -> None:
    """Raise if the drawings and the rules do not fit (for startup and tests)."""
    found = binding_problems()
    if found:
        raise WorkflowError("\n".join(found))
