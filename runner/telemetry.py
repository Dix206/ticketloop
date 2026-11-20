"""What an agent call did, read from the agent CLI's JSON stream: for the job log, the verdict and the monitoring.

Both CLIs run with structured output (Claude Code `--output-format stream-json --verbose`,
opencode `--format json`): one JSON object per line. `Reader` takes the lines as they come and
gives back, per line:

- a readable line for the job log (what the live log shows), or nothing;

and at the end:

- `text`: the agent's own words and any errors, as the old plain output was, for the verdict
  parsing (a fenced JSON block) and the rate-limit check;
- `usage`: the model, tokens, cost as the CLI reports it, turns, tool calls and refused tool calls;
- `transcript`: the prompt, then one entry per text, tool call, tool result, refusal and error, each
  with the time (`ts`) it arrived, for the monitoring stack (ADR-0009). The supervisor redacts and
  exports it; it never goes back into a prompt.

A line that is not JSON (a CLI's own warning) is kept as text. Nothing here may fail the agent call.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

# What opencode says when a permission rule refuses a tool call.
OPENCODE_DENIED = "prevents you from using this specific tool call"
# A tool call that goes for credentials: an env file (not an example), the process environment,
# the model credentials or opencode's login. Checked on the whole input with quotes and backslashes
# taken out, so `cat .e''nv` counts too. A permission rule may or may not have refused the call:
# the rules are a tripwire, this is the record (runner/opencode.json, ADR-0009).
CREDENTIAL_HINT = re.compile(
    r"(?:^|[\s/=<>|;&(:,\[{])\.env(?![\w.-]*\.example\b)(?:[\w.-]*)(?=$|[\s\"',;)|&\]}])"
    r"|\bprintenv\b|/proc/[^\s/]+/environ\b|\bos\.environ\b"
    r"|\bCLAUDE_CODE_\w+|\bANTHROPIC_\w+|opencode/auth\.json"
    r"|(?:^|[;&|]\s*)env\s*(?:$|[;&|])"
)


def credential_hint(value: Any) -> bool:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return bool(CREDENTIAL_HINT.search(re.sub(r"[\\'\"]", "", text)))


TEXT_MAX = 4_000
LOG_MAX = 300
# The prompt is kept whole up to the size passed inline (agents.PROMPT_INLINE_MAX), in bytes: one
# Loki line must stay below Loki's 256 KB, which refuses longer lines rather than cutting them.
PROMPT_MAX = 100_000


def _short(value: Any, limit: int = LOG_MAX) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _tool_input(value: Any) -> str:
    """The part of a tool call's input worth a log line: the path, the command or the pattern."""
    if isinstance(value, dict):
        for key in ("command", "file_path", "filePath", "path", "pattern", "url", "description"):
            if key in value:
                return _short(value[key])
    return _short(value)


def _arrow(text: str) -> str:
    """A `→` tool line with the time it starts, so the job log says how long each call took."""
    return f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] {text}"


@dataclass
class Reader:
    cli: str  # "claude" or "opencode"
    model: str = ""
    role: str = ""
    texts: list[str] = field(default_factory=list)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    tokens: Counter[str] = field(default_factory=Counter)
    cost_usd: float = 0.0
    turns: int = 0
    tool_calls: Counter[str] = field(default_factory=Counter)
    denied: list[dict[str, str]] = field(default_factory=list)
    # Tool calls that went for credentials (CREDENTIAL_HINT), refused or not.
    flagged: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Claude's final event carries the totals; without it (killed run) the per-message usage counts.
    _final: bool = False
    _messages: dict[str, dict[str, int]] = field(default_factory=dict)

    def line(self, raw: str) -> str | None:
        raw = raw.strip()
        if not raw:
            return None
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            self.texts.append(raw)
            return raw
        if not isinstance(event, dict):
            return None
        try:
            return self._claude(event) if self.cli == "claude" else self._opencode(event)
        except Exception as error:  # noqa: BLE001 - a format change must not stop the agent
            return f"[telemetry] unreadable event: {error!r}"

    def prompt(self, text: str) -> None:
        """The task the agent was given, as the first transcript entry: the CLIs' streams do not repeat it."""
        size = len(text.encode("utf-8"))
        if size > PROMPT_MAX:
            text = text.encode("utf-8")[:PROMPT_MAX].decode("utf-8", errors="ignore") + f"\n[… {size - PROMPT_MAX} more bytes]"
        self.transcript.insert(0, {"kind": "prompt", "tool": "", "text": text, "ts": round(time.time(), 3)})

    def _entry(self, kind: str, text: str = "", tool: str = "", **extra: Any) -> None:
        self.transcript.append({"kind": kind, "tool": tool, "text": text[:TEXT_MAX], "ts": round(time.time(), 3), **extra})

    # ── Claude Code ──────────────────────────────────────────────────────────

    def _claude(self, event: dict[str, Any]) -> str | None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.model = str(event.get("model") or self.model)
            return f"[claude] model {self.model}"
        if kind == "assistant":
            message = event.get("message") or {}
            usage = message.get("usage")
            if isinstance(usage, dict) and message.get("id"):
                self._messages[str(message["id"])] = {
                    "input": int(usage.get("input_tokens") or 0),
                    "output": int(usage.get("output_tokens") or 0),
                    "cache_read": int(usage.get("cache_read_input_tokens") or 0),
                    "cache_write": int(usage.get("cache_creation_input_tokens") or 0),
                }
            lines = []
            for block in message.get("content") or []:
                if block.get("type") == "text" and block.get("text"):
                    self.texts.append(block["text"])
                    self._entry("text", block["text"])
                    lines.append(block["text"])
                elif block.get("type") == "tool_use":
                    name = str(block.get("name") or "?")
                    lines.append(_arrow(f"→ {name} {self._tool(name, block.get('input'))}"))
            return "\n".join(lines) or None
        if kind == "user":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    content = block.get("content")
                    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                    self._entry("error" if block.get("is_error") else "result", text)
                    if block.get("is_error"):
                        return f"  ✗ {_short(text)}"
            return None
        if kind == "result":
            self._final = True
            self.turns = int(event.get("num_turns") or 0)
            self.cost_usd = float(event.get("total_cost_usd") or 0)
            for usage in (event.get("modelUsage") or {}).values():
                self.tokens["input"] += int(usage.get("inputTokens") or 0)
                self.tokens["output"] += int(usage.get("outputTokens") or 0)
                self.tokens["cache_read"] += int(usage.get("cacheReadInputTokens") or 0)
                self.tokens["cache_write"] += int(usage.get("cacheCreationInputTokens") or 0)
                self.tokens["reasoning"] += int(usage.get("thinkingTokens") or 0)
            for denial in event.get("permission_denials") or []:
                self._deny(str(denial.get("tool_name") or "?"), _tool_input(denial.get("tool_input")))
            if event.get("is_error"):
                self._error(str(event.get("result") or event.get("subtype") or "error"))
            return f"[claude] {event.get('subtype')}: {self.turns} turns, {sum(self.tokens.values())} tokens, ${self.cost_usd:.2f} (list price)"
        return None

    # ── opencode ─────────────────────────────────────────────────────────────

    def _opencode(self, event: dict[str, Any]) -> str | None:
        kind = event.get("type")
        part = event.get("part") or {}
        if kind == "text" and part.get("text"):
            self.texts.append(part["text"])
            self._entry("text", part["text"])
            return str(part["text"])
        if kind == "tool_use":
            name = str(part.get("tool") or "?")
            state = part.get("state") or {}
            target = self._tool(name, state.get("input"))
            if state.get("status") == "error":
                error = str(state.get("error") or "")
                if OPENCODE_DENIED in error:
                    self._deny(name, target)
                    return f"{_arrow(f'→ {name} {target}')}\n  ✗ refused by a permission rule"
                self._entry("error", error, name)
                return f"{_arrow(f'→ {name} {target}')}\n  ✗ {_short(error)}"
            self._entry("result", str(state.get("output") or ""), name)
            return _arrow(f"→ {name} {target}")
        if kind == "step_finish":
            self.turns += 1
            tokens = part.get("tokens") or {}
            cache = tokens.get("cache") or {}
            self.tokens["input"] += int(tokens.get("input") or 0)
            self.tokens["output"] += int(tokens.get("output") or 0)
            self.tokens["reasoning"] += int(tokens.get("reasoning") or 0)
            self.tokens["cache_read"] += int(cache.get("read") or 0)
            self.tokens["cache_write"] += int(cache.get("write") or 0)
            self.cost_usd += float(part.get("cost") or 0)
            return None
        if kind == "error":
            failure = event.get("error") or {}
            data = failure.get("data") or {}
            status = data.get("statusCode")
            self._error(f"{failure.get('name') or 'error'}{f' {status}' if status else ''}: {data.get('message') or ''}")
            return f"[opencode] {self.errors[-1]}"
        return None

    def _tool(self, name: str, value: Any) -> str:
        """A tool call: counted, in the transcript, and flagged if it goes for credentials; its log form."""
        self.tool_calls[name] += 1
        target = _tool_input(value)
        self._entry("tool", target, name)
        if credential_hint(value):
            self.flagged.append({"tool": name, "target": target})
            self._entry("flagged", target, name)
        return target

    def _deny(self, tool: str, target: str) -> None:
        self.denied.append({"tool": tool, "target": target})
        self._entry("denied", target, tool)

    def _error(self, text: str) -> None:
        self.errors.append(text)
        self.texts.append(text)
        self._entry("error", text)

    # ── the result ───────────────────────────────────────────────────────────

    @property
    def text(self) -> str:
        return "\n\n".join(self.texts)

    def usage(self, *, seconds: float, exit_code: int) -> dict[str, Any]:
        tokens = dict(self.tokens)
        if self.cli == "claude" and not self._final:
            totals: Counter[str] = Counter()
            for counts in self._messages.values():
                totals.update(counts)
            tokens = dict(totals)
        # A flagged call a permission rule refused is the harmless case; mark each so a reader (and
        # the alert) can tell a refusal from a call that went through (ADR-0010).
        refusals = Counter((item["tool"], item["target"]) for item in self.denied)
        flagged = []
        for item in self.flagged:
            key = (item["tool"], item["target"])
            refused = refusals[key] > 0
            if refused:
                refusals[key] -= 1
            flagged.append({**item, "refused": refused})
        return {
            "cli": self.cli,
            "role": self.role,
            "model": self.model,
            "seconds": round(seconds, 1),
            "exit_code": exit_code,
            "tokens": {key: int(tokens.get(key, 0)) for key in ("input", "output", "reasoning", "cache_read", "cache_write")},
            "cost_usd": round(self.cost_usd, 6),
            "turns": self.turns,
            "tool_calls": dict(self.tool_calls),
            "denied": self.denied,
            "flagged": flagged,
            "errors": len(self.errors),
        }
