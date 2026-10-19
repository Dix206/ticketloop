"""Prompt templates under prompts/, filled with str.format (literal braces doubled)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


def prompt(name: str, **values: Any) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").format(**values)
