"""The tick's phases, declared: what one pass over all projects does, in order.

Pictures only; the executor is `tick.py` (snapshot → decide → share the slots → execute).
Each phase names the function it stands for, so `structure.tick_problems` fails when a rename
leaves the picture behind. The tick reads every lifecycle's items; `graph.tick_diagram` draws
those six kinds from `LIFECYCLES`, so a new item kind cannot fall out of the entrance.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

PHASE = "state"
ASK = "ask"
ENDED = "ended"


@dataclass(frozen=True)
class Phase:
    name: str
    title: str
    does: str = ""
    detail: str = ""
    kind: str = PHASE
    note: str = ""
    line: int = 0


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    label: str = ""


@dataclass(frozen=True)
class Tick:
    phases: tuple[Phase, ...]
    edges: tuple[Edge, ...]
    title: str = "Tick"
    note: str = ""

    def phase(self, name: str) -> Phase:
        return next(phase for phase in self.phases if phase.name == name)


def phase(name: str, title: str, does: str = "", detail: str = "", *, kind: str = PHASE, note: str = "") -> Phase:
    return Phase(name, title, does, detail, kind, note, line=sys._getframe(1).f_lineno)


def edge(source: str, target: str, label: str = "") -> Edge:
    return Edge(source, target, label)


TICK = Tick(
    phases=(
        phase("trigger", "Tick", "tick.tick", "timer every 5 minutes, or a job finished"),
        phase("finished", "Wait for the job's unit", "jobs.wait_until_gone", "only when a job started this tick"),
        phase("lock", "Is another tick running?", "tick.tick_lock", kind=ASK),
        phase("skip", "skip", detail="one tick at a time", kind=ENDED),
        phase("projects", "Load projects", "projects.load_all", "paused projects stay out"),
        phase("orphans", "Remove orphan sandboxes", "sandbox.remove_orphans", "before deciding"),
        phase("deploy", "Deploy step", "deploy.step", "held projects start nothing"),
        phase("pauses", "Read model pauses", "pool.paused_models", "rate limits, for every project"),
        phase("picture", "Propose the Flows-PR", "picture.propose", "per project, before the snapshot"),
        phase("snapshot", "Build the snapshot", "snapshot.build", "GitHub reads, live jobs"),
        phase(
            "askMerged",
            "Any issue whose PR was merged?",
            detail="recently merged, the issue still open",
            kind=ASK,
        ),
        phase(
            "askTickets",
            "Any ticket to act on?",
            detail="ready or running, contract and blockers allowing",
            kind=ASK,
        ),
        phase("askPulls", "Any task PR to act on?", detail="a task branch with an open PR", kind=ASK),
        phase(
            "askPullsWhere",
            "Into its epic branch?",
            detail="otherwise into the integration branch",
            kind=ASK,
        ),
        phase("askEpics", "Any epic to act on?", kind=ASK),
        phase("askFlows", "Any Flows-PR to act on?", detail="the generated picture files", kind=ASK),
        phase("nothing", "Nothing to start", detail="every item kind asked, no action or job", kind=ENDED),
    ),
    edges=(
        edge("trigger", "finished"),
        edge("finished", "lock"),
        edge("lock", "skip", "yes"),
        edge("lock", "projects", "no"),
        edge("projects", "orphans"),
        edge("orphans", "deploy"),
        edge("deploy", "pauses"),
        edge("pauses", "picture"),
        edge("picture", "snapshot"),
        # One project: the tick walks its snapshot in this order (decide.candidates) and the
        # first yes ends the walk in that lifecycle. The server-wide slot pool is not drawn.
        edge("snapshot", "askMerged"),
        edge("askMerged", "merged-issue", "yes"),
        edge("askMerged", "askTickets", "no"),
        edge("askTickets", "ticket", "yes"),
        edge("askTickets", "askPulls", "no"),
        edge("askPulls", "askPullsWhere", "yes"),
        edge("askPulls", "askEpics", "no"),
        edge("askPullsWhere", "sub-pr", "into its epic"),
        edge("askPullsWhere", "standalone-pr", "into the integration branch"),
        edge("askEpics", "epic", "yes"),
        edge("askEpics", "askFlows", "no"),
        edge("askFlows", "flows-pr", "yes"),
        edge("askFlows", "nothing", "no"),
    ),
    note=(
        "One tick for one project, as a chain of questions. Grey is a phase, a yellow diamond a "
        "question, purple an item kind: a yes ends the walk in that lifecycle (click it), a no "
        "asks the next question. The lifecycle page then asks its own state and guard questions "
        "and names the action or the job; a job takes one slot. The server-wide sharing of slots "
        "between projects is left out of this picture."
    ),
)
