"""Prompt templates under prompts/, filled with str.format (literal braces doubled).

Every template may use the project's prompt slots (`{test_commands}`, `{rules}`,
`{review_notes}`, `{seed_rule}`, `{domain_docs}`; project.yaml docs, `.ticketloop/prompts/`).
An empty slot renders as nothing, a filled one as its own paragraph (`seed_rule` and
`domain_docs`: inline, after a space).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runner import project

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
PARAGRAPH_SLOTS = ("test_commands", "rules", "review_notes")
INLINE_SLOTS = ("seed_rule", "domain_docs")


def slot_values(slots: dict[str, str] | Any) -> dict[str, str]:
    values: dict[str, str] = {}
    for name in PARAGRAPH_SLOTS:
        text = str(slots.get(name) or "").strip()
        values[name] = f"\n{text}\n" if text else ""
    for name in INLINE_SLOTS:
        text = str(slots.get(name) or "").strip()
        values[name] = f" {text}" if text else ""
    return values


def prompt(name: str, **values: Any) -> str:
    merged = {**slot_values(project.active().slots), **values}
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").format(**merged)
