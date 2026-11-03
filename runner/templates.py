"""Prompt templates under prompts/, filled with str.format (literal braces doubled).

A template holds what the supervisor hands over and reads back. Everything project-specific
comes from the project's skill for the task (`{skill}`, runner/skills.py), its AGENTS.md and the
code, never from prompt text of the project (ADR-0012).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


def prompt(name: str, **values: Any) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").format(**values)
