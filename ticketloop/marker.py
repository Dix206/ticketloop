"""Machine-readable supervisor state kept in one bot comment per issue or PR.

GitHub stays the source of truth: counters that must survive a supervisor restart
(review rounds, resolver attempts, epic fix rounds) live in an HTML comment that the
supervisor edits in place, never in a local file.
"""

from __future__ import annotations

import json
import re
from typing import Any

PREFIX = "<!-- ticketloop "
SUFFIX = " -->"
_PATTERN = re.compile(r"<!-- ticketloop (\{.*?\}) -->", re.DOTALL)


def parse(body: str) -> dict[str, Any] | None:
    match = _PATTERN.search(body or "")
    if match is None:
        return None
    try:
        value = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def render(state: dict[str, Any], summary: str) -> str:
    payload = json.dumps(state, sort_keys=True, separators=(",", ":"))
    return f"{PREFIX}{payload}{SUFFIX}\n{summary}"


def summarize(state: dict[str, Any]) -> str:
    lines = ["**Supervisor state** (kept by the supervisor, please do not edit)", ""]
    for key in sorted(state):
        if key in ("provenance", "timeline"):
            # Rendered in the PR description (provenance.py); here it would only double the size.
            # `timeline`: the entries jobs left before the provenance block replaced the timeline comment.
            lines.append(f"- `{key}`: {len(state[key])} entries")
            continue
        lines.append(f"- `{key}`: `{json.dumps(state[key], ensure_ascii=False)}`")
    return "\n".join(lines)
