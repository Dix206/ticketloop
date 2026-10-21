"""Model prices for the shadow price: what the agents' tokens would cost at API list prices (ADR-0009).

The loop pays subscriptions, so no CLI states a usable cost for every model (opencode subscriptions
state 0). The shadow price makes job kinds, roles and projects comparable instead. The prices live
in `<root>/prices.yaml`, written by `python -m ticketloop prices` from models.dev (the catalogue
opencode itself uses): every opencode model a project names in `project.yaml`, and every Anthropic
model under the name Claude Code reports. The operator may edit the file; the next update keeps
models it no longer finds.

The tick writes the prices as metrics (metrics.tick_text), and the dashboards multiply them with
the token counters at query time: a price change reprices the history too, so the dashboards show
"at today's prices". USD per million tokens, per token type; reasoning tokens at the output price.
"""

from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml

SOURCE = "https://models.dev/api.json"
# models.dev refuses Python's default user agent (403).
USER_AGENT = "ticketloop (+https://github.com/Dix206/ticketloop)"
TOKEN_TYPES = ("input", "output", "reasoning", "cache_read", "cache_write")
FILE_NAME = "prices.yaml"


def path(root: Path) -> Path:
    return root / FILE_NAME


def load(root: Path) -> dict[str, dict[str, float]]:
    """model → token type → USD per million tokens; empty without a file or with a broken one."""
    try:
        data = yaml.safe_load(path(root).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    models = data.get("models") if isinstance(data, dict) else None
    prices: dict[str, dict[str, float]] = {}
    for model, raw in (models or {}).items():
        if not isinstance(raw, dict):
            continue
        entry = {kind: float(raw[kind]) for kind in TOKEN_TYPES if isinstance(raw.get(kind), (int, float))}
        if "output" in entry and "reasoning" not in entry:
            entry["reasoning"] = entry["output"]
        if entry:
            prices[str(model)] = entry
    return prices


def _price(cost: Mapping[str, Any]) -> dict[str, float]:
    entry = {
        kind: float(cost[kind]) for kind in ("input", "output", "cache_read", "cache_write") if isinstance(cost.get(kind), (int, float))
    }
    if "output" in entry:
        entry["reasoning"] = entry["output"]
    return entry


def from_catalogue(catalogue: Mapping[str, Any], opencode_models: Iterable[str]) -> dict[str, dict[str, float]]:
    """Prices for `provider/model` names (opencode) and for every Anthropic model, as Claude Code names them."""
    prices: dict[str, dict[str, float]] = {}
    for name in sorted(set(opencode_models)):
        provider, _, model = name.partition("/")
        cost = ((catalogue.get(provider) or {}).get("models") or {}).get(model, {}).get("cost")
        if isinstance(cost, dict) and (entry := _price(cost)):
            prices[name] = entry
    for model, info in ((catalogue.get("anthropic") or {}).get("models") or {}).items():
        cost = info.get("cost") if isinstance(info, dict) else None
        if isinstance(cost, dict) and (entry := _price(cost)):
            prices[str(model)] = entry
    return prices


def fetch(url: str = SOURCE, timeout: int = 30) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - a fixed https URL
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError(f"{url}: not a catalogue")
    return data


def write(root: Path, prices: Mapping[str, Mapping[str, float]], *, keep: Mapping[str, Mapping[str, float]]) -> Path:
    """`prices` over what the file had (`keep`): a model no longer in the catalogue keeps its last price."""
    merged = {**{model: dict(entry) for model, entry in keep.items()}, **{model: dict(entry) for model, entry in prices.items()}}
    target = path(root)
    header = (
        f"# Model prices for the shadow price (ticketloop/prices.py): USD per million tokens.\n"
        f"# From {SOURCE}, {time.strftime('%Y-%m-%d')}, by `python -m ticketloop prices`. Edits are kept\n"
        "# for models the catalogue does not list; the others are overwritten on the next update.\n"
    )
    body = yaml.safe_dump({"models": {model: merged[model] for model in sorted(merged)}}, sort_keys=False, allow_unicode=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(header + body, encoding="utf-8")
    temporary.replace(target)
    return target
