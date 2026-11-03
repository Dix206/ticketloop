"""Prompt templates under prompts/, filled with str.format (literal braces doubled).

A template holds what the supervisor hands over and reads back. Everything project-specific
comes from the project's skill for the task (`{skill}`, runner/skills.py), its AGENTS.md and the
code, never from prompt text of the project (ADR-0012).

Every template has the same shape: one sentence with the task; `## Steps`, ending on a checkable
`Done when`; `## Rules`, each stated as the behaviour wanted; the material (ticket, findings,
comments); the answer the supervisor parses, last. A rule that several tasks share has one source
(tasks.CHECK_RULE, tasks.workflow_rule); what holds for every task of an opencode role sits in its
role file (runner/roles/), the rest in the template.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


def prompt(name: str, **values: Any) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").format(**values)
