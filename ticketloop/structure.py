"""Structural checks of what the pictures promise: the flows inside a job, and the workflows of the tick.

Flows inside a job (`flow_problems`):

- every step has a label and a unique name, and the start step exists;
- every outcome leads to an existing step or to an end;
- every step is reachable from the start;
- every loop passes a step with a limit;
- a step that runs a flow has a transition for each of that flow's ends;
- every job kind names the flows it runs, and every flow is run by a job or by another flow.

The workflows (`workflow_problems`): the drawings in `ticketloop/workflows/` follow their dialect
(workflow.py), every node has its function in rules.py and every function its node (engine.py).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from ticketloop import engine, workflow
from ticketloop.flow import AGENT, BOX, HOST, Flow, is_end


def _groups(graph: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected groups of nodes (Tarjan); a group of more than one node, or a node with an edge to itself, is a loop."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    groups: list[list[str]] = []
    counter = [0]

    def visit(node: str) -> None:
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in graph[node]:
            if nxt not in index:
                visit(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            group = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                group.append(member)
                if member == node:
                    break
            groups.append(group)

    for node in graph:
        if node not in index:
            visit(node)
    return groups


def _loops(graph: dict[str, set[str]]) -> list[list[str]]:
    return [group for group in _groups(graph) if len(group) > 1 or group[0] in graph[group[0]]]


def flow_edges(flow: Flow) -> dict[str, set[str]]:
    """step → the steps its outcomes lead to."""
    return {step.name: {target for _, target in step.next if not is_end(target)} for step in flow.steps}


def _reachable(graph: dict[str, set[str]], start: str) -> set[str]:
    seen, todo = set(), [start]
    while todo:
        node = todo.pop()
        if node in seen or node not in graph:
            continue
        seen.add(node)
        todo += graph[node]
    return seen


def flow_problems(flows: Iterable[Flow], job_flows: Mapping[str, Iterable[str]], job_kinds: Iterable[str]) -> list[str]:
    flows = tuple(flows)
    by_name = {flow.name: flow for flow in flows}
    found: list[str] = []
    for flow in flows:
        names = [step.name for step in flow.steps]
        if len(names) != len(set(names)):
            found.append(f"{flow.name}: duplicate step names")
        if flow.start not in names:
            found.append(f"{flow.name}: start step {flow.start!r} does not exist")
        if not flow.ends():
            found.append(f"{flow.name}: never ends")
        for step in flow.steps:
            where = f"{flow.name}.{step.name}"
            if not step.label:
                found.append(f"{where}: no label")
            if step.does not in (BOX, AGENT, HOST):
                found.append(f"{where}: does {step.does!r}")
            for outcome, target in step.next:
                if not is_end(target) and target not in names:
                    found.append(f"{where}: outcome {outcome!r} leads to unknown step {target!r}")
            inner = step.sub
            if inner is not None:
                for missing in [outcome for outcome in inner.ends() if step.target(outcome) is None]:
                    found.append(f"{where}: no transition for {inner.name}'s end {missing!r}")
        graph = {name: {t for t in targets if t in names} for name, targets in flow_edges(flow).items()}
        for name in [name for name in names if name not in _reachable(graph, flow.start)]:
            found.append(f"{flow.name}.{name}: unreachable from {flow.start!r}")
        for group in _loops(graph):
            if not any(flow.step(name).limit for name in group):
                found.append(f"{flow.name}: loop {' → '.join(sorted(group))} has no limit")
    used = {name for names_ in job_flows.values() for name in names_}
    used |= {step.sub.name for flow in flows for step in flow.steps if step.sub is not None}
    for kind in job_kinds:
        if kind not in job_flows:
            found.append(f"job {kind}: runs no flow")
    for kind, names_ in job_flows.items():
        for name in names_:
            if name not in by_name:
                found.append(f"job {kind}: unknown flow {name!r}")
    for flow in flows:
        if flow.name not in used:
            found.append(f"{flow.name}: run by no job and no flow")
    return found


def workflow_problems() -> list[str]:
    """What is wrong with the workflows of the core: their drawings, and how rules.py binds them."""
    found: list[str] = []
    for name in workflow.WORKFLOWS:
        try:
            found += workflow.problems(workflow.parse(workflow.read(name), name))
        except workflow.WorkflowError as error:
            found.append(str(error))
    return found + engine.binding_problems()
