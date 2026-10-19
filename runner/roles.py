"""The core's opencode roles, installed into the run container's global opencode config.

The roles (implementer, reviewer, resolver, fixer) and their permissions belong to the core: a
project cannot weaken "the reviewer cannot write". A project only picks the model per role
(project.yaml `models`); it is written into the role's frontmatter when the job starts. The
names carry a `ticketloop-` prefix so a role of the project's own `.opencode/agents/` with the
same short name never shadows them.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

ROLES_DIR = Path(__file__).resolve().parent / "roles"
ROLES = ("implementer", "reviewer", "resolver", "fixer")
PREFIX = "ticketloop-"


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


def install(models: Mapping[str, str], protected: Sequence[str], target: Path | None = None) -> list[Path]:
    """Write every role as `ticketloop-<role>.md`; returns the files written."""
    directory = target or agents_dir()
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for role in ROLES:
        path = directory / f"{PREFIX}{role}.md"
        path.write_text(render(role, model=str(models.get(role) or ""), protected=protected), encoding="utf-8")
        written.append(path)
    return written
