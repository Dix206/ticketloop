"""How a role agent is started inside the run container. The only module that knows opencode and Claude Code.

Both run headless with structured output (JSON, one event per line). runner/telemetry.py reads
it as it comes: readable lines go into the job log (and so into the live log on the host), the
agent's own words back to the task for its verdict, and what the call used and did (tokens, tool
calls, refusals, the transcript headed by the full prompt) into files next to the raw stream under the job directory, for
the monitoring stack (ADR-0009).

A prompt travels as one argv string, which Linux caps at 128 KiB (MAX_ARG_STRLEN). A larger
one goes into a file inside the workspace's git directory (readable by every role, the
read-only reviewer included, and never committed) and the agent is told to read it.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from runner import roles
from runner.shell import run_streamed
from runner.telemetry import Reader

RUNNER_DIR = Path(__file__).resolve().parent
PLAYWRIGHT_MCP_CONFIG = RUNNER_DIR / "mcp" / "playwright.json"
PROMPT_INLINE_MAX = 100_000
# Model credentials of the other CLIs (run.env, in every container process's environment).
# opencode logs in with its own auth file and must not hand them to the commands its agents run.
FOREIGN_CREDENTIALS = ("CLAUDE_CODE_", "ANTHROPIC_")


def scratch_dir(workspace: Path) -> Path:
    """Files for the agents next to the code but outside the commit: <workspace>/.git/ticketloop-runner."""
    directory = workspace / ".git" / "ticketloop-runner"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def opencode_browser(evidence_dir: Path) -> dict[str, Any]:
    """The Playwright MCP server of PLAYWRIGHT_MCP_CONFIG (Claude Code's format) as opencode config, for one call.

    opencode merges OPENCODE_CONFIG_CONTENT over its global config, so only this call gets the browser. Claude Code
    expands `${VERIFY_EVIDENCE_DIR:-…}` itself; opencode gets the directory written in."""
    servers = json.loads(PLAYWRIGHT_MCP_CONFIG.read_text(encoding="utf-8"))["mcpServers"]
    return {
        "mcp": {
            name: {
                "type": "local",
                "command": [
                    server["command"],
                    *(re.sub(r"\$\{VERIFY_EVIDENCE_DIR(:-[^}]*)?\}", str(evidence_dir), arg) for arg in server["args"]),
                ],
                "enabled": True,
            }
            for name, server in servers.items()
        }
    }


@dataclass(frozen=True)
class AgentResult:
    exit_code: int
    # The agent's own words and errors: what the verdict and the rate-limit check read.
    output: str
    # What the call used and did (telemetry.Reader.usage); empty for a call that never ran.
    usage: dict[str, Any] = field(default_factory=dict)
    # The call's transcript (one JSON entry per line), relative to the job directory.
    transcript: str = ""


def is_claude_model(model: str) -> bool:
    """Claude Code's models carry no provider prefix (`opus`); an opencode model names its provider (`anthropic/...`)."""
    return bool(model) and "/" not in model


# The CLI of a role the project does not configure: the core's four roles run under opencode, the other three under Claude Code.
DEFAULT_AGENT = {"implementer": "opencode", "reviewer": "opencode", "resolver": "opencode", "fixer": "opencode"}


@dataclass(frozen=True)
class Agents:
    job_dir: Path
    timeout_sec: int
    # Per role (project.yaml `models`): {agent, model, effort}; a plain string is the model under the role's default CLI.
    models: Mapping[str, Any] = field(default_factory=dict)
    # The branches the agents never commit or push to (named in the instructions of a role Claude Code runs).
    protected: Sequence[str] = ()

    def spec(self, role: str) -> dict[str, str]:
        entry = self.models.get(role)
        if isinstance(entry, Mapping):
            return {
                "agent": str(entry.get("agent") or DEFAULT_AGENT.get(role, "claude")),
                "model": str(entry.get("model") or ""),
                "effort": str(entry.get("effort") or ""),
            }
        model = str(entry or "")
        if role == "reviewer_adopted":
            return {"agent": "claude" if is_claude_model(model) else "opencode", "model": model, "effort": ""}
        return {"agent": DEFAULT_AGENT.get(role, "claude"), "model": model, "effort": ""}

    def run(
        self,
        *,
        role: str,
        prompt: str,
        workspace: Path,
        read_only: bool = False,
        evidence_dir: Path | None = None,
        models_key: str | None = None,
    ) -> AgentResult:
        """`role` under the CLI, model and effort the project chose for it (`models_key`: another entry of `models`, e.g. reviewer_adopted for the reviewer)."""
        key = models_key or role
        if key == "reviewer_adopted" and not self.models.get(key):
            key = "reviewer"
        spec = self.spec(key)
        if spec["agent"] == "claude":
            return self._claude(role, spec, prompt, workspace, read_only=read_only, evidence_dir=evidence_dir)
        return self._opencode(role, spec, prompt, workspace, read_only=read_only, evidence_dir=evidence_dir)

    def _opencode(
        self, role: str, spec: dict[str, str], prompt: str, workspace: Path, *, read_only: bool, evidence_dir: Path | None = None
    ) -> AgentResult:
        """opencode headless; with evidence_dir, also the Playwright MCP browser writing there (opencode_browser)."""
        cmd = ["opencode", "run", "--format", "json", "--dir", str(workspace)]
        if role in roles.ROLES:
            # The core's role with its permissions; the other roles run as opencode's default agent.
            cmd += ["--agent", f"{roles.PREFIX}{role}"]
        if spec["model"]:
            cmd += ["--model", spec["model"]]
        if spec["effort"]:
            cmd += ["--variant", spec["effort"]]
        if not read_only:
            # The reviewer must hit its permission denies, so it never gets this flag.
            cmd.append("--dangerously-skip-permissions")
        cmd.append(self._deliverable(prompt, workspace, name=role))
        reader = Reader("opencode", model=spec["model"], role=role)
        reader.prompt(prompt)
        unset = [name for name in os.environ if name.startswith(FOREIGN_CREDENTIALS)]
        env = {}
        if evidence_dir is not None:
            env = {"OPENCODE_CONFIG_CONTENT": json.dumps(opencode_browser(evidence_dir)), "VERIFY_EVIDENCE_DIR": str(evidence_dir)}
        return self._headless(cmd, workspace, name=role, env=env, reader=reader, unset=unset)

    def _claude(
        self, role: str, spec: dict[str, str], prompt: str, workspace: Path, *, read_only: bool, evidence_dir: Path | None
    ) -> AgentResult:
        """Claude Code headless. A core role brings its instructions and the permissions its opencode role file has; with evidence_dir, also the Playwright MCP browser writing there."""
        delivered = self._deliverable(prompt, workspace, name=role)
        permissions = roles.CLAUDE_PERMISSIONS.get(role, {})
        cmd = ["claude", "-p", delivered, "--model", spec["model"]]
        if spec["effort"]:
            cmd += ["--effort", spec["effort"]]
        if role in roles.ROLES:
            cmd += ["--append-system-prompt", roles.body(role, protected=self.protected)]
        if read_only:
            # Anything not allowed is refused (no prompt to answer headless), so the reviewer cannot write.
            cmd += ["--permission-mode", "dontAsk", "--allowedTools", ",".join(permissions.get("allow") or ("Read", "Grep", "Glob"))]
        else:
            cmd.append("--dangerously-skip-permissions")
            if permissions.get("deny"):
                cmd += ["--disallowedTools", ",".join(permissions["deny"])]
        cmd += ["--output-format", "stream-json", "--verbose"]
        env = {}
        if evidence_dir is not None:
            cmd += ["--mcp-config", str(PLAYWRIGHT_MCP_CONFIG)]
            env["VERIFY_EVIDENCE_DIR"] = str(evidence_dir)
        reader = Reader("claude", model=spec["model"], role=role)
        reader.prompt(prompt)
        return self._headless(cmd, workspace, name=role, env=env, reader=reader)

    def _deliverable(self, prompt: str, workspace: Path, *, name: str) -> str:
        """The prompt itself, or for an oversized one the instruction to read it from a file."""
        if len(prompt.encode("utf-8")) <= PROMPT_INLINE_MAX:
            return prompt
        path = scratch_dir(workspace) / f"prompt-{name}.{time.time_ns()}.md"
        path.write_text(prompt, encoding="utf-8")
        return f"Your full task is too large to pass inline. Read the file `{path}` completely and follow it exactly."

    def _headless(
        self, cmd: list[str], workspace: Path, *, name: str, reader: Reader, env: dict[str, str] | None = None, unset: Sequence[str] = ()
    ) -> AgentResult:
        stem = f"agent-{name}.{time.time_ns()}"
        started = time.monotonic()
        code = run_streamed(
            cmd, cwd=workspace, out_path=self.job_dir / f"{stem}.jsonl", env=env, timeout=self.timeout_sec, render=reader.line, unset=unset
        )
        transcript = self.job_dir / f"{stem}.transcript.jsonl"
        transcript.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in reader.transcript), encoding="utf-8")
        usage = reader.usage(seconds=time.monotonic() - started, exit_code=code)
        return AgentResult(exit_code=code, output=reader.text[-200_000:], usage=usage, transcript=transcript.name)


# What opencode and Claude Code print when the provider refuses for quota reasons.
_RATE_LIMIT = re.compile(
    r"rate[ _-]?limit|too many requests|\b429\b|usage limit|quota (?:exceeded|reached)|limit reached|resets? at",
    re.IGNORECASE,
)


def hit_rate_limit(result: AgentResult) -> bool:
    """A failed agent run whose last output names a quota: infrastructure, not the ticket's fault."""
    return result.exit_code != 0 and bool(_RATE_LIMIT.search(result.output[-4000:]))


_JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def last_json_block(text: str) -> dict | None:
    """The role prompts end with a fenced JSON verdict; take the last one that parses."""
    for candidate in reversed(_JSON_BLOCK.findall(text)):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None
