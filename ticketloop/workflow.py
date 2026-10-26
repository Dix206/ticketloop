"""The workflows of the loop, read from the Markdown files in `ticketloop/workflows/`.

A workflow file is the specification the tick runs: a Mermaid flowchart (the drawing) and a table
of conditions (what each question asks). The drawing fixes the structure: which questions there
are, in which order, where `ja` and `nein` lead, and which action or job ends a path. The Python
side (`rules.py`) binds a function to every node id; `engine.py` walks the graph.

The Mermaid dialect is small and checked on load (`problems`):

- `id{"text"}` a question; its two edges are labelled `ja` and `nein`;
- `id("text")` an action or a job (what it is, `rules.py` says);
- `id[["text"]]` another workflow, run as a step;
- `id(("text"))` an end: nothing (more) to do on this path;
- `a -. ja .-> b` an outcome of a question, `a -. nichts zu tun .-> b` the way on after a step that
  found nothing to do, `a --> b` the way on after an action or a step.

The text of a node is for the reader and changes no behaviour; the edges do. Below the drawing
two tables, keyed by node id: `| Knoten | Bedingungen |` says what each question asks, and
`| Knoten | Wirkung |` what each action or job changes on GitHub. The numbers that bound a loop
are not in the text of a node but in the project's settings (rules.SETTINGS).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from importlib import resources

QUESTION = "question"
ACTION = "action"
SUBFLOW = "subflow"
END = "end"

YES = "ja"
NO = "nein"
NOTHING = "nichts zu tun"
OUTCOMES = (YES, NO, NOTHING)

_NODE_PATTERNS = (
    (re.compile(r'^(\w+)\(\("(.*)"\)\)$'), END),
    (re.compile(r'^(\w+)\[\["(.*)"\]\]$'), SUBFLOW),
    (re.compile(r'^(\w+)\{"(.*)"\}$'), QUESTION),
    (re.compile(r'^(\w+)\("(.*)"\)$'), ACTION),
)
_OUTCOME_EDGE = re.compile(r"^(\w+) -\. (.+?) \.-> (\w+)$")
_PLAIN_EDGE = re.compile(r"^(\w+) --> (\w+)$")
_DIRECTION = re.compile(r"^flowchart (LR|TB|TD|RL|BT)$")
_FENCE = re.compile(r"^```mermaid\s*$")


class WorkflowError(ValueError):
    """A workflow file the dialect cannot read."""


@dataclass(frozen=True)
class Node:
    id: str
    kind: str
    text: str
    line: int = 0


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    # `ja`, `nein`, `nichts zu tun`, or "" for `-->`.
    label: str = ""
    line: int = 0


@dataclass(frozen=True)
class Workflow:
    name: str
    title: str
    # The text above the drawing.
    intro: str
    direction: str
    nodes: dict[str, Node]
    edges: tuple[Edge, ...]
    # Node id → the conditions the node's function checks (the table below the drawing).
    conditions: dict[str, str]
    # Node id → what an action or a job changes (the second table).
    effects: dict[str, str] = field(default_factory=dict)
    # The drawing as written, for the pictures; and the Markdown below it (the conditions table and what goes with it).
    mermaid: str = field(default="", compare=False)
    outro: str = field(default="", compare=False)

    def out(self, node: str) -> list[Edge]:
        return [edge for edge in self.edges if edge.source == node]

    def into(self, node: str) -> list[Edge]:
        return [edge for edge in self.edges if edge.target == node]

    def target(self, node: str, label: str) -> str | None:
        """Where `label` leads from `node`, None when no such edge."""
        return next((edge.target for edge in self.edges if edge.source == node and edge.label == label), None)

    def follow(self, node: str) -> str | None:
        """The way on after an action or a step: its `-->` edge, else its `nichts zu tun` edge."""
        return self.target(node, "") or self.target(node, NOTHING)

    @property
    def entry(self) -> str:
        """The one node nothing leads to."""
        entries = [node for node in self.nodes if not self.into(node)]
        if len(entries) != 1:
            raise WorkflowError(f"{self.name}: needs exactly one entry node, has {entries}")
        return entries[0]

    def questions(self) -> list[Node]:
        return [node for node in self.nodes.values() if node.kind == QUESTION]


def _split(text: str) -> tuple[str, list[str]]:
    """Title, and the lines of the Markdown after it."""
    lines = text.splitlines()
    title = next((line[2:].strip() for line in lines if line.startswith("# ")), "")
    return title, lines


def _tables(lines: list[str]) -> dict[str, dict[str, str]]:
    """Rows of every `| Knoten | Bedingungen |` and `| Knoten | Wirkung |` table: node id → text."""
    found: dict[str, dict[str, str]] = {"bedingungen": {}, "wirkung": {}}
    current: dict[str, str] | None = None
    started = False
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            current, started = None, False
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not started:
            started = True
            current = found.get(cells[1].lower()) if len(cells) >= 2 and cells[0].lower() == "knoten" else None
            continue
        if current is None or set(stripped) <= {"|", "-", " ", ":"}:
            continue
        match = re.fullmatch(r"`(\w+)`", cells[0])
        if match and len(cells) >= 2:
            current[match.group(1)] = " | ".join(cells[1:]).strip()
    return found


def parse(text: str, name: str) -> Workflow:
    """A workflow from its Markdown. Raises WorkflowError for what the dialect does not allow."""
    title, lines = _split(text)
    start = next((i for i, line in enumerate(lines) if _FENCE.match(line.strip())), None)
    if start is None:
        raise WorkflowError(f"{name}: no ```mermaid block")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip() == "```"), None)
    if end is None:
        raise WorkflowError(f"{name}: the mermaid block is not closed")
    if any(_FENCE.match(line.strip()) for line in lines[end + 1 :]):
        raise WorkflowError(f"{name}: more than one mermaid block")
    intro = "\n".join(lines[:start]).split("\n", 1)[-1].strip() if lines[:start] else ""
    body = lines[start + 1 : end]

    direction = ""
    nodes: dict[str, Node] = {}
    raw_edges: list[tuple[str, str, str, int]] = []
    for offset, raw in enumerate(body):
        number = start + 2 + offset
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue
        matched = _DIRECTION.match(line)
        if matched:
            direction = matched.group(1)
            continue
        found = next(((pattern.match(line), kind) for pattern, kind in _NODE_PATTERNS if pattern.match(line)), None)
        if found is not None:
            match, kind = found
            assert match is not None
            if match.group(1) in nodes:
                raise WorkflowError(f"{name}:{number}: node {match.group(1)} is declared twice")
            nodes[match.group(1)] = Node(match.group(1), kind, match.group(2), number)
            continue
        outcome = _OUTCOME_EDGE.match(line)
        if outcome:
            raw_edges.append((outcome.group(1), outcome.group(3), outcome.group(2).strip(), number))
            continue
        plain = _PLAIN_EDGE.match(line)
        if plain:
            raw_edges.append((plain.group(1), plain.group(2), "", number))
            continue
        raise WorkflowError(f"{name}:{number}: not part of the dialect: {line}")
    if not direction:
        raise WorkflowError(f"{name}: the drawing has no `flowchart` line")
    edges = tuple(Edge(source, target, label, number) for source, target, label, number in raw_edges)
    tables = _tables(lines[end + 1 :])
    return Workflow(
        name=name,
        title=title,
        intro=intro,
        direction=direction,
        nodes=nodes,
        edges=edges,
        conditions=tables["bedingungen"],
        effects=tables["wirkung"],
        mermaid="\n".join(lines[start : end + 1]),
        outro="\n".join(lines[end + 1 :]).strip(),
    )


def problems(flow: Workflow) -> list[str]:
    """What is wrong with the drawing, as the dialect defines it (empty: fine)."""
    found: list[str] = []
    for edge in flow.edges:
        for end in (edge.source, edge.target):
            if end not in flow.nodes:
                found.append(f"{flow.name}:{edge.line}: edge names no node: {end}")
        if edge.label and edge.label not in OUTCOMES:
            found.append(f"{flow.name}:{edge.line}: unknown outcome '{edge.label}' (one of {', '.join(OUTCOMES)})")
    if found:
        return found
    for node in flow.nodes.values():
        out = flow.out(node.id)
        labels = sorted(edge.label for edge in out)
        if node.kind == QUESTION:
            if labels != sorted([YES, NO]):
                found.append(f"{flow.name}: question {node.id} needs one `{YES}` and one `{NO}` edge, has {labels or 'none'}")
            if node.id not in flow.conditions:
                found.append(f"{flow.name}: question {node.id} has no row in the conditions table")
        elif node.kind == END:
            if out:
                found.append(f"{flow.name}: end {node.id} must not lead anywhere")
        elif node.kind in (ACTION, SUBFLOW):
            if node.kind == ACTION and node.id not in flow.effects:
                found.append(f"{flow.name}: {node.id} has no row in the effects table")
            if len(out) > 1:
                found.append(f"{flow.name}: {node.id} has {len(out)} edges, at most one is allowed")
            if node.kind == ACTION and out and out[0].label:
                found.append(f"{flow.name}: action {node.id} may only lead on with `-->`")
            if node.kind == SUBFLOW and out and out[0].label not in ("", NOTHING):
                found.append(f"{flow.name}: step {node.id} may only lead on with `-->` or `{NOTHING}`")
    for node_id in flow.conditions:
        if node_id not in flow.nodes or flow.nodes[node_id].kind != QUESTION:
            found.append(f"{flow.name}: the conditions table names {node_id}, which is no question of the drawing")
    for node_id in flow.effects:
        if node_id not in flow.nodes or flow.nodes[node_id].kind != ACTION:
            found.append(f"{flow.name}: the effects table names {node_id}, which is no action or job of the drawing")
    entries = [node for node in flow.nodes if not flow.into(node)]
    if len(entries) != 1:
        found.append(f"{flow.name}: needs exactly one entry node, has {entries or 'none'}")
        return found
    reached, todo = {entries[0]}, [entries[0]]
    while todo:
        for edge in flow.out(todo.pop()):
            if edge.target not in reached:
                reached.add(edge.target)
                todo.append(edge.target)
    for node_id in flow.nodes:
        if node_id not in reached:
            found.append(f"{flow.name}: {node_id} cannot be reached from {entries[0]}")
    return found


WORKFLOWS = ("tick", "cleanup", "pull-request")


def read(name: str) -> str:
    return resources.files("ticketloop.workflows").joinpath(f"{name}.md").read_text(encoding="utf-8")


def load(name: str) -> Workflow:
    """One workflow of the core, checked."""
    flow = parse(read(name), name)
    found = problems(flow)
    if found:
        raise WorkflowError("\n".join(found))
    return flow


def load_all() -> dict[str, Workflow]:
    return {name: load(name) for name in WORKFLOWS}
