"""Interactive HTML view of a project's flow picture.

Built from the Markdown that `graph.render` draws: same diagrams, one page to open offline.
Assets live under `ticketloop/flows_view/` (CSS, JS, vendored Mermaid).
"""

from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path
from urllib.parse import unquote

from ticketloop import graph
from ticketloop.config import Config

SKIP = {"Legend"}
# The workflows the tick runs: a group of their own in the page.
GROUPS = {"Tick": "tick", "Aufräumen": "tick", "PR bearbeiten": "tick"}
SHORT_TITLES: dict[str, str] = {}

KIND_PREFIXES = (
    "unter-workflow",
    "job-ende",
    "zustand. ",
    "zustand",
    "abfrage",
    "abschluss",
    "wartet. ",
    "wartet: ",
    "wartet",
    "agent",
    "ticket",
    "job",
)

ASSETS = resources.files("ticketloop.flows_view")


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = text.replace("_", "")
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-")


def plain(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def split_detail(raw: str) -> tuple[str, str]:
    text = raw.strip()
    lower = text.lower()
    for prefix in KIND_PREFIXES:
        if lower.startswith(prefix):
            text = text[len(prefix) :].strip(" .")
            break
    outside = ""
    match = re.search(r"\bvon außen,?\s*", text, flags=re.IGNORECASE)
    if match:
        outside = text[match.end() :].strip(" .")
        text = text[: match.start()].strip(" .")
    return text, outside


def _unescape(value: str) -> str:
    return (
        value.replace("#quot;", '"')
        .replace("#lt;", "<")
        .replace("#gt;", ">")
        .replace("#124;", "|")
        .replace("#91;", "[")
        .replace("#93;", "]")
        .replace("#58;", ":")
        .replace("#45;", "-")
    )


def _split_label(label: str) -> tuple[str, str]:
    title, marker, tail = label.partition("<br/><small>")
    detail = ""
    if marker:
        small = re.match(r"^(.*)</small>$", tail.strip(), flags=re.S)
        detail = small.group(1) if small else tail.strip()
    return _unescape(title).replace("<br/>", " ").replace("<br>", " "), _unescape(detail)


_SHAPES = (
    r'\(\("(.*)"\)\)',
    r'\[\["(.*)"\]\]',
    r'\{\{"(.*)"\}\}',
    r'\{"(.*)"\}',
    r'\[\("(.*)"\)\]',
    r'\("(.*)"\)',
    r'\["(.*)"\]',
)
# A node written into an edge line (`a --> b{"text"}`) as well as on a line of its own.
_ENDPOINT = r'(\w+(?:\(\(".*?"\)\)|\[\[".*?"\]\]|\{\{".*?"\}\}|\{".*?"\}|\[\(".*?"\)\]|\(".*?"\)|\[".*?"\])?)'
_EDGES = (
    (re.compile(rf"^{_ENDPOINT} -->\|(.*)\| {_ENDPOINT}$"), 1, 3, 2),
    (re.compile(rf"^{_ENDPOINT} -\. (.+?) \.-> {_ENDPOINT}$"), 1, 3, 2),
    (re.compile(rf"^{_ENDPOINT} --> {_ENDPOINT}$"), 1, 2, None),
)


# What a node of a drawing without classes is, by its shape: a double frame is another workflow, a circle an end.
_SHAPE_KIND = {0: "ended", 1: "foreign", 2: "agent"}


def _declaration(text: str) -> tuple[str, str, str] | None:
    """`id`, label and default kind of a node written as `id("text")` and so on; None if `text` is no node."""
    for index, shape in enumerate(_SHAPES):
        match = re.match(rf"^(\w+){shape}$", text)
        if match:
            return match.group(1), match.group(2), _SHAPE_KIND.get(index, "")
    return None


def parse_mermaid(body: str) -> tuple[list[dict], list[dict], str | None]:
    nodes: dict[str, dict] = {}
    order: list[str] = []
    edges: list[dict] = []

    def add_node(nid: str, label: str, kind: str = "") -> None:
        title, detail = _split_label(label)
        body_text, outside = split_detail(detail)
        nodes[nid] = {
            "id": nid,
            "title": title,
            "kind": kind,
            "detail": body_text,
            "outside": outside,
            "note": "",
            "summary": "",
            "does": "",
            "limit": "",
            "href": "",
            "rows": [],
            "effect": "",
            "settings": [],
            "jobinfo": {},
            "job": "",
        }
        order.append(nid)

    def endpoint(text: str) -> str:
        declared = _declaration(text)
        if declared is not None and declared[0] not in nodes:
            add_node(*declared)
        return declared[0] if declared is not None else text

    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("%%") or line.startswith("classDef") or line.startswith("flowchart") or line.startswith("style "):
            continue
        declared = _declaration(line)
        if declared is not None:
            add_node(*declared)
            continue
        for pattern, source_group, target_group, label_group in _EDGES:
            edge = pattern.match(line)
            if edge:
                source, target = endpoint(edge.group(source_group)), endpoint(edge.group(target_group))
                label = _unescape(edge.group(label_group)) if label_group else ""
                edges.append({"from": source, "to": target, "label": label.strip()})
                break
        else:
            click = re.match(r'^click (\w+) "#([^"]+)"', line)
            if click and click.group(1) in nodes:
                nodes[click.group(1)]["href"] = unquote(click.group(2))
                continue
            klass = re.match(r"^class ([\w,]+) (\w+)$", line)
            if klass:
                for nid in klass.group(1).split(","):
                    if nid in nodes:
                        nodes[nid]["kind"] = klass.group(2)
    targets = {edge["to"] for edge in edges}
    start = next((nid for nid in order if nid not in targets), None)
    return [nodes[nid] for nid in order], edges, start


def rewrite_mermaid(body: str) -> str:
    lines = []
    for raw in body.splitlines():
        stripped = raw.strip()
        if stripped.startswith("click "):
            continue
        if stripped.startswith("%%{") and "init" in stripped:
            continue
        lines.append(raw.rstrip())
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip() + "\n"


def split_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [cell.strip() for cell in line.split("|")]


def find_node(nodes: list[dict], title: str) -> dict | None:
    hits = [node for node in nodes if node["title"] == title]
    for kind in ("state", "waits", "job", "agent", "abschluss", "foreign", "ticket"):
        for node in hits:
            if node["kind"] == kind:
                return node
    return hits[0] if hits else None


def _row_node(by_id: dict[str, dict], row: list[str]) -> dict | None:
    match = re.fullmatch(r"`(\w+)`", row[0].strip()) if row else None
    return by_id.get(match.group(1)) if match else None


def apply_conditions(nodes: list[dict], rows: list[list[str]]) -> None:
    """The tables a workflow's nodes are described by, keyed by node id.

    `| Knoten | Bedingungen |`: what a question asks; `| Knoten | Wirkung |`: what an action or job changes;
    `| Knoten | Einstellung | Wert | Bedeutung |`: the project setting a question depends on;
    `| Knoten | Job | Modelle | ... |`: what is behind a job. Shown when the node is selected."""
    by_id = {node["id"]: node for node in nodes}
    header = [plain(cell) for cell in rows[0]]
    for row in rows[2:]:
        node = _row_node(by_id, row)
        if node is None or len(row) < 2:
            continue
        kind = header[1].lower()
        if kind == "bedingungen":
            node["summary"] = plain(" | ".join(row[1:]))
        elif kind == "wirkung":
            node["effect"] = plain(" | ".join(row[1:]))
        elif kind == "einstellung":
            node["settings"].append({"key": plain(row[1]), "value": plain(row[2]), "meaning": plain(row[3]) if len(row) > 3 else ""})
        elif kind == "job":
            node["jobinfo"] = {column: plain(cell) for column, cell in zip(header[2:], row[2:], strict=False)}
            node["job"] = plain(row[1])


def apply_table(nodes: list[dict], table_lines: list[str]) -> None:
    rows = [split_row(line) for line in table_lines if line.strip()]
    if len(rows) < 2:
        return
    header = [plain(cell).lower() for cell in rows[0]]
    if header and header[0] == "knoten":
        apply_conditions(nodes, rows)
        return
    last: dict | None = None
    for row in rows[2:]:
        if not any(row):
            continue
        if header and header[0] == "step":
            if not row[0].strip():
                continue
            match = re.search(r"\*\*([^*]+)\*\*(?::\s*(.*))?$", row[0])
            if not match:
                continue
            node = find_node(nodes, match.group(1).strip())
            if not node:
                continue
            node["summary"] = plain(match.group(2) or "")
            node["does"] = plain(row[1] if len(row) > 1 else "")
            node["limit"] = plain(row[3] if len(row) > 3 else "")
            continue
        if row[0].strip():
            match = re.search(r"\*\*([^*]+)\*\*", row[0])
            name = match.group(1).strip() if match else plain(row[0])
            if name == "other":
                last = None
                continue
            last = find_node(nodes, name)
        if not last:
            continue
        last["rows"].append(
            {
                "guard": plain(row[2] if len(row) > 2 else ""),
                "then": row[3] if len(row) > 3 else "",
                "limit": plain(row[4] if len(row) > 4 else ""),
            }
        )


def parse_section(section: str, group: str) -> dict | None:
    first, _, rest = section.partition("\n")
    heading = re.match(r"^#{2,3} (.+)$", first.strip())
    if not heading:
        return None
    title = heading.group(1).strip()
    if title in SKIP or "```mermaid" not in rest:
        return None
    before, _, after = rest.partition("```mermaid")
    mermaid, _, tail = after.partition("```")
    blurbs: list[str] = []
    buf: list[str] = []
    for line in before.splitlines():
        stripped = line.strip()
        if not stripped:
            if buf:
                blurbs.append(plain(" ".join(buf)))
                buf = []
            continue
        if stripped.startswith("|") or stripped.startswith("#"):
            continue
        buf.append(stripped)
    if buf:
        blurbs.append(plain(" ".join(buf)))
    nodes, edges, start = parse_mermaid(mermaid)
    tables: list[list[str]] = []
    notes: list[tuple[str, str]] = []
    in_table = False
    for line in tail.splitlines():
        if line.strip().startswith("|"):
            if not in_table:
                tables.append([])
            in_table = True
            tables[-1].append(line)
            continue
        in_table = False  # a table ends at the first line that is none of its rows
        note = re.match(r"^- \*\*(.+?)\*\*: (.+)$", line.strip())
        if note:
            notes.append((note.group(1).strip(), plain(note.group(2))))
    for table in tables:
        apply_table(nodes, table)
    for key, text in notes:
        node = find_node(nodes, key)
        if node and text not in node["detail"] and text not in node["summary"]:
            node["note"] = text
    for node in nodes:
        if not node["kind"]:
            node["kind"] = "state"
    return {
        "id": slugify(title),
        "title": title,
        "short": SHORT_TITLES.get(title, title),
        "group": GROUPS.get(title, group),
        "blurb": [blurb for blurb in blurbs if blurb],
        "nodes": nodes,
        "edges": edges,
        "start": start,
        "layout": "dagre" if any(edge["from"] == edge["to"] for edge in edges) else "elk",
        "mermaid": rewrite_mermaid(mermaid),
    }


def parse_markdown(text: str, *, title: str) -> dict:
    intro, _, body = text.partition("\n## ")
    if body:
        body = "## " + body
    diagrams = []
    for section in re.split(r"(?=^#{2,3} )", body, flags=re.MULTILINE):
        if not section.strip() or section.startswith("## Jobs"):
            continue
        level = 3 if section.startswith("### ") else 2
        diagram = parse_section(section, "job" if level == 3 else "tick")
        if diagram:
            diagrams.append(diagram)
    ids = {diagram["id"] for diagram in diagrams}
    titles = {diagram["title"]: diagram["id"] for diagram in diagrams}
    missing = []
    for diagram in diagrams:
        for node in diagram["nodes"]:
            if node["href"] and node["href"] not in ids:
                missing.append(f"{diagram['id']}:{node['id']} -> {node['href']}")
            if node["kind"] == "foreign" and not node["href"]:
                target = titles.get(node["title"])
                if target:
                    node["href"] = target
                else:
                    missing.append(f"foreign {diagram['id']}:{node['title']}")
    if missing:
        raise ValueError("unresolved links:\n" + "\n".join(missing))
    if not diagrams:
        raise ValueError("no diagrams in the flow picture")
    return {"title": title, "diagrams": diagrams}


def assemble_html(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    css = ASSETS.joinpath("app.css").read_text(encoding="utf-8")
    js = ASSETS.joinpath("app.js").read_text(encoding="utf-8")
    brand = data["title"]
    return f"""<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{brand} · Agent loop</title>
  <style>
{css}
  </style>
</head>
<body>
  <script id="flows-data" type="application/json">{payload}</script>
  <script src="mermaid.min.js"></script>
  <script>
{js}
  </script>
</body>
</html>
"""


def mermaid_bytes() -> bytes:
    return ASSETS.joinpath("mermaid.min.js").read_bytes()


def render(config: Config, *, markdown: str | None = None) -> str:
    """The interactive HTML for one project's picture (paired with FLOWS.md)."""
    text = markdown if markdown is not None else graph.render(config)
    data = parse_markdown(text, title=config.project)
    return assemble_html(data)


def files(config: Config) -> dict[str, bytes]:
    """Path → content for every file the Flows-PR proposes."""
    from ticketloop.model import FLOWS_FILE, FLOWS_HTML, FLOWS_MERMAID

    markdown = graph.render(config)
    return {
        FLOWS_FILE: markdown.encode("utf-8"),
        FLOWS_HTML: render(config, markdown=markdown).encode("utf-8"),
        FLOWS_MERMAID: mermaid_bytes(),
    }


def write_local(directory: Path, config: Config) -> list[Path]:
    """Write the picture files under `directory` (usually `.ticketloop`)."""
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for path, content in files(config).items():
        name = Path(path).name
        target = directory / name
        target.write_bytes(content)
        written.append(target)
    return written
