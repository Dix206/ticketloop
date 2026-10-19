"""Machine-readable supervisor state kept in one bot comment per issue or PR.

GitHub stays the source of truth: counters that must survive a supervisor restart
(review rounds, resolver attempts, epic fix rounds) live in an HTML comment that the
supervisor edits in place, never in a local file.
"""

from __future__ import annotations

import json
import re
from typing import Any

PREFIX = "<!-- veridu-supervisor "
SUFFIX = " -->"
_PATTERN = re.compile(r"<!-- veridu-supervisor (\{.*?\}) -->", re.DOTALL)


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
    lines = ["**Supervisor-Zustand** (wird vom Supervisor gepflegt, bitte nicht bearbeiten)", ""]
    for key in sorted(state):
        if key == "timeline":
            # Rendered in its own comment (supervisor/timeline.py); here it would only double the size.
            lines.append(f"- `timeline`: {len(state[key])} Einträge")
            continue
        lines.append(f"- `{key}`: `{json.dumps(state[key], ensure_ascii=False)}`")
    return "\n".join(lines)
