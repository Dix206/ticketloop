"""Structural checks of the declared lifecycles and flows: what the pictures promise must hold.

Lifecycles (`problems`):

- every guard has a label and every state a unique name;
- every transition yields a known job or action;
- every `leads_to` names an existing state (`state`, or `lifecycle:state`);
- every state is reachable: an entry state, the target of a job's `leads_to`, or entered from
  outside the loop (`entered_by`);
- every loop through jobs passes a state with a limited transition, so no item cycles forever;
- every strategy a transition depends on is a known strategy.

Flows inside a job (`flow_problems`):

- every step has a label and a unique name, and the start step exists;
- every outcome leads to an existing step or to an end;
- every step is reachable from the start;
- every loop passes a step with a limit;
- a step that runs a flow has a transition for each of that flow's ends;
- every job kind names the flows it runs, and every flow is run by a job or by another flow.

The tick (`tick_problems`): every phase names a function the core has, every edge names a phase
or an item kind, every phase is reachable from the first one, and every lifecycle is read.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from importlib import import_module

from ticketloop.flow import AGENT, BOX, HOST, Flow, is_end
from ticketloop.lifecycle import STRATEGIES, Lifecycle, lead_ref
from ticketloop.lifecycles import LIFECYCLES
from ticketloop.model import ACTION_KINDS, JOB_KINDS
from ticketloop.tickflow import TICK, Tick


def _resolve(ref: str, lifecycle: Lifecycle, by_name: dict[str, Lifecycle]) -> tuple[str, str] | None:
    lc_name, _, state_name = ref.rpartition(":")
    target = by_name.get(lc_name) if lc_name else lifecycle
    if target is None or state_name not in {state.name for state in target.states}:
        return None
    return target.name, state_name


def edges(lifecycle: Lifecycle) -> dict[str, set[str]]:
    """state → states its jobs lead to, within the lifecycle."""
    graph: dict[str, set[str]] = {state.name: set() for state in lifecycle.states}
    for state in lifecycle.states:
        for transition in state.transitions:
            for lead in transition.then.leads_to:
                ref = lead_ref(lead)
                if ":" not in ref and ref in graph:  # unknown names are reported by `problems`
                    graph[state.name].add(ref)
    return graph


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


def _cycles_without_limit(lifecycle: Lifecycle) -> list[list[str]]:
    """Loops of states none of whose states has a limited transition."""
    bad = []
    for group in _loops(edges(lifecycle)):
        if not any(t.limit for name in group for t in lifecycle.state(name).transitions):
            bad.append(sorted(group))
    return bad


def problems(lifecycles: Iterable[Lifecycle]) -> list[str]:
    lifecycles = tuple(lifecycles)
    by_name = {lc.name: lc for lc in lifecycles}
    found: list[str] = []
    reached: set[tuple[str, str]] = set()
    for lc in lifecycles:
        names = [state.name for state in lc.states]
        if len(names) != len(set(names)):
            found.append(f"{lc.name}: duplicate state names")
        for entry in lc.entry:
            if entry not in names:
                found.append(f"{lc.name}: entry state {entry!r} does not exist")
        for state in lc.states:
            where = f"{lc.name}:{state.name}"
            if not state.when.label:
                found.append(f"{where}: state condition has no label")
            for transition in state.transitions:
                if not transition.guard.label:
                    found.append(f"{where}: transition without a label")
                kind = transition.then.kind
                if kind and kind not in JOB_KINDS and kind not in ACTION_KINDS:
                    found.append(f"{where}: unknown job or action {kind!r}")
                if transition.strategy is not None and transition.strategy[0] not in STRATEGIES:
                    found.append(f"{where}: unknown strategy {transition.strategy[0]!r}")
                for lead in transition.then.leads_to:
                    ref = lead_ref(lead)
                    target = _resolve(ref, lc, by_name)
                    if target is None:
                        found.append(f"{where}: leads to unknown state {ref!r}")
                    else:
                        reached.add(target)
    for lc in lifecycles:
        for state in lc.states:
            key = (lc.name, state.name)
            if state.name not in lc.entry and not state.entered_by and key not in reached:
                found.append(f"{lc.name}:{state.name}: unreachable (no entry, no job leads here, no outside event)")
        for group in _cycles_without_limit(lc):
            found.append(f"{lc.name}: loop {' → '.join(group)} has no limit")
    return found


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


def tick_problems(tick: Tick = TICK, lifecycles: Iterable[Lifecycle] = LIFECYCLES) -> list[str]:
    """Every phase names a real function; every edge and yes-target is known and reachable;
    every lifecycle is read by the tick."""
    if not tick.phases:
        return ["tick: no phases"]
    found: list[str] = []
    names = {phase.name for phase in tick.phases}
    if len(names) != len(tick.phases):
        found.append("tick: duplicate phase names")
    items = {lifecycle.name for lifecycle in lifecycles}
    known = names | items
    for phase in tick.phases:
        if not phase.title:
            found.append(f"tick phase {phase.name}: no title")
        if not phase.does:
            continue
        module, _, attr = phase.does.partition(".")
        try:
            getattr(import_module(f"ticketloop.{module}"), attr)
        except (ImportError, AttributeError):
            found.append(f"tick phase {phase.name}: no {phase.does}")
    graph: dict[str, set[str]] = {name: set() for name in known}
    entered: set[str] = set()
    for step in tick.edges:
        for end in (step.source, step.target):
            if end not in known:
                found.append(f"tick edge names no phase or lifecycle: {end}")
        if step.source in graph and step.target in graph:
            graph[step.source].add(step.target)
        if step.target in items:
            entered.add(step.target)
    for name in sorted(names - _reachable(graph, tick.phases[0].name)):
        found.append(f"tick phase not reachable: {name}")
    for name in sorted(items - entered):
        found.append(f"tick: lifecycle {name} is never read")
    return found
