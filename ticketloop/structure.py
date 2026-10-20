"""Structural checks of the declared lifecycles: what the pictures promise must hold.

- every guard has a label and every state a unique name;
- every transition yields a known job or action;
- every `leads_to` names an existing state (`state`, or `lifecycle:state`);
- every state is reachable: an entry state, the target of a job's `leads_to`, or entered from
  outside the loop (`entered_by`);
- every loop through jobs passes a state with a limited transition, so no item cycles forever;
- every strategy a transition depends on is a known strategy.
"""

from __future__ import annotations

from collections.abc import Iterable

from ticketloop.lifecycle import STRATEGIES, Lifecycle
from ticketloop.model import ACTION_KINDS, JOB_KINDS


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
            for ref in transition.then.leads_to:
                if ":" not in ref and ref in graph:  # unknown names are reported by `problems`
                    graph[state.name].add(ref)
    return graph


def _cycles_without_limit(lifecycle: Lifecycle) -> list[list[str]]:
    """Strongly connected groups of states (loops) none of whose states has a limited transition."""
    graph = edges(lifecycle)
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
    bad = []
    for group in groups:
        loops = len(group) > 1 or group[0] in graph[group[0]]
        limited = any(t.limit for name in group for t in lifecycle.state(name).transitions)
        if loops and not limited:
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
                for ref in transition.then.leads_to:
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
