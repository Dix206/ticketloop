"""The core's opencode roles, installed into the run container's global opencode config.

The roles (implementer, reviewer, resolver, fixer) and their permissions belong to the core: a
project cannot weaken "the reviewer cannot write". A project only picks the model per role
(project.yaml `models`): the CLI, the model and the effort. For an opencode role the model is written into the role's
frontmatter when the job starts; a role run by Claude Code gets the role text as its system prompt and the
permissions of CLAUDE_PERMISSIONS instead. The
names carry a `ticketloop-` prefix so a role of the project's own `.opencode/agents/` with the
same short name never shadows them.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROLES_DIR = Path(__file__).resolve().parent / "roles"
ROLES = ("implementer", "reviewer", "resolver", "fixer")
PREFIX = "ticketloop-"

# What the roles' opencode permissions (the frontmatter of roles/*.md) mean for Claude Code, which has no role files.
# `allow` lists the only tools of a read-only role; `deny` are rules that hold even without permission prompts.
CLAUDE_PERMISSIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "reviewer": {"allow": ("Read", "Grep", "Glob", "Skill")},
    "resolver": {"deny": ("Bash(git push:*)", "Bash(gh pr merge:*)")},
}


def agents_dir() -> Path:
    override = os.environ.get("RUNNER_OPENCODE_AGENTS_DIR", "").strip()
    return Path(override) if override else Path.home() / ".config" / "opencode" / "agents"


def render(role: str, *, model: str, protected: Sequence[str]) -> str:
    text = (ROLES_DIR / f"{role}.md").read_text(encoding="utf-8")
    text = text.replace("{protected}", ", ".join(f"`{branch}`" for branch in protected) or "the integration branch")
    if model:
        head, _, rest = text.partition("\n")
        text = f"{head}\nmodel: {model}\n{rest}"
    return text


def body(role: str, *, protected: Sequence[str]) -> str:
    """The role's instructions without the opencode frontmatter: Claude Code's system prompt for it."""
    text = render(role, model="", protected=protected)
    parts = text.split("---\n", 2)
    return parts[2].strip() if text.startswith("---\n") and len(parts) == 3 else text.strip()


def model_of(models: Mapping[str, Any], role: str) -> str:
    """The opencode model of `role`: from a {agent, model, effort} entry, or a plain string; empty for a role Claude Code runs."""
    entry = models.get(role)
    if isinstance(entry, Mapping):
        return str(entry.get("model") or "") if entry.get("agent", "opencode") == "opencode" else ""
    return str(entry or "")


def install(models: Mapping[str, Any], protected: Sequence[str], target: Path | None = None) -> list[Path]:
    """Write every role as `ticketloop-<role>.md`; returns the files written."""
    directory = target or agents_dir()
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for role in ROLES:
        path = directory / f"{PREFIX}{role}.md"
        path.write_text(render(role, model=model_of(models, role), protected=protected), encoding="utf-8")
        written.append(path)
    return written
